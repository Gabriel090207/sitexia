"""Exercise the installed GCS SDK's wire protocol without any network access."""
import base64
import io
import json
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import google_crc32c
import requests
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage

from app.services.media_publication import PrivateMediaPublisher, PublicationError, prepare_image
from app.services.media_transfers import Lease
from test_media_publication import IDENTITY, SOURCE, downloaded, valid


class StorageWire(requests.adapters.BaseAdapter):
    def __init__(self, testcase):
        self.testcase = testcase
        self.data = bytearray()
        self.metadata = None
        self.calls = []
        self.reject_range = None

    def close(self):
        pass

    def send(self, request, **options):
        url = urlsplit(request.url)
        query = parse_qs(url.query)
        self.testcase.assertEqual(url.netloc, "storage.googleapis.com")
        self.testcase.assertEqual(options["timeout"], 30)
        self.calls.append(request.method)
        status, headers, body = 200, {}, b""
        if request.method == "POST":
            self.testcase.assertEqual(query["uploadType"], ["resumable"])
            self.testcase.assertEqual(query["ifGenerationMatch"], ["0"])
            self.testcase.assertNotIn("predefinedAcl", query)
            self.metadata = json.loads(request.body)
            self.testcase.assertNotIn("firebaseStorageDownloadTokens", self.metadata["metadata"])
            self.testcase.assertEqual(self.metadata["cacheControl"], "private, no-store, no-transform")
            headers["Location"] = "https://storage.googleapis.com/upload-fixture"
        elif request.method == "PUT":
            self.testcase.assertEqual(url.path, "/upload-fixture")
            self.testcase.assertLessEqual(len(request.body), 1024 * 1024)
            self.data.extend(request.body)
            self.metadata["contentType"] = request.headers["Content-Type"]
            if request.headers["Content-Range"].endswith("/*"):
                status = 308
                headers["Range"] = f"bytes=0-{len(self.data)-1}"
            else:
                body = self.details()
        elif request.method == "GET" and query.get("alt") == ["media"]:
            self.testcase.assertEqual(query["generation"], ["7"])
            self.testcase.assertEqual(query["ifGenerationMatch"], ["7"])
            self.testcase.assertEqual(query["ifMetagenerationMatch"], ["2"])
            start, end = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
            end = min(end, len(self.data) - 1)
            if self.reject_range:
                status = self.reject_range
            elif start > end:
                status = 416
            else:
                status = 206
                body = self.data[start:end+1]
                headers["Content-Range"] = f"bytes {start}-{end}/{len(self.data)}"
        elif request.method == "GET":
            if self.metadata is None:
                status, body = 404, b'{"error":{"message":"not found"}}'
            else:
                body = self.details()
        else:
            self.testcase.fail(f"Unexpected HTTP method {request.method}")
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response.headers["Content-Length"] = str(len(body))
        response.raw = io.BytesIO(body)
        response._content = bytes(body)
        response.request, response.url = request, request.url
        return response

    def details(self):
        return json.dumps({
            **self.metadata, "bucket": "fixture", "size": str(len(self.data)),
            "generation": "7", "metageneration": "2",
            "crc32c": base64.b64encode(google_crc32c.value(bytes(self.data)).to_bytes(4, "big")).decode(),
        }).encode()


class PublicationSDKTests(unittest.IsolatedAsyncioTestCase):
    async def test_resumable_create_and_pinned_range_reads_through_sdk(self):
        session = AuthorizedSession(AnonymousCredentials())
        self.addCleanup(session.close)
        wire = StorageWire(self)
        session.mount("https://", wire)
        session.mount("http://", wire)
        client = storage.Client(project="demo-xia", credentials=AnonymousCredentials(), _http=session)
        store = Mock()
        store.pin_publication.return_value = {"state": "PROCESSING"}
        publisher = PrivateMediaPublisher(client.bucket("fixture"), store)
        payload = b"x" * (1024 * 1024 + 19)
        with tempfile.TemporaryDirectory() as directory:
            async with prepare_image(downloaded(directory, payload), valid) as prepared:
                lease = Lease(IDENTITY.key, "worker", 1)
                proof = publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE)
                for status, code in ((412, "object_conflict"), (503, "infrastructure_unavailable")):
                    wire.reject_range = status
                    previous = len(wire.calls)
                    with self.assertRaisesRegex(PublicationError, f"^{code}$"):
                        publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE)
                    self.assertEqual(wire.calls[previous:], ["GET", "GET"])
        self.assertEqual(wire.data, payload)
        self.assertEqual(wire.calls.count("POST"), 1)
        self.assertEqual(wire.calls.count("PUT"), 2)
        self.assertEqual(proof.object_generation, "7")
        store.confirm_library_publication.assert_called_once()
