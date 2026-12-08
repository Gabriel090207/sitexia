"""Exercise exact-generation verification and deletion with the pinned SDK."""
import io
import json
from datetime import datetime, timedelta, timezone
import hashlib
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import requests
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage

from app.services.media_orphan_cleanup import ManagedMediaOrphanCleanup, OrphanState, _Check
from app.services.storage_results import ManagedLibraryObject
from test_media_publication_sdk import StorageWire

ITEM = "xia-media-" + "a" * 64
PATH = f"users/owner/images/managed/{ITEM}.png"
TOKEN = "b" * 32
REMOVED = datetime(2026, 1, 1, tzinfo=timezone.utc)
CREATED = REMOVED + timedelta(seconds=1)


class OrphanWire(StorageWire):
    def details(self):
        return json.dumps({
            **json.loads(super().details()), "timeCreated": CREATED.isoformat().replace("+00:00", "Z"),
        }).encode()

    def send(self, request, **options):
        if request.method == "DELETE":
            self.testcase.assertEqual(urlsplit(request.url).netloc, "storage.googleapis.com")
            query = parse_qs(urlsplit(request.url).query)
            self.testcase.assertEqual(query["generation"], ["7"])
            self.testcase.assertEqual(query["ifGenerationMatch"], ["7"])
            self.testcase.assertEqual(query["ifMetagenerationMatch"], ["2"])
            self.testcase.assertEqual(options["timeout"], 15)
            self.calls.append("DELETE")
            response = requests.Response()
            response.status_code = 204
            response.request, response.url = request, request.url
            response.raw = io.BytesIO()
            response._content = b""
            return response
        if request.method == "GET" and "alt" not in parse_qs(urlsplit(request.url).query):
            self.testcase.assertEqual(options["timeout"], 15)
            options["timeout"] = 30  # The inherited fixture expects the publisher's timeout.
        return super().send(request, **options)


class OrphanSDKTests(unittest.TestCase):
    def test_verifies_range_and_deletes_the_same_generation_and_metageneration(self):
        data = b"fixture bytes"
        wire = OrphanWire(self)
        wire.data = data
        wire.metadata = {"name": PATH, "contentType": "image/png", "metadata": {
            "xia-publication": ITEM, "xia-position": "0", "xia-upload-attempt": TOKEN,
        }}
        proof = ManagedLibraryObject("owner", "c" * 64, 0, PATH, "6", hashlib.sha256(data).hexdigest(),
                                     "image/png", len(data), ITEM)
        check = _Check(proof, {
            TOKEN: {"version": 1, "bucket": "fixture", "acquisition": 2,
                    "started_at": REMOVED, "state": "UNCONFIRMED"},
        }, 1, None, REMOVED)
        with AuthorizedSession(AnonymousCredentials()) as session:
            session.mount("https://", wire)
            session.mount("http://", wire)
            client = storage.Client(project="demo-xia", credentials=AnonymousCredentials(), _http=session)
            cleanup = ManagedMediaOrphanCleanup(None, client.bucket("fixture"))
            def record(check, state, **kwargs):
                if state is OrphanState.DELETE_PENDING:
                    self.assertNotIn("DELETE", wire.calls)
                return state
            with patch.object(cleanup, "_begin", return_value=check), patch.object(cleanup, "_record", side_effect=record):
                result = cleanup.recover("owner", ITEM)
        self.assertEqual(result, OrphanState.CLEANED)
        self.assertEqual(wire.calls, ["GET", "GET", "GET", "DELETE"])
