"""Read-only validation of a private image downloaded by the media service.

Generated images are identified from bytes, regardless of the declared MIME
or filename. Face Swap currently uses a different, MIME-driven image check
with a JPEG signature fallback; this validator is not wired to either flow.
"""
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from io import BytesIO
import os
from stat import S_ISREG
from struct import error as StructError
from sys import float_info
from time import monotonic
from typing import BinaryIO

from PIL import Image, ImageFile, features

from app.services.media_download import DownloadedMedia


class ImageValidationCode(StrEnum):
    FILE_UNAVAILABLE = "file_unavailable"
    EMPTY_FILE = "empty_file"
    UNSUPPORTED_FORMAT = "unsupported_format"
    DECODER_UNAVAILABLE = "decoder_unavailable"
    INVALID_SIGNATURE = "invalid_signature"
    BYTE_LIMIT_EXCEEDED = "byte_limit_exceeded"
    INVALID_DIMENSIONS = "invalid_dimensions"
    PIXEL_LIMIT_EXCEEDED = "pixel_limit_exceeded"
    MALFORMED_IMAGE = "malformed_image"
    DECODE_FAILED = "decode_failed"
    RESOURCE_LIMIT_EXCEEDED = "resource_limit_exceeded"


class ImageValidationError(Exception):
    def __init__(self, code: ImageValidationCode):
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class ImageValidationPolicy:
    """Animation budgets are required choices of the caller, with no production defaults."""

    max_frames: int
    max_total_pixels: int
    max_bytes: int = 32 * 1024 * 1024
    max_pixels: int = 64_000_000
    max_seconds: float = 20.0

    def __post_init__(self):
        for value in (self.max_frames, self.max_total_pixels, self.max_bytes, self.max_pixels):
            if type(value) is not int or value <= 0:
                raise ValueError("Image validation limits must be positive integers")
        if type(self.max_seconds) not in (int, float) or not 0 < self.max_seconds <= float_info.max:
            raise ValueError("Image validation time limit must be positive and finite")


@dataclass(frozen=True)
class ValidatedImage:
    format: str
    mime: str
    extension: str
    size_bytes: int
    width: int
    height: int
    pixels: int
    frame_count: int

    @property
    def is_animated(self) -> bool:
        return self.frame_count > 1


_FORMATS = {
    "JPEG": ("image/jpeg", "jpg", "jpg"),
    "PNG": ("image/png", "png", "zlib"),
    "WEBP": ("image/webp", "webp", "webp"),
    "GIF": ("image/gif", "gif", None),
    "BMP": ("image/bmp", "bmp", None),
    "AVIF": ("image/avif", "avif", "avif"),
}
_PIL_INVALID = (OSError, SyntaxError, ValueError, EOFError, RuntimeError, IndexError,
                OverflowError, StructError)
_PIL_BOMB = (Image.DecompressionBombError, Image.DecompressionBombWarning)


def image_extension(mime: str) -> str | None:
    return next((extension for value, extension, _ in _FORMATS.values() if value == mime), None)


def identify_download_image(content: bytes) -> tuple[str, str]:
    """Identify stored image bytes without decoding pixels or applying generation limits."""
    with BytesIO(content) as file:
        format_name, _ = _identify(file, len(content), None, lambda: None)
    mime, extension, _ = _FORMATS[format_name]
    return mime, extension


def _pixels(width: int, height: int, policy: ImageValidationPolicy | None) -> int:
    if width <= 0 or height <= 0:
        raise ImageValidationError(ImageValidationCode.INVALID_DIMENSIONS)
    pixels = width * height
    if policy is not None and pixels > policy.max_pixels:
        raise ImageValidationError(ImageValidationCode.PIXEL_LIMIT_EXCEEDED)
    return pixels


def _check_work(frames: int, pixels: int, policy: ImageValidationPolicy):
    if frames > policy.max_frames or pixels > policy.max_total_pixels:
        raise ImageValidationError(ImageValidationCode.RESOURCE_LIMIT_EXCEEDED)


def _number(data: bytes, start: int, length: int, endianness: str = "big") -> int:
    return int.from_bytes(data[start:start + length], endianness)


def _png_structure(file: BinaryIO, size: int, check_time: Callable[[], None]):
    offset = 8
    while offset + 12 <= size:
        check_time()
        file.seek(offset)
        chunk = file.read(8)
        length = _number(chunk, 0, 4)
        offset += 12 + length
        if offset > size:
            break
        if chunk[4:] == b"IEND":
            if length == 0 and offset == size and file.read(4) == b"\xae\x42\x60\x82":
                return
            break
    raise ImageValidationError(ImageValidationCode.MALFORMED_IMAGE)


def _gif_structure(file: BinaryIO, head: bytes, size: int, policy: ImageValidationPolicy | None,
                   check_time: Callable[[], None]) -> int:
    """Bound canvas growth and all frame work before the compositor opens the GIF."""
    width, height = _number(head, 6, 2, "little"), _number(head, 8, 2, "little")
    _pixels(width, height, policy)
    flags = head[10]
    file.seek(13 + ((3 << ((flags & 7) + 1)) if flags & 0x80 else 0))
    count = 0
    total = 0
    while file.tell() < size:
        check_time()
        marker = file.read(1)
        if marker == b";":
            if count and file.tell() == size:
                return count
            break
        if marker == b",":
            descriptor = file.read(9)
            if len(descriptor) != 9:
                break
            x, y, frame_width, frame_height = (
                _number(descriptor, offset, 2, "little") for offset in (0, 2, 4, 6)
            )
            _pixels(frame_width, frame_height, policy)
            width, height = max(width, x + frame_width), max(height, y + frame_height)
            total += _pixels(width, height, policy)
            count += 1
            if policy is not None:
                _check_work(count, total, policy)
            flags = descriptor[8]
            palette_size = (3 << ((flags & 7) + 1)) if flags & 0x80 else 0
            file.seek(palette_size + 1, os.SEEK_CUR)  # Local palette and LZW minimum code size.
        elif marker == b"!":
            file.seek(1, os.SEEK_CUR)  # Extension label, before its sub-blocks.
        else:
            break

        while file.tell() < size:
            check_time()
            block_size = file.read(1)
            if not block_size:
                raise ImageValidationError(ImageValidationCode.MALFORMED_IMAGE)
            if block_size == b"\0":
                break
            file.seek(block_size[0], os.SEEK_CUR)
    raise ImageValidationError(ImageValidationCode.MALFORMED_IMAGE)


def _avif_brand(file: BinaryIO, head: bytes, size: int, check_time: Callable[[], None]) -> bool:
    box_size = _number(head, 0, 4)
    if box_size < 16 or box_size > size or box_size % 4:
        raise ImageValidationError(ImageValidationCode.MALFORMED_IMAGE)
    brands = (b"avif", b"avis")
    if head[8:12] in brands:
        return True
    file.seek(16)
    remaining = box_size - 16
    while remaining:
        check_time()
        block = file.read(min(remaining, 16 * 1024))
        if not block:
            raise ImageValidationError(ImageValidationCode.MALFORMED_IMAGE)
        if any(block[i:i + 4] in brands for i in range(0, len(block), 4)):
            return True
        remaining -= len(block)
    return False


def _identify(file: BinaryIO, size: int, policy: ImageValidationPolicy | None,
              check_time: Callable[[], None]) -> tuple[str, int | None]:
    head = file.read(32)
    if head.startswith(b"\xff\xd8\xff"):
        file.seek(max(0, size - 2))
        if size >= 5 and file.read(2) == b"\xff\xd9":
            return "JPEG", None
    elif head.startswith(b"\x89PNG\r\n\x1a\n"):
        if size >= 33 and head[12:16] == b"IHDR" and _number(head, 8, 4) == 13:
            _pixels(_number(head, 16, 4), _number(head, 20, 4), policy)
            _png_structure(file, size, check_time)
            return "PNG", None
    elif head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        if size >= 20 and _number(head, 4, 4, "little") + 8 == size and head[12:16] in (b"VP8 ", b"VP8L", b"VP8X"):
            return "WEBP", None
    elif head.startswith((b"GIF87a", b"GIF89a")):
        if size >= 14:
            return "GIF", _gif_structure(file, head, size, policy, check_time)
    elif head.startswith(b"BM"):
        if size >= 26 and _number(head, 2, 4, "little") == size and 26 <= _number(head, 10, 4, "little") < size:
            return "BMP", None
    elif head[4:8] == b"ftyp":
        if _avif_brand(file, head, size, check_time):
            return "AVIF", None
        raise ImageValidationError(ImageValidationCode.UNSUPPORTED_FORMAT)
    elif head.startswith((b"II*\x00", b"MM\x00*", b"\x00\x00\x01\x00")):
        raise ImageValidationError(ImageValidationCode.UNSUPPORTED_FORMAT)
    else:
        raise ImageValidationError(ImageValidationCode.INVALID_SIGNATURE)
    raise ImageValidationError(ImageValidationCode.MALFORMED_IMAGE)


def _open_image(file: BinaryIO, format_name: str):
    file.seek(0)
    return Image.open(file, formats=[format_name])


def _validate_decoding(file: BinaryIO, format_name: str, gif_frames: int | None,
                       policy: ImageValidationPolicy, check_time: Callable[[], None]) -> tuple[int, int, int]:
    try:
        with _open_image(file, format_name) as header:
            check_time()
            width, height = header.size
            pixels = _pixels(width, height, policy)
            frames = gif_frames if gif_frames is not None else getattr(header, "n_frames", 1)
            if frames <= 0:
                raise ImageValidationError(ImageValidationCode.MALFORMED_IMAGE)
            # A GIF frame can grow its canvas. Its preflight counted each canvas size.
            if gif_frames is None:
                _check_work(frames, frames * pixels, policy)
            header.verify()
            check_time()
    except _PIL_INVALID:
        raise ImageValidationError(ImageValidationCode.MALFORMED_IMAGE) from None

    try:
        with _open_image(file, format_name) as image:
            total = 0
            for index in range(frames):
                check_time()
                image.seek(index)
                total += _pixels(*image.size, policy)
                _check_work(index + 1, total, policy)
                image.load()
                check_time()
    except _PIL_INVALID:
        raise ImageValidationError(ImageValidationCode.DECODE_FAILED) from None
    return width, height, frames


def validate_image(media: DownloadedMedia, *, policy: ImageValidationPolicy) -> ValidatedImage:
    """Inspect the downloader's file while its context owns it, returning only metadata.

    Use a worker with an enforceable time and memory budget for untrusted media.
    Clock checks are cooperative and cannot interrupt a synchronous native decode.
    """
    deadline = monotonic() + policy.max_seconds

    def check_time():
        if monotonic() >= deadline:
            raise ImageValidationError(ImageValidationCode.RESOURCE_LIMIT_EXCEEDED)

    try:
        fd = os.open(media.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not S_ISREG(info.st_mode) or info.st_size != media.size_bytes:
                raise ImageValidationError(ImageValidationCode.FILE_UNAVAILABLE)
            if info.st_size == 0:
                raise ImageValidationError(ImageValidationCode.EMPTY_FILE)
            if info.st_size > policy.max_bytes:
                raise ImageValidationError(ImageValidationCode.BYTE_LIMIT_EXCEEDED)
            check_time()
            format_name, gif_frames = _identify(file, info.st_size, policy, check_time)
            mime, extension, feature = _FORMATS[format_name]
            Image.init()
            if (format_name not in Image.OPEN or ImageFile.LOAD_TRUNCATED_IMAGES
                    or (feature is not None and not features.check(feature))):
                raise ImageValidationError(ImageValidationCode.DECODER_UNAVAILABLE)
            check_time()
            width, height, frames = _validate_decoding(file, format_name, gif_frames, policy, check_time)
            return ValidatedImage(format_name, mime, extension, info.st_size, width, height, width * height, frames)
    except _PIL_BOMB:
        raise ImageValidationError(ImageValidationCode.PIXEL_LIMIT_EXCEEDED) from None
    except ImportError:
        raise ImageValidationError(ImageValidationCode.DECODER_UNAVAILABLE) from None
    except MemoryError:
        raise ImageValidationError(ImageValidationCode.RESOURCE_LIMIT_EXCEEDED) from None
    except OSError:
        raise ImageValidationError(ImageValidationCode.FILE_UNAVAILABLE) from None
