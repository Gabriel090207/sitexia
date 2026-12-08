"""Managed image access through real Firestore, GCS SDK and a local RSA signer."""
import hashlib
import io
import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
from uuid import uuid4

if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
    raise unittest.SkipTest("requires dedicated loopback Firestore Emulator")

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage
from google.cloud.storage import Blob, _signing
from google.oauth2.service_account import Credentials
from urllib3.response import HTTPResponse

import test_managed_image_progress_emulator as progress
from app.services import image_access
from app.services.media_transfer_paths import managed_item_id
from test_download_authorization import routes as download_routes
from test_media_publication import SimulatedBlob, SimulatedBucket
from test_video_access import routes as media_routes, service as video_access

OWNER = {"Authorization": "Bearer fixture-owner"}
OUTSIDER = {"Authorization": "Bearer fixture-other"}


class RecordingBlob(SimulatedBlob):
    cache_control = None

    def upload_from_file(self, stream, **kwargs):
        super().upload_from_file(stream, **kwargs)
        self.bucket.cache_control[self.path] = self.cache_control


class PublicationBucket(SimulatedBucket):
    def __init__(self):
        super().__init__()
        self.cache_control = {}

    def blob(self, path, chunk_size):
        return RecordingBlob(self, path, chunk_size)


class MetadataWire(requests.adapters.BaseAdapter):
    """Expose only the simulated publication bucket to the installed GCS SDK."""

    def __init__(self, testcase, published):
        self.testcase = testcase
        self.published = published
        self.calls = []
        self.before_metadata = lambda: None

    def close(self):
        pass

    def send(self, request, **options):
        url = urlsplit(request.url)
        query = dict(parse_qsl(url.query))
        bucket = self.published
        prefix = f"/storage/v1/b/{bucket.name}/o/"
        t = self.testcase
        t.assertEqual(url.netloc, "storage.googleapis.com")
        t.assertTrue(url.path.startswith(prefix), url.path)
        path = unquote(url.path.removeprefix(prefix))
        self.calls.append((request.method, path, query))
        if request.method == "GET" and query.get("alt") != "media":
            self.before_metadata()

        status, headers, body = 200, {"Content-Type": "application/json"}, b""
        if path not in bucket.objects:
            status, body = 404, b'{"error":{"message":"absent private fixture"}}'
        else:
            data, mime, metadata, generation = bucket.objects[path]
            if (query.get("ifGenerationMatch", str(generation)) != str(generation)
                    or query.get("generation", str(generation)) != str(generation)
                    or query.get("ifMetagenerationMatch", "1") != "1"):
                status, body = 412, b'{"error":{"message":"conflicting private fixture"}}'
            elif request.method == "DELETE":
                self.testcase.assertEqual(query["generation"], str(generation))
                self.testcase.assertEqual(query["ifGenerationMatch"], str(generation))
                del bucket.objects[path]
                status = 204
            elif request.method == "GET" and query.get("alt") == "media":
                headers["Content-Type"] = mime
                body = data
            elif request.method == "GET":
                body = json.dumps({
                    "bucket": bucket.name, "name": path, "size": str(len(data)), "contentType": mime,
                    "metadata": metadata, "generation": str(generation), "metageneration": "1",
                    "cacheControl": bucket.cache_control.get(path),
                    "mediaLink": f"https://storage.googleapis.com{prefix}{quote(path, safe='')}?alt=media",
                }).encode()
            else:
                t.fail(f"Unexpected GCS method {request.method}")
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response.headers["Content-Length"] = str(len(body))
        response.raw = HTTPResponse(body=io.BytesIO(body), headers=response.headers, preload_content=False)
        response._content = body
        response.request = request
        response.url = request.url
        return response


def verify_signature(url, public_key, *, method="GET", generation=None):
    """Reconstruct the XML GET canonical request from the wire, then verify its signature."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    signature = bytes.fromhex(query.pop("X-Goog-Signature"))
    if generation is not None:
        query["generation"] = generation
    canonical_query = urlencode(sorted(query.items()), quote_via=quote)
    request = "\n".join((
        method, parts.path, canonical_query, f"host:{parts.netloc}\n", "host", "UNSIGNED-PAYLOAD",
    ))
    credential_scope = query["X-Goog-Credential"].split("/", 1)[1]
    payload = "\n".join((
        query["X-Goog-Algorithm"], query["X-Goog-Date"], credential_scope,
        hashlib.sha256(request.encode("ascii")).hexdigest(),
    ))
    public_key.verify(signature, payload.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())


class ManagedImageAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.credentials = Credentials.from_service_account_info({
            "client_email": "local-signing-fixture@example.invalid",
            "token_uri": "https://token.invalid",
            "private_key": cls.key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
            ).decode(),
        })

    def setUp(self):
        self.fixture = progress.ManagedImageProgressTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.media = self.fixture.media
        self.uid = self.fixture.uid
        self.published = PublicationBucket()
        self.media.bucket = self.published
        session = AuthorizedSession(AnonymousCredentials())
        self.addCleanup(session.close)
        self.wire = MetadataWire(self, self.published)
        for scheme in ("https://", "http://"):
            session.mount(scheme, self.wire)
        self.bucket = storage.Client(project="demo-xiaswap-finance-tests", credentials=self.credentials,
                                     _http=session).bucket(self.published.name)
        # Each backend entry point sees the same named bucket and object evidence.
        self.enterContext(patch.object(progress.base.firebase_stub, "bucket", self.bucket))
        self.enterContext(patch.object(download_routes, "bucket", self.bucket))
        self.enterContext(patch.object(download_routes, "db", self.fixture.db))
        self.enterContext(patch.object(video_access, "bucket", self.bucket))
        self.enterContext(patch.object(video_access, "db", self.fixture.db))
        app = FastAPI()
        for routes in (progress.routes, media_routes, download_routes):
            app.include_router(routes.router)
        self.client = self.enterContext(TestClient(app))

    def request(self, item_id, headers=OWNER):
        return self.client.post(f"/media/{item_id}/image-access", headers=headers)

    def batch(self, ids, headers=OWNER):
        return self.client.post("/media/image-access/batch", json={"itemIds": ids}, headers=headers)

    def delete(self, item_id):
        return self.client.delete(f"/media/{item_id}", headers=OWNER)

    def bind(self, quantity=1, colors=("red",)):
        identity = self.media.bind(quantity, colors)
        self.fixture.process(identity)
        return identity

    def position(self, identity, index=0):
        return self.fixture.manifest(identity).get().to_dict()["positions"][index]

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["detail"]["code"], code)
        self.assertNotIn("private fixture", response.text)
        self.assertNotIn("X-Goog-Signature", response.text)

    def assert_access(self, response, identity, index=0):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        body = response.json()
        self.assertEqual(set(body), {"itemId", "url", "expiresAt", "mimeType"})
        item_id = managed_item_id(identity.key, index)
        proof = self.position(identity, index)["publication"]
        self.assertEqual(body["itemId"], item_id)
        self.assertEqual(body["mimeType"], proof["mime"])
        url = urlsplit(body["url"])
        self.assertEqual(url.scheme, "https")
        self.assertEqual(url.netloc, "storage.googleapis.com")
        self.assertEqual(unquote(url.path), f"/{self.bucket.name}/{proof['object_path']}")
        query = dict(parse_qsl(url.query))
        self.assertEqual(query["X-Goog-Algorithm"], "GOOG4-RSA-SHA256")
        self.assertEqual(query["generation"], proof["object_generation"])
        self.assertEqual(query["response-content-type"], body["mimeType"])
        self.assertEqual(query["response-content-disposition"], "inline")
        issued = datetime.strptime(query["X-Goog-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        expires = datetime.fromisoformat(body["expiresAt"])
        self.assertEqual(expires, issued + timedelta(seconds=int(query["X-Goog-Expires"])))
        self.assertLessEqual((expires - issued).total_seconds(), 300)
        self.assertGreater((expires - issued).total_seconds(), 295)
        verify_signature(body["url"], self.key.public_key())
        with self.assertRaises(InvalidSignature):
            verify_signature(body["url"], self.key.public_key(), method="PUT")
        with self.assertRaises(InvalidSignature):
            verify_signature(body["url"], self.key.public_key(), generation="92")
        return body, expires

    def test_real_worker_v1_and_v4_for_lots_including_montage_and_duplicates(self):
        for quantity, count in ((1, 1), (4, 4), (4, 5), (9, 9), (9, 10)):
            with self.subTest(quantity=quantity, count=count):
                identity = self.bind(quantity, ["red"] * count)
                response = self.client.get(f"/image-generation/v1/tasks/{identity.task_id}", headers=OWNER)
                self.assertEqual(response.status_code, 200, response.text)
                transfer = response.json()["transfer"]
                self.assertEqual(transfer["status"], "READY")
                self.assertEqual([item["position"] for item in transfer["items"]], list(range(count)))
                self.assertEqual(transfer["items"][0]["role"], "montage" if count > quantity else "result")
                ids = [item["itemId"] for item in transfer["items"]]
                self.assertEqual(len(set(ids)), count)
                before = len(self.wire.calls)
                direct, _ = self.assert_access(self.request(ids[0]), identity)
                batch = self.batch(ids)
                self.assertEqual(batch.status_code, 200, batch.text)
                self.assertEqual(batch.headers["cache-control"], "private, no-store")
                for index, item in enumerate(batch.json()["items"]):
                    self.assertEqual(item["status"], "AVAILABLE")
                    self.assertEqual(item["itemId"], ids[index])
                    verify_signature(item["url"], self.key.public_key())
                    path = self.position(identity, index)["publication"]["object_path"]
                    data = self.published.objects[path][0]
                    self.assertEqual(hashlib.sha256(data).hexdigest(), self.position(identity, index)["publication"]["sha256"])
                self.assertEqual(direct["itemId"], ids[0])
                self.assertEqual(len(self.wire.calls[before:]), 2 * (count + 1))
                self.assertTrue(all(method == "GET" and query.get("alt") != "media"
                                    for method, _, query in self.wire.calls[before:]))
                self.assertTrue(all("ifGenerationMatch" in query for _, _, query in self.wire.calls[before:]))
        self.media.finance.balances(2.5, 0)
        self.assertEqual(self.media.provider.await_count, 5)

    def test_partial_batch_and_authorization_denials(self):
        identity = self.bind(4, ("red", b"invalid image"))
        first, failed = (managed_item_id(identity.key, i) for i in (0, 1))
        fake_id = "xia-media-" + uuid4().hex * 2
        progress_response = self.fixture.get(identity.task_id)
        self.assertEqual(progress_response.json()["transfer"]["status"], "PARTIAL")
        self.assertEqual(self.request(first, {}).status_code, 401)
        before = len(self.wire.calls)
        missing = self.request(fake_id)
        self.assert_error(missing, 404, "image_access_not_found")
        self.assertEqual(self.request(first, OUTSIDER).json(), missing.json())
        self.assert_error(self.request(failed), 404, "image_access_not_found")
        self.assert_error(self.request("%20"), 400, "image_access_invalid_item_id")
        self.assertEqual(len(self.wire.calls), before)
        self.assertEqual(self.batch([first], {}).status_code, 401)
        for ids in ([], [first] * 11):
            self.assert_error(self.batch(ids), 400, "image_access_invalid_batch")
        before = len(self.wire.calls)
        result = self.batch([fake_id, first, failed, first])
        self.assertEqual(result.status_code, 200, result.text)
        items = result.json()["items"]
        self.assertEqual([item["itemId"] for item in items], [fake_id, first, failed, first])
        self.assertEqual(items[1], items[3])
        self.assertEqual(len(self.wire.calls[before:]), 2)
        self.assertEqual(items[0], {"itemId": fake_id, "status": "UNAVAILABLE", "code": "image_access_not_found"})
        self.assertEqual(items[2], {"itemId": failed, "status": "UNAVAILABLE", "code": "image_access_not_found"})
        self.assertEqual(items[1]["status"], "AVAILABLE")
        outsider = self.batch([first], OUTSIDER)
        self.assertEqual(outsider.status_code, 200, outsider.text)
        self.assertEqual(outsider.json()["items"], [{**items[0], "itemId": first}])

    def test_manifest_conflict_incompatible_mime_generation_replacement_and_missing_bytes(self):
        identity = self.bind()
        proof = self.position(identity)["publication"]
        path, item_id = proof["object_path"], proof["library_item_id"]
        record = self.fixture.manifest(identity)
        original = record.get().to_dict()
        record.update({"schema_version": 99})
        self.assert_error(self.request(item_id), 409, "image_access_inconsistent")
        record.set(original)
        positions = original["positions"]
        positions[0]["publication"]["sha256"] = "f" * 64
        record.update({"positions": positions})
        self.assert_error(self.request(item_id), 409, "image_access_inconsistent")
        positions[0]["publication"]["sha256"] = proof["sha256"]
        record.set(original)
        data, mime, metadata, generation = self.published.objects[path]
        for value in ((data, "text/html", metadata, generation),
                      (data, mime, metadata, generation + 1),
                      (data + b"x", mime, metadata, generation)):
            self.published.objects[path] = value
            self.assert_error(self.request(item_id), 409, "image_access_inconsistent")
        del self.published.objects[path]
        self.assert_error(self.request(item_id), 404, "image_access_not_found")

    def test_expiration_renewal_deletion_and_late_generation_cannot_restore_access(self):
        identity = self.bind()
        proof = self.position(identity)["publication"]
        path, item_id = proof["object_path"], proof["library_item_id"]
        now = datetime.now(UTC).replace(microsecond=0)

        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, timezone=None):
                return now if timezone is not None else now.replace(tzinfo=None)

        with patch.object(image_access, "datetime", FrozenDateTime), patch.object(_signing, "_NOW", lambda tz: now):
            first, expiry = self.assert_access(self.request(item_id), identity)
            self.assertEqual(expiry, now + timedelta(minutes=5))
            self.assertEqual(self.signed_bytes(first["url"], now), self.published.objects[path][0])
            original_object = self.published.objects[path]
            now = expiry + timedelta(seconds=1)
            with self.assertRaises(PermissionError):
                self.signed_bytes(first["url"], now)
            renewed, renewed_expiry = self.assert_access(self.request(item_id), identity)
            self.assertNotEqual(first["url"], renewed["url"])
            self.assertEqual(renewed_expiry, now + timedelta(minutes=5))

        alias_id = "xia-media-" + uuid4().hex * 2
        alias = self.media.library.document(alias_id)
        self.addCleanup(alias.delete)
        alias.set(self.media.library.document(item_id).get().to_dict())
        self.assert_error(self.request(alias_id), 409, "image_access_inconsistent")
        self.assertEqual(self.delete(item_id).status_code, 204)
        self.assertNotIn(path, self.published.objects)
        data, mime, metadata, generation = original_object
        self.published.objects[path] = (data, mime, metadata, generation + 1)
        self.assertFalse(self.media.library.document(item_id).get().exists)
        self.assertEqual(self.position(identity)["state"], "REMOVED")
        latest = self.fixture.get(identity.task_id).json()["transfer"]["items"]
        self.assertEqual(latest, [{"position": 0, "role": "result", "status": "REMOVED"}])
        before = len(self.wire.calls)
        self.assert_error(self.request(item_id), 404, "image_access_not_found")
        self.assert_error(self.request(alias_id), 409, "image_access_inconsistent")
        legacy = self.client.get(f"/download/{self.uid}/{alias_id}", headers=OWNER)
        self.assertEqual(legacy.status_code, 403)
        self.assertEqual(len(self.wire.calls), before)
        # The original generation-bound signature still verifies; the object was removed.
        with self.assertRaises(FileNotFoundError):
            self.signed_bytes(renewed["url"], now)
        self.media.finance.balances(4.5, 0)

    def signed_bytes(self, url, at):
        """Model direct signed-URL retrieval without sending a network request."""
        verify_signature(url, self.key.public_key())
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        issued = datetime.strptime(query["X-Goog-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        if at >= issued + timedelta(seconds=int(query["X-Goog-Expires"])):
            raise PermissionError("signed fixture expired")
        name = unquote(parts.path).split("/", 2)[2]
        data, _, _, generation = self.published.objects[name]
        if query["generation"] != str(generation):
            raise FileNotFoundError("signed fixture generation absent")
        return data

    def test_deletion_during_metadata_or_signature_and_object_removal(self):
        from app.services.media_deletion import ManagedMediaDeletion

        for timing in ("metadata", "signing", "tombstone", "physical"):
            with self.subTest(timing=timing):
                identity = self.bind()
                proof = self.position(identity)["publication"]
                item_id, path = proof["library_item_id"], proof["object_path"]
                deletion = ManagedMediaDeletion(self.fixture.db, self.bucket)

                def remove_during_metadata():
                    self.wire.before_metadata = lambda: None
                    deletion.delete(self.uid, item_id)

                original = Blob.generate_signed_url

                def remove_during_signing(blob, *args, **kwargs):
                    url = original(blob, *args, **kwargs)
                    if timing == "physical":
                        del self.published.objects[path]
                    elif timing == "tombstone":
                        deletion._start(self.uid, item_id, allow_new=True)
                    else:
                        deletion.delete(self.uid, item_id)
                    return url

                if timing == "metadata":
                    self.wire.before_metadata = remove_during_metadata
                    response = self.request(item_id)
                else:
                    with patch.object(Blob, "generate_signed_url", remove_during_signing):
                        response = self.request(item_id)
                self.assert_error(response, 404, "image_access_not_found")
                state = "READY" if timing == "physical" else "REMOVED"
                self.assertEqual(self.position(identity)["state"], state)
                if timing == "tombstone":
                    self.assertIn(path, self.published.objects)
        self.media.finance.balances(3, 0)

    def test_batch_revalidates_a_generation_replaced_while_signing_the_next_item(self):
        identity = self.bind(4, ("red", "blue"))
        first, second = (self.position(identity, idx)["publication"] for idx in (0, 1))
        original = Blob.generate_signed_url

        def change_previous(blob, *args, **kwargs):
            url = original(blob, *args, **kwargs)
            if blob.name == second["object_path"]:
                data, mime, metadata, generation = self.published.objects[first["object_path"]]
                self.published.objects[first["object_path"]] = (data, mime, metadata, generation + 1)
            return url

        with patch.object(Blob, "generate_signed_url", change_previous):
            response = self.batch([first["library_item_id"], second["library_item_id"]])
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["items"]
        self.assertEqual(items[0], {"itemId": first["library_item_id"], "status": "UNAVAILABLE",
                                    "code": "image_access_inconsistent"})
        self.assertEqual((items[1]["itemId"], items[1]["status"]), (second["library_item_id"], "AVAILABLE"))
        verify_signature(items[1]["url"], self.key.public_key())
        self.assertEqual(self.position(identity)["state"], "READY")

    def test_invalid_cache_and_permanent_token_cannot_authorize(self):
        identity = self.bind()
        proof = self.position(identity)["publication"]
        path, item_id = proof["object_path"], proof["library_item_id"]
        self.assertEqual(self.published.cache_control[path], "private, no-store, no-transform")
        self.published.cache_control[path] = "public, max-age=3600"
        self.assert_error(self.request(item_id), 409, "image_access_inconsistent")
        self.published.cache_control[path] = "private, no-store"
        data, mime, metadata, generation = self.published.objects[path]
        self.published.objects[path] = (data, mime, {**metadata, "firebaseStorageDownloadTokens": "fixture-token"},
                                        generation)
        response = self.request(item_id)
        self.assert_error(response, 409, "image_access_inconsistent")
        self.assertNotIn("fixture-token", response.text)

    def test_signing_failure_is_controlled_and_logs_no_signed_url_or_secret(self):
        identity = self.bind()
        item_id = managed_item_id(identity.key, 0)
        marker = "https://private.invalid/o?X-Goog-Signature=fixture-secret"
        with self.assertLogs(image_access.__name__, level="WARNING") as captured, patch.object(
            Blob, "generate_signed_url", side_effect=RuntimeError(marker),
        ):
            response = self.request(item_id)
        self.assert_error(response, 503, "image_access_unavailable")
        self.assertNotIn("fixture-secret", response.text)
        self.assertNotIn("fixture-secret", "\n".join(captured.output))
        self.assertNotIn("https://private.invalid", "\n".join(captured.output))
        self.assertEqual(self.position(identity)["state"], "READY")

    def test_managed_and_legacy_downloads_and_private_video_remain_available(self):
        identity = self.bind()
        proof = self.position(identity)["publication"]
        path, item_id = proof["object_path"], proof["library_item_id"]
        raw = self.published.objects[path][0]
        for legacy_id, legacy_path, kind, field, mime, content in (
            ("old-image", f"users/{self.uid}/images/legacy.png", "image-generation", "imageUrl", "image/png", raw),
            ("old-video", f"users/{self.uid}/videos/legacy.mp4", "video-generation", "videoUrl", "video/mp4", b"video"),
        ):
            self.published.objects[legacy_path] = (content, mime, {}, 7)
            ref = self.media.library.document(legacy_id)
            self.addCleanup(ref.delete)
            ref.set({
                "type": kind,
                field: f"https://firebasestorage.googleapis.com/v0/b/{self.bucket.name}/o/{quote(legacy_path,safe='')}"
                       "?alt=media&token=fixture-test",
            })

        for image in (item_id, "old-image"):
            response = self.client.get(f"/download/{self.uid}/{image}", headers=OWNER)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.content, raw)
            self.assertEqual(response.headers["content-type"], "image/png")
            self.assertRegex(response.headers["content-disposition"], r'^attachment; filename="xia-image-generation-.*\.png"$')

        video = self.client.post("/media/old-video/video-access", headers=OWNER)
        self.assertEqual(video.status_code, 200, video.text)
        self.assertEqual(video.json()["expiresInSeconds"], 1800)
        self.assertEqual(video.json()["contentType"], "video/mp4")
        query = dict(parse_qsl(urlsplit(video.json()["url"]).query))
        self.assertEqual(query["generation"], "7")
        self.assertEqual(query["response-content-disposition"], "inline")
        self.assertEqual(query["X-Goog-SignedHeaders"], "host")
        verify_signature(video.json()["url"], self.key.public_key())
        self.media.finance.balances(4.5, 0)
