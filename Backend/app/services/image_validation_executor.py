"""Run image validation out of process while the downloader owns its temporary file.

Process and resource isolation here do not restrict filesystem or network access.
Configure those separately before using this process for untrusted production media.
"""
import asyncio
from dataclasses import asdict, dataclass
from enum import StrEnum
import json
import os
from pathlib import Path
import signal
import sys

from app.services.image_validation import (
    ImageValidationCode,
    ImageValidationError,
    ImageValidationPolicy,
    ValidatedImage,
    _FORMATS,
)
from app.services.media_download import DownloadedMedia


class ImageExecutionCode(StrEnum):
    START_FAILED = "start_failed"
    PROTECTION_UNAVAILABLE = "protection_unavailable"
    TIMEOUT = "validation_timeout"
    RESOURCE_LIMIT_EXCEEDED = "resource_limit_exceeded"
    UNEXPECTED_EXIT = "unexpected_exit"
    MISSING_RESPONSE = "missing_response"
    INVALID_RESPONSE = "invalid_response"
    OUTPUT_LIMIT_EXCEEDED = "output_limit_exceeded"
    CANCELLED = "cancelled"


class ImageExecutionError(Exception):
    def __init__(self, code: ImageExecutionCode):
        super().__init__(code.value)
        self.code = code


class ImageExecutionCancelled(asyncio.CancelledError):
    code = ImageExecutionCode.CANCELLED

    def __init__(self):
        super().__init__(self.code.value)


_MAX_REQUEST_BYTES = 8192
_MAX_PROTOCOL_OUTPUT_BYTES = 65536
_BACKEND_ROOT = Path(__file__).resolve().parents[2]
# Isolated Python ignores PYTHONPATH. Only the backend's own package root is added.
_BOOTSTRAP = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('app.services.image_validation_worker', run_name='__main__')"
)


@dataclass(frozen=True)
class ImageExecutionPolicy:
    max_seconds: float
    shutdown_grace_seconds: float
    max_output_bytes: int = 4096
    max_memory_bytes: int | None = None
    max_cpu_seconds: int | None = None

    def __post_init__(self):
        for value in (self.max_seconds, self.shutdown_grace_seconds):
            if type(value) not in (int, float) or not 0 < value <= sys.float_info.max:
                raise ValueError("Execution time limits must be finite and positive")
        if type(self.max_output_bytes) is not int or not 0 < self.max_output_bytes <= _MAX_PROTOCOL_OUTPUT_BYTES:
            raise ValueError("Invalid response byte limit")
        for value in (self.max_memory_bytes, self.max_cpu_seconds):
            if value is not None and (type(value) is not int or not 0 < value < sys.maxsize):
                raise ValueError("Resource limits must be positive integers")


def _worker_command() -> tuple[str, ...]:
    return (sys.executable, "-I", "-B", "-c", _BOOTSTRAP, str(_BACKEND_ROOT))


def _check_platform(max_memory_bytes: int | None):
    if sys.platform not in ("darwin", "linux") or (max_memory_bytes is not None and sys.platform != "linux"):
        raise ImageExecutionError(ImageExecutionCode.PROTECTION_UNAVAILABLE)


async def _spawn(max_output_bytes: int) -> asyncio.subprocess.Process:
    try:
        return await asyncio.create_subprocess_exec(
            *_worker_command(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env={}, cwd="/", close_fds=True,
            start_new_session=True, limit=max_output_bytes,
        )
    except (OSError, RuntimeError, ValueError):
        raise ImageExecutionError(ImageExecutionCode.START_FAILED) from None


async def _exchange(process: asyncio.subprocess.Process, request: bytes, max_output_bytes: int) -> bytes:
    try:
        process.stdin.write(request)
        await process.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        # The exit status and bounded response classify an early shutdown.
        pass
    finally:
        process.stdin.close()

    output = bytearray()
    while block := await process.stdout.read(min(8192, max_output_bytes + 1 - len(output))):
        output.extend(block)
        if len(output) > max_output_bytes:
            raise ImageExecutionError(ImageExecutionCode.OUTPUT_LIMIT_EXCEEDED)
    exit_code = await process.wait()
    if exit_code == -signal.SIGXCPU:
        raise ImageExecutionError(ImageExecutionCode.RESOURCE_LIMIT_EXCEEDED)
    if exit_code:
        raise ImageExecutionError(ImageExecutionCode.UNEXPECTED_EXIT)
    if not output:
        raise ImageExecutionError(ImageExecutionCode.MISSING_RESPONSE)
    return bytes(output)


def _signal_group(process: asyncio.subprocess.Process, sig: signal.Signals):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


async def _reap(launch: asyncio.Task[asyncio.subprocess.Process], grace_seconds: float):
    try:
        process = await launch
    except ImageExecutionError:
        return
    if process.stdin is not None:
        process.stdin.close()
    if process.returncode is not None and process.stdout.at_eof():
        await process.wait()
        return

    async def drain_and_wait():
        # Release pipe backpressure without buffering or logging discarded bytes.
        while await process.stdout.read(8192):
            pass
        await process.wait()

    drain = asyncio.create_task(drain_and_wait())
    _signal_group(process, signal.SIGTERM)
    try:
        await asyncio.wait_for(asyncio.shield(drain), grace_seconds)
    except TimeoutError:
        _signal_group(process, signal.SIGKILL)
        await drain


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate response fields")
    return value


def _parse_result(raw: bytes, media: DownloadedMedia, policy: ImageValidationPolicy) -> ValidatedImage:
    try:
        message = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(message, dict) or len(message) != 1:
            raise ValueError
        if "validation_error" in message:
            raise ImageValidationError(ImageValidationCode(message["validation_error"]))
        if "execution_error" in message:
            code = ImageExecutionCode(message["execution_error"])
            if code not in (ImageExecutionCode.PROTECTION_UNAVAILABLE, ImageExecutionCode.START_FAILED):
                raise ValueError
            raise ImageExecutionError(code)
        metadata = message.get("image")
        if not isinstance(metadata, dict) or set(metadata) != set(ValidatedImage.__dataclass_fields__):
            raise ValueError
        result = ValidatedImage(**metadata)
        mime, extension, _ = _FORMATS[result.format]
        if (result.mime != mime or result.extension != extension
                or any(type(value) is not int or value <= 0 for value in
                       (result.size_bytes, result.width, result.height, result.pixels, result.frame_count))
                or result.size_bytes != media.size_bytes or result.size_bytes > policy.max_bytes
                or result.pixels != result.width * result.height
                or result.pixels > min(policy.max_pixels, policy.max_total_pixels)
                or result.frame_count > policy.max_frames):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ImageExecutionError(ImageExecutionCode.INVALID_RESPONSE) from None
    return result


async def validate_image_isolated(
    media: DownloadedMedia,
    *,
    validation: ImageValidationPolicy,
    execution: ImageExecutionPolicy,
) -> ValidatedImage:
    """Await this inside download_media's context; cleanup completes before returning."""
    _check_platform(execution.max_memory_bytes)
    request = json.dumps({
        "path": str(Path(media.path).absolute()),
        "size_bytes": media.size_bytes,
        "validation": asdict(validation),
        "max_memory_bytes": execution.max_memory_bytes,
        "max_cpu_seconds": execution.max_cpu_seconds,
    }, allow_nan=False).encode("ascii")
    if len(request) > _MAX_REQUEST_BYTES:
        raise ImageExecutionError(ImageExecutionCode.START_FAILED)

    launch = asyncio.create_task(_spawn(execution.max_output_bytes))
    try:
        async with asyncio.timeout(execution.max_seconds):
            process = await asyncio.shield(launch)
            output = await _exchange(process, request, execution.max_output_bytes)
        return _parse_result(output, media, validation)
    except TimeoutError:
        raise ImageExecutionError(ImageExecutionCode.TIMEOUT) from None
    except asyncio.CancelledError:
        raise ImageExecutionCancelled() from None
    finally:
        cleanup = asyncio.create_task(_reap(launch, execution.shutdown_grace_seconds))
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
        if cancelled:
            raise ImageExecutionCancelled() from None
