"""Offline download authorization contracts; no Firebase initialization or I/O."""
import hashlib
import importlib.util
from io import BytesIO
from pathlib import Path
import sys
import types
import unittest
from urllib.parse import quote
from unittest.mock import Mock, patch

from google.api_core.exceptions import NotFound, PreconditionFailed
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
firebase = types.ModuleType('app.services.firebase')
firebase.db = Mock()
firebase.bucket = Mock()
spec = importlib.util.spec_from_file_location(
    'tested_download_routes', Path(__file__).resolve().parents[1] / 'app/routes/download.py')
routes = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {'app.services.firebase': firebase}):
    spec.loader.exec_module(routes)


def fixture(name):
    from test_image_validation import fixture as image_fixture
    return image_fixture(name)


class DownloadAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.bucket = Mock()
        self.bucket.name = 'test-bucket'
        self.snapshot = self.db.collection.return_value.document.return_value.collection.return_value.document.return_value.get.return_value
        self.snapshot.exists = True
        self.item = {'imageUrl': self.url('users/alice/swaps/result.png')}
        self.snapshot.to_dict.side_effect = lambda: self.item
        self.bucket.blob.return_value.content_type = 'image/png'
        self.bucket.blob.return_value.download_as_bytes.return_value = fixture('png')
        for name, value in [('db', self.db), ('bucket', self.bucket), ('create_video_access', Mock(return_value={'url':'https://storage.googleapis.com/demo/v.mp4?X-Goog-Signature=fake','contentType':'video/mp4'}))]:
            p = patch.object(routes, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.app = FastAPI()
        self.app.include_router(routes.router)
        self.client = TestClient(self.app)
        self.app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser('alice', {})

    @staticmethod
    def url(path, bucket='test-bucket'):
        return f'https://firebasestorage.googleapis.com/v0/b/{bucket}/o/{quote(path, safe="")}?alt=media&token=not-a-real-token'

    def get(self, uid='alice'):
        return self.client.get(f'/download/{uid}/item', params={'delivery':'direct'})

    def test_own_supported_results_and_legacy_missing_type(self):
        for kind, folder, field, mime in [
            (None, 'swaps', 'imageUrl', 'image/png'),
            ('face-swap', 'swaps', 'imageUrl', 'image/png'),
            ('image-generation', 'images/batch/0', 'imageUrl', 'image/png'),
            ('video-generation', 'videos', 'videoUrl', 'video/mp4'),
        ]:
            self.item = {field: self.url(f'users/alice/{folder}/result.png')}
            if kind:
                self.item['type'] = kind
            self.bucket.blob.return_value.content_type = mime
            response = self.get()
            self.assertEqual(response.status_code, 200)
            if kind == 'video-generation':
                self.assertEqual(response.json()['contentType'], mime)
                continue
            self.assertEqual(response.content, fixture('png'))
            self.assertEqual(response.headers['content-type'], mime)
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            self.assertNotIn('token', str(response.headers))

    def assert_image_response(self, raw, mime, extension):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, raw)
        self.assertEqual(hashlib.sha256(response.content).digest(), hashlib.sha256(raw).digest())
        self.assertEqual(response.headers['content-type'], mime)
        self.assertEqual(response.headers['content-disposition'], f'attachment; filename="xia-face-swap-item.{extension}"')
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        self.assertEqual(response.headers['cache-control'], 'private, no-store')

    def test_all_supported_formats_with_unreliable_legacy_metadata(self):
        from test_image_validation import FORMATS

        blob = self.bucket.blob.return_value
        for name, (_, mime, extension) in FORMATS.items():
            raw = fixture(name)
            with self.subTest(name=name):
                blob.content_type = {'jpeg': None, 'webp': 'application/octet-stream',
                                     'gif': 'image/png', 'bmp': 'text/plain'}.get(name, mime)
                blob.download_as_bytes.return_value = raw
                self.assert_image_response(raw, mime, extension)
        self.assertEqual(blob.download_as_bytes.call_count, len(FORMATS))
        blob.download_as_bytes.assert_called_with(raw_download=True)

    def test_keeps_animation_transparency_and_exif_bytes(self):
        from test_image_validation import FORMATS, animated

        blob = self.bucket.blob.return_value
        for format_name in ('GIF', 'PNG', 'WEBP', 'AVIF'):
            with self.subTest(format_name=format_name):
                raw = animated(format_name)
                with Image.open(BytesIO(raw)) as image:
                    self.assertEqual(image.n_frames, 2)
                blob.download_as_bytes.return_value = raw
                self.assert_image_response(raw, *FORMATS[format_name.lower()][1:])

        for format_name in ('PNG', 'JPEG'):
            buffer = BytesIO()
            mode = 'RGBA' if format_name == 'PNG' else 'RGB'
            with Image.new(mode, (6, 8)) as image:
                exif = image.getexif()
                exif[274] = 6
                image.save(buffer, format=format_name, exif=exif)
            raw = buffer.getvalue()
            blob.download_as_bytes.return_value = raw
            self.assert_image_response(raw, *FORMATS[format_name.lower()][1:])

    def test_unknown_or_truncated_bytes_do_not_inherit_png_metadata(self):
        blob = self.bucket.blob.return_value
        for raw in (b'<html>fixture</html>', fixture('png')[:-4], fixture('jpeg')[:-2], b''):
            with self.subTest(size=len(raw)):
                blob.download_as_bytes.return_value = raw
                response = self.get()
                self.assertEqual(response.status_code, 415)
                self.assertNotIn('content-disposition', response.headers)

    def test_filename_uses_safe_fallback_for_untrusted_metadata(self):
        self.item['createdAt'] = '2026-01-01\r\nX-Fixture: injected'
        self.assert_image_response(fixture('png'), 'image/png', 'png')
        self.assertEqual(self.client.get('/download/alice/item%0D%0AX-Fixture').status_code, 400)

    def test_managed_download_uses_verified_mime_without_probing_and_pins_generation(self):
        from app.services.storage_results import ManagedLibraryObject

        blob = self.bucket.blob.return_value
        raw = fixture('jpeg')
        blob.generation, blob.size, blob.content_type = 7, len(raw), 'image/jpeg'
        blob.content_encoding = None
        blob.download_as_bytes.return_value = raw
        managed = ManagedLibraryObject(
            'alice', 'a' * 64, 0, 'users/alice/swaps/result.png', '7',
            hashlib.sha256(raw).hexdigest(), 'image/jpeg', len(raw), 'item',
        )
        with patch.object(routes, 'resolve_managed_library_object', return_value=managed), \
             patch.object(routes, 'identify_download_image', side_effect=AssertionError('must not probe managed bytes')):
            self.assert_image_response(raw, 'image/jpeg', 'jpg')
            blob.download_as_bytes.assert_called_once_with(if_generation_match=7, raw_download=True)
            blob.download_as_bytes.side_effect = PreconditionFailed('fixture')
            self.assertEqual(self.get().status_code, 409)
            blob.content_type = 'image/png'
            self.assertEqual(self.get().status_code, 409)
            self.assertEqual(blob.download_as_bytes.call_count, 2)

    def test_other_user_denied_before_admin_lookup(self):
        self.assertEqual(self.get('bob').status_code, 403)
        self.db.collection.assert_not_called()

    def test_missing_and_invalid_authentication(self):
        self.app.dependency_overrides.clear()
        self.assertEqual(self.get().status_code, 401)
        with patch('app.dependencies.auth.auth.verify_id_token', side_effect=ValueError):
            response = self.client.get('/download/alice/item', headers={'Authorization': 'Bearer invalid'})
        self.assertEqual(response.status_code, 401)
        self.db.collection.assert_not_called()

    def test_missing_record_and_object(self):
        self.snapshot.exists = False
        self.assertEqual(self.get().status_code, 404)
        self.bucket.blob.assert_not_called()
        self.snapshot.exists = True
        self.bucket.blob.return_value.reload.side_effect = NotFound('missing')
        self.assertEqual(self.get().status_code, 404)

    def test_untrusted_references_never_access_storage(self):
        urls = [
            self.url('users/bob/swaps/result.png'),
            self.url('users/alice/swaps/../bob/result.png'),
            self.url('users/alice/swaps/%2e%2e/result.png'),
            self.url('users/alice/swaps/\\result.png'),
            self.url('users/alice/swaps//result.png'),
            self.url('face-swap/alice/result.png'),
            self.url('users/alice-evil/swaps/result.png'),
            self.url('users/alice/swaps/result.png', 'other-bucket'),
            'https://external.invalid/o/users%2Falice%2Fswaps%2Fresult.png',
            self.url('users/alice/swaps/result.png').replace('https:', 'http:'),
            self.url('users/alice/swaps/result.png').replace('.com/', '.com.evil/'),
            123,
        ]
        for url in urls:
            with self.subTest(url=url):
                self.item = {'imageUrl': url}
                response = self.get()
                self.assertEqual(response.status_code, 403)
                self.assertNotIn('not-a-real-token', response.text)
                self.bucket.blob.assert_not_called()

    def test_invalid_type_and_missing_url(self):
        self.item = {'type': 'unknown'}
        self.assertEqual(self.get().status_code, 400)
        self.item = {}
        self.assertEqual(self.get().status_code, 404)


if __name__ == '__main__':
    unittest.main()
