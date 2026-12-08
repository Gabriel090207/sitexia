"""Private subprocess entry point. Resource limits precede decoder imports."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import resource
import signal
import sys


# The parent sends metadata only. Child stdout is reserved for a single JSON response.
_MAX_REQUEST_BYTES = 8192


def _set_limit(kind: int, soft: int, hard: int):
    resource.setrlimit(kind, (soft, hard))
    if resource.getrlimit(kind) != (soft, hard):
        raise RuntimeError("Required process limit was not applied")


def _apply_limits(max_memory_bytes: int | None, max_cpu_seconds: int | None):
    _set_limit(resource.RLIMIT_CORE, 0, 0)
    if max_memory_bytes is not None:
        if sys.platform != "linux":
            raise RuntimeError("Address-space limit unavailable")
        _set_limit(resource.RLIMIT_AS, max_memory_bytes, max_memory_bytes)
    if max_cpu_seconds is not None:
        signal.signal(signal.SIGXCPU, signal.SIG_DFL)
        _set_limit(resource.RLIMIT_CPU, max_cpu_seconds, max_cpu_seconds + 1)


def _validate_request() -> dict:
    try:
        raw = sys.stdin.buffer.read(_MAX_REQUEST_BYTES + 1)
        if len(raw) > _MAX_REQUEST_BYTES:
            raise ValueError
        request = json.loads(raw)
        if set(request) != {"path", "size_bytes", "validation", "max_memory_bytes", "max_cpu_seconds"}:
            raise ValueError
        if not isinstance(request["path"], str) or not Path(request["path"]).is_absolute():
            raise ValueError
        if type(request["size_bytes"]) is not int or request["size_bytes"] < 0:
            raise ValueError
        for key in ("max_memory_bytes", "max_cpu_seconds"):
            value = request[key]
            if value is not None and (type(value) is not int or not 0 < value < sys.maxsize):
                raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        return {"execution_error": "start_failed"}

    try:
        _apply_limits(request["max_memory_bytes"], request["max_cpu_seconds"])
    except (AttributeError, OSError, OverflowError, RuntimeError, ValueError):
        return {"execution_error": "protection_unavailable"}

    try:
        from app.services.image_validation import ImageValidationError, ImageValidationPolicy, validate_image
        from app.services.media_download import DownloadedMedia

        policy = ImageValidationPolicy(**request["validation"])
        media = DownloadedMedia(Path(request["path"]), request["size_bytes"], "", None)
        try:
            return {"image": asdict(validate_image(media, policy=policy))}
        except ImageValidationError as error:
            return {"validation_error": error.code.value}
    except MemoryError:
        return {"validation_error": "resource_limit_exceeded"}
    except (ImportError, TypeError, ValueError):
        return {"execution_error": "start_failed"}


def main():
    # Keep native/library prints outside the response protocol.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as response:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        response.write(json.dumps(_validate_request(), separators=(",", ":")).encode("ascii"))


if __name__ == "__main__":
    main()
