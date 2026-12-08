"""Generation-conditioned deletion with the installed GCS SDK and no network."""
import json
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from fastapi import HTTPException
import requests
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage

from app.services.media_deletion import DeletionFailure, DeletionState, ManagedMediaDeletion
from app.services.storage_results import ManagedLibraryObject

PROOF = ManagedLibraryObject("owner", "a" * 64, 0, "users/owner/images/managed/item.png",
                             "7", "b" * 64, "image/png", 16, "fixture")


class DeletionWire(requests.adapters.BaseAdapter):
    def __init__(self, testcase, *, live_generation=7, archived=False, delete_status=204):
        self.testcase = testcase
        self.live_generation = live_generation
        self.archived = archived
        self.delete_status = delete_status
        self.calls = []

    def close(self):
        pass

    def send(self, request, **options):
        url = urlsplit(request.url)
        query = parse_qs(url.query)
        self.testcase.assertEqual(url.netloc, "storage.googleapis.com")
        self.testcase.assertEqual(options["timeout"], 15)
        self.calls.append((request.method, query))
        body = b""
        if request.method == "GET":
            gen = self.live_generation if "generation" not in query else 7 if self.archived else None
            if gen is None:
                status = 404
                body = b'{"error":{"message":"not found"}}'
            else:
                status = 200
                body = json.dumps({"generation": str(gen), "metageneration": "3", "size": "16", "contentType": "image/png"}).encode()
        elif request.method == "DELETE":
            self.testcase.assertEqual(query["generation"], ["7"])
            self.testcase.assertEqual(query["ifGenerationMatch"], ["7"])
            self.testcase.assertEqual(query["ifMetagenerationMatch"], ["3"])
            status = self.delete_status
            if status != 204:
                body = b'{"error":{"message":"private fixture"}}'
        else:
            self.testcase.fail("unexpected wire operation")
        response = requests.Response()
        response.status_code = status
        response.request, response.url = request, request.url
        response._content = body
        return response


class DeletionSDKTests(unittest.TestCase):
    def remove(self, wire):
        with AuthorizedSession(AnonymousCredentials()) as session:
            session.mount("https://", wire)
            session.mount("http://", wire)
            client = storage.Client(project="demo-xia", credentials=AnonymousCredentials(), _http=session)
            return ManagedMediaDeletion(None, client.bucket("fixture"))._remove_object(PROOF)

    def test_delete_is_pinned_and_has_no_retry_on_inconclusive_response(self):
        for status, expected in (
            (204, (DeletionState.COMPLETED, None)),
            (412, (DeletionState.CONFLICT, DeletionFailure.GENERATION_CONFLICT)),
            (503, (DeletionState.RETRYABLE, DeletionFailure.DELETE_UNCONFIRMED)),
            (404, (DeletionState.COMPLETED, None)),
        ):
            with self.subTest(status=status):
                wire = DeletionWire(self, delete_status=status)
                self.assertEqual(self.remove(wire), expected)
                self.assertEqual([method for method, _ in wire.calls], ["GET", "DELETE"])

    def test_absence_checks_archived_generation_and_never_touches_replacement(self):
        for archived in (False, True):
            wire = DeletionWire(self, live_generation=None, archived=archived)
            self.assertEqual(self.remove(wire), (DeletionState.COMPLETED, None))
            self.assertEqual(wire.calls[1][1]["generation"], ["7"])
            self.assertEqual(wire.calls[1][1]["ifGenerationMatch"], ["7"])
            self.assertEqual(len(wire.calls), 3 if archived else 2)
        wire = DeletionWire(self, live_generation=8)
        self.assertEqual(self.remove(wire), (DeletionState.CONFLICT, DeletionFailure.GENERATION_CONFLICT))
        self.assertEqual([method for method, _ in wire.calls], ["GET"])

    def test_local_contention_wait_has_a_limit(self):
        lock = Mock()
        lock.acquire.return_value = False
        db = Mock()
        with patch("app.services.media_deletion._ITEM_LOCKS", {"item": lock}):
            with self.assertRaises(HTTPException) as error:
                ManagedMediaDeletion(db, None)._transaction("item", Mock())
        self.assertEqual(error.exception.status_code, 503)
        lock.acquire.assert_called_once_with(timeout=10)
        db.transaction.assert_not_called()
