"""Server-side image validation against shared browser fixtures and synthetic data."""
import base64
from dataclasses import replace
import hashlib
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zlib import crc32

import httpcore
from PIL import GifImagePlugin, Image, ImageFile, features

from app.services import image_validation as images, media_download
from test_media_download import ADDRESS, LIMITS, POLICY, URL, ip_address, response


POLICY_IMAGE = images.ImageValidationPolicy(max_frames=8, max_total_pixels=64_000_000)
FIXTURE_FILE = Path(__file__).resolve().parents[2] / "Frontend/tests/fixtures/generatedImages.mjs"
FIXTURES = json.loads(FIXTURE_FILE.read_text().split("export const images = ", 1)[1].split(";", 1)[0])
FORMATS = {
    "jpeg": ("JPEG", "image/jpeg", "jpg"),
    "png": ("PNG", "image/png", "png"),
    "webp": ("WEBP", "image/webp", "webp"),
    "gif": ("GIF", "image/gif", "gif"),
    "bmp": ("BMP", "image/bmp", "bmp"),
    "avif": ("AVIF", "image/avif", "avif"),
}


def fixture(name):
    return base64.b64decode(FIXTURES[name])


def digest(data):
    return hashlib.sha256(data).hexdigest()


def animated(format_name):
    buffer = BytesIO()
    with Image.new("RGB", (7, 9), "red") as first, Image.new("RGB", (7, 9), "blue") as second:
        first.save(buffer, format=format_name, save_all=True, append_images=[second], duration=100, loop=0)
    return buffer.getvalue()


class ImageValidationTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def download(self, raw, mime=None):
        # The filename is intentionally unrelated to the actual format.
        path = self.parent / "sensitive-temporary-name.mp4"
        path.write_bytes(raw)
        return media_download.DownloadedMedia(path, len(raw), digest(raw), mime)

    def fails(self, code, downloaded, policy=POLICY_IMAGE):
        with self.assertRaises(images.ImageValidationError) as caught:
            images.validate_image(downloaded, policy=policy)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)
        self.assertNotIn(str(downloaded.path), str(caught.exception))

    def test_accepts_the_same_six_frontend_fixtures_and_preserves_sha256(self):
        for name, expected in FORMATS.items():
            with self.subTest(name=name):
                if name == "avif" and not features.check("avif"):
                    self.fails("decoder_unavailable", self.download(fixture(name), "image/avif"))
                    continue
                raw = fixture(name)
                downloaded = self.download(raw)
                result = images.validate_image(downloaded, policy=POLICY_IMAGE)
                self.assertEqual((result.format, result.mime, result.extension), expected)
                self.assertEqual((result.width, result.height, result.pixels), (2, 3, 6))
                self.assertEqual(result.size_bytes, len(raw))
                self.assertFalse(result.is_animated)
                self.assertEqual(result.frame_count, 1)
                self.assertEqual(downloaded.path.read_bytes(), raw)
                self.assertEqual(digest(downloaded.path.read_bytes()), downloaded.sha256)

    def test_mime_mismatch_generic_and_missing_mime_are_ignored_like_generated_images(self):
        for mime in (None, "", "application/octet-stream", "image/jpeg", "text/plain"):
            with self.subTest(mime=mime):
                result = images.validate_image(self.download(fixture("png"), mime), policy=POLICY_IMAGE)
                self.assertEqual((result.format, result.mime, result.extension), FORMATS["png"])

    def test_exif_bytes_and_orientation_are_preserved(self):
        buffer = BytesIO()
        with Image.new("RGB", (7, 9), "green") as image:
            exif = image.getexif()
            exif[274] = 6
            exif[270] = "Synthetic attribution"
            image.save(buffer, format="JPEG", exif=exif)
        raw = buffer.getvalue()
        downloaded = self.download(raw)
        result = images.validate_image(downloaded, policy=POLICY_IMAGE)
        self.assertEqual((result.width, result.height), (7, 9))
        self.assertEqual(digest(downloaded.path.read_bytes()), downloaded.sha256)
        with Image.open(downloaded.path) as loaded:
            self.assertEqual(loaded.getexif()[274], 6)
            self.assertEqual(loaded.getexif()[270], "Synthetic attribution")

    def test_unavailable_changed_size_symlink_empty_and_unknown_files(self):
        missing = self.parent / "private-missing-image"
        self.fails("file_unavailable", media_download.DownloadedMedia(missing, 5, "", None))
        downloaded = self.download(fixture("png"))
        self.fails("file_unavailable", replace(downloaded, size_bytes=1))
        link = self.parent / "symlink"
        link.symlink_to(downloaded.path)
        self.fails("file_unavailable", replace(downloaded, path=link))
        self.fails("empty_file", self.download(b""))
        self.fails("invalid_signature", self.download(b"<html>private diagnostic</html>", "image/png"))
        self.fails("unsupported_format", self.download(b"II*\x00" + bytes(24), "image/tiff"))

    def test_malformed_signatures_and_truncation_by_format(self):
        for name in ("jpeg", "png", "webp", "gif", "bmp"):
            with self.subTest(name=name):
                self.fails("malformed_image", self.download(fixture(name)[:-2]))
        broken = bytearray(fixture("png"))
        # Flip a byte in IDAT, leaving the chunk structure and IEND in place.
        broken[43] ^= 1
        self.fails("malformed_image", self.download(broken))

    def test_byte_and_pixel_rejection_precede_pillow(self):
        original = fixture("png")
        with patch.object(images.Image, "open", side_effect=AssertionError("entered decoder")):
            self.fails("byte_limit_exceeded", self.download(original),
                       replace(POLICY_IMAGE, max_bytes=len(original) - 1))
            self.fails("pixel_limit_exceeded", self.download(original), replace(POLICY_IMAGE, max_pixels=5))
            for width, code in [(0, "invalid_dimensions"), (1_000_000_000, "pixel_limit_exceeded")]:
                broken = bytearray(original)
                broken[16:20] = width.to_bytes(4, "big")
                broken[29:33] = crc32(broken[12:29]).to_bytes(4, "big")
                self.fails(code, self.download(broken))

    def test_pillow_bomb_protection_remains_active_and_globals_are_not_changed(self):
        original_pixels = Image.MAX_IMAGE_PIXELS
        original_truncated = ImageFile.LOAD_TRUNCATED_IMAGES
        with patch.object(Image, "MAX_IMAGE_PIXELS", 2):
            self.fails("pixel_limit_exceeded", self.download(fixture("jpeg")))
            self.assertEqual(Image.MAX_IMAGE_PIXELS, 2)
        with patch.object(ImageFile, "LOAD_TRUNCATED_IMAGES", True):
            self.fails("decoder_unavailable", self.download(fixture("jpeg")))
            self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, True)
        self.assertEqual(Image.MAX_IMAGE_PIXELS, original_pixels)
        self.assertEqual(ImageFile.LOAD_TRUNCATED_IMAGES, original_truncated)

    def test_native_decode_failure_is_sanitized_and_not_treated_as_a_valid_signature(self):
        malformed_payload = bytearray(fixture("png"))
        idat = malformed_payload.index(b"IDAT")
        length = int.from_bytes(malformed_payload[idat - 4:idat], "big")
        end = idat + 4 + length
        # Preserve the container CRC so verification alone cannot reject it.
        malformed_payload[idat + 4] = 0
        malformed_payload[end:end + 4] = crc32(malformed_payload[idat:end]).to_bytes(4, "big")
        self.fails("decode_failed", self.download(malformed_payload))
        with patch.object(GifImagePlugin.GifImageFile, "load",
                          side_effect=OSError("private diagnostic /tmp/path")):
            self.fails("decode_failed", self.download(fixture("gif")))

    def test_all_frames_of_supported_animations_are_decoded(self):
        for format_name in ("GIF", "PNG", "WEBP", "AVIF"):
            if format_name == "AVIF" and not features.check("avif"):
                continue
            with self.subTest(format_name=format_name):
                raw = animated(format_name)
                downloaded = self.download(raw, "application/octet-stream")
                result = images.validate_image(downloaded, policy=POLICY_IMAGE)
                self.assertEqual((result.format, result.frame_count, result.is_animated), (format_name, 2, True))
                self.assertEqual(digest(downloaded.path.read_bytes()), downloaded.sha256)
                self.fails("resource_limit_exceeded", downloaded, replace(POLICY_IMAGE, max_frames=1))
                self.fails("resource_limit_exceeded", downloaded, replace(POLICY_IMAGE, max_total_pixels=100))

    def test_failure_decoding_later_gif_frame_is_not_accepted(self):
        original_load = GifImagePlugin.GifImageFile.load
        calls = []

        def load(image):
            calls.append(image.tell())
            if image.tell() == 1:
                raise OSError("private frame diagnostic")
            return original_load(image)

        with patch.object(GifImagePlugin.GifImageFile, "load", load):
            self.fails("decode_failed", self.download(animated("GIF")))
        self.assertIn(0, calls)
        self.assertIn(1, calls)

    def test_decoder_support_and_time_budget_fail_safely(self):
        with patch.object(images.features, "check", return_value=False):
            self.fails("decoder_unavailable", self.download(fixture("avif")))
        with patch.object(images, "monotonic", side_effect=[0, 21]):
            self.fails("resource_limit_exceeded", self.download(fixture("png")))

    def test_invalid_limits(self):
        for fields in ({"max_bytes": 0}, {"max_pixels": -1}, {"max_frames": True},
                       {"max_total_pixels": 1.5}, {"max_seconds": 0}, {"max_seconds": float("inf")},
                       {"max_seconds": float("nan")}, {"max_seconds": 10**500}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                replace(POLICY_IMAGE, **fields)


class DownloadValidationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.resolve = self.enterContext(patch.object(media_download, "_resolve_addresses", new_callable=AsyncMock))
        self.resolve.return_value = [ip_address(ADDRESS)]
        self.connect = self.enterContext(patch.object(httpcore.AnyIOBackend, "connect_tcp", new_callable=AsyncMock))

    async def test_validator_reads_original_while_downloader_owns_lifetime(self):
        raw = fixture("png")
        wire = response(raw[:15], raw[15:],
                        headers=f"Content-Length: {len(raw)}\r\nContent-Type: text/plain\r\n".encode())
        self.connect.return_value = wire
        async with media_download.download_media(
            URL, policy=POLICY, limits=replace(LIMITS, max_bytes=len(raw), max_temporary_bytes=len(raw)),
            temporary_parent=self.parent,
        ) as downloaded:
            self.assertGreater(wire.closed, 0)
            self.assertEqual(downloaded.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(downloaded.path.parent.stat().st_mode & 0o777, 0o700)
            result = images.validate_image(downloaded, policy=POLICY_IMAGE)
            self.assertEqual(result.mime, "image/png")
            self.assertEqual(downloaded.path.read_bytes(), raw)
            self.assertEqual(digest(raw), downloaded.sha256)
            self.assertEqual(digest(downloaded.path.read_bytes()), downloaded.sha256)
        self.assertFalse(downloaded.path.exists())
        self.assertEqual(list(self.parent.iterdir()), [])

    async def test_validation_failure_leaves_cleanup_with_downloader(self):
        self.connect.return_value = response(b"non-image fixture")
        with self.assertRaises(images.ImageValidationError) as caught:
            async with media_download.download_media(
                URL, policy=POLICY, limits=LIMITS, temporary_parent=self.parent,
            ) as downloaded:
                images.validate_image(downloaded, policy=POLICY_IMAGE)
        self.assertEqual(caught.exception.code, "invalid_signature")
        self.assertFalse(downloaded.path.exists())
        self.assertEqual(list(self.parent.iterdir()), [])

    async def test_downloader_limit_stops_before_validation(self):
        self.connect.return_value = response(fixture("png"))
        with self.assertRaises(media_download.MediaDownloadError) as caught:
            async with media_download.download_media(
                URL, policy=POLICY, limits=LIMITS, temporary_parent=self.parent,
            ):
                self.fail("oversized download reached validation")
        self.assertEqual(caught.exception.code, "byte_limit_exceeded")
        self.assertEqual(list(self.parent.iterdir()), [])
