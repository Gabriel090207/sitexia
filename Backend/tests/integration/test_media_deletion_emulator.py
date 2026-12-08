"""Real Firestore transactions, authenticated route and a generation-aware fake bucket."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
import base64
import hashlib
from io import BytesIO
from threading import Barrier, Event, Lock
import unittest
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from google.api_core.exceptions import NotFound, PreconditionFailed, ServiceUnavailable
import google_crc32c
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from app.services.media_orphan_cleanup import ManagedMediaOrphanCleanup, OrphanState
from app.services.media_deletion import DeletionState, ManagedMediaDeletion
from app.services.media_transfer_paths import COLLECTION, MANAGED_INDEX, managed_item_id, managed_object_path
from app.services.media_transfers import (
    MediaTransferStore, PositionRemoved, PositionSpec, Publication, TransferError, TransferIdentity,
)
from test_video_access import routes


class FakeBucket:
    name = "fixture-bucket"

    def __init__(self):
        self.objects = {}
        self.metadata = {}
        self.contents = {}
        self.created = {}
        self.before_verify = lambda: None
        self.lock = Lock()
        self.calls = []
        self.before_delete = lambda: None
        self.after_delete = lambda: None

    def blob(self, path, generation=None, chunk_size=None):
        return FakeBlob(self, path, generation)


class FakeBlob:
    content_encoding = None
    metageneration = 3

    def __init__(self, bucket, path, generation):
        self.bucket, self.path, self.generation = bucket, path, generation

    def reload(self, **kwargs):
        with self.bucket.lock:
            value = self.bucket.objects.get(self.path)
            if value is None or (self.generation is not None and self.generation != value[0]):
                raise NotFound("fixture missing")
            self.generation, self.size, self.content_type = value
            self.metadata = self.bucket.metadata.get(self.path, {})
            self.time_created = self.bucket.created.get(self.path)
            self.data = self.bucket.contents.get(self.path, b"")
            self.crc32c = base64.b64encode(google_crc32c.value(self.data).to_bytes(4, "big")).decode()

    def open(self, mode, *, if_generation_match, if_metageneration_match, **kwargs):
        self.bucket.before_verify()
        with self.bucket.lock:
            current = self.bucket.objects.get(self.path)
            if (current is None or current[0] != if_generation_match
                    or if_metageneration_match != self.metageneration):
                raise PreconditionFailed("changed fixture")
        return BytesIO(self.data)

    def delete(self, *, if_generation_match, if_metageneration_match, timeout, retry):
        self.bucket.calls.append((self.generation, if_generation_match, if_metageneration_match, timeout, retry))
        self.bucket.before_delete()
        with self.bucket.lock:
            value = self.bucket.objects.get(self.path)
            if value is None or self.generation != value[0]:
                raise NotFound("fixture generation missing")
            if if_generation_match != value[0] or if_metageneration_match != self.metageneration:
                raise PreconditionFailed("fixture")
            del self.bucket.objects[self.path]
        self.bucket.after_delete()


class DeletionEmulatorTests(unittest.TestCase):
    def setUp(self):
        if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
            self.skipTest("dedicated loopback emulator required")
        self.db = firestore.Client(project="demo-xiaswap-finance-tests", credentials=AnonymousCredentials())
        self.addCleanup(self.db.close)
        self.uid = uuid4().hex
        self.identity = TransferIdentity(self.uid, "image-generation", "binding", "fixture-task")
        self.item_id = managed_item_id(self.identity.key, 0)
        self.path = managed_object_path(self.uid, self.identity.kind, self.item_id, "png")
        self.proof = Publication(self.path, "7", hashlib.sha256(b"x" * 16).hexdigest(), "image/png", 16, self.item_id)
        self.user = self.db.collection("users").document(self.uid)
        self.library = self.user.collection("swaps")
        self.item = self.library.document(self.item_id)
        self.link = self.db.collection(MANAGED_INDEX).document(self.item_id)
        self.manifest = self.db.collection(COLLECTION).document(self.identity.key)
        self.generation = self.db.collection("generations").document(self.identity.key)
        for ref in (self.user, self.item, self.link, self.manifest, self.generation):
            self.addCleanup(ref.delete)
        self.user.set({"credits": 5, "reservedCredits": 1})
        self.generation.set({"status": "SUCCEEDED", "creditStatus": "charged"})
        self.bucket = FakeBucket()
        self.bucket.objects[self.path] = (7, 16, "image/png")
        self.service = ManagedMediaDeletion(self.db, self.bucket)
        self.store = MediaTransferStore(self.db)
        self.store.create_or_get(self.identity, [PositionSpec("a" * 64, "image")])
        self.lease = self.store.acquire(self.identity, "publisher", timedelta(seconds=60))
        self.store.start_position(self.identity, self.lease, 0)
        self.candidate = {k: v for k, v in vars(self.proof).items() if k != "object_generation"}
        self.store.pin_publication(self.identity, self.lease, 0, "a" * 64, self.candidate)
        url = f"https://firebasestorage.googleapis.com/v0/b/{self.bucket.name}/o/{quote(self.path, safe='')}"
        self.fields = {"imageUrl": url, "type": self.identity.kind}
        self.token = "a" * 32
        self.store.check_upload_allowed(
            self.identity, self.lease, 0, self.candidate, upload_id=self.token, bucket=self.bucket.name,
        )
        self.store.confirm_library_publication(self.identity, self.lease, 0, self.proof, self.fields)
        self.cleanup = ManagedMediaOrphanCleanup(self.db, self.bucket)
        self.app = FastAPI()
        self.app.include_router(routes.router)
        self.app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser(self.uid, {})
        patcher = patch.object(routes.ManagedMediaDeletion, "from_runtime", return_value=self.service)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.enterContext(TestClient(self.app))

    def request(self, item_id=None):
        return self.client.delete(f"/media/{item_id or self.item_id}")

    def assert_removed(self):
        self.assertFalse(self.item.get().exists)
        data = self.manifest.get().to_dict()
        self.assertEqual(data["state"], "REMOVED")
        self.assertEqual(data["positions"][0]["publication"], vars(self.proof))
        self.assertIsNotNone(data["positions"][0]["removed_at"])
        self.assertEqual(self.link.get().to_dict()["manifest_key"], self.identity.key)
        self.assertEqual(self.user.get().to_dict(), {"credits": 5, "reservedCredits": 1})
        self.assertEqual(self.generation.get().to_dict(), {"status": "SUCCEEDED", "creditStatus": "charged"})

    def test_authorized_idempotent_and_late_upload_does_not_republish(self):
        self.assertEqual(self.request().status_code, 204)
        self.assert_removed()
        self.assertEqual(self.bucket.calls, [(7, 7, 3, 15, None)])
        # An already dispatched upload can create another physical generation.
        self.bucket.objects[self.path] = (8, 16, "image/png")
        with self.assertRaises(PositionRemoved):
            self.store.pin_publication(self.identity, self.lease, 0, "a" * 64, self.candidate)
        with self.assertRaises(PositionRemoved):
            self.store.check_upload_allowed(self.identity, self.lease, 0, self.candidate)
        with self.assertRaises(PositionRemoved):
            self.store.confirm_library_publication(self.identity, self.lease, 0, self.proof, self.fields)
        self.assertEqual(self.request().status_code, 204)
        self.assertEqual(self.bucket.objects[self.path][0], 8)
        self.assertEqual(len(self.bucket.calls), 1)
        self.assert_removed()

    def test_access_denials_alias_and_missing_record(self):
        self.app.dependency_overrides.clear()
        self.assertEqual(self.request().status_code, 401)
        self.app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser("other", {})
        self.assertEqual(self.request().status_code, 404)
        self.app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser(self.uid, {})
        alias = self.library.document("legacy-alias")
        self.addCleanup(alias.delete)
        alias.set(self.fields)
        self.assertEqual(self.request("legacy-alias").status_code, 400)
        self.assertEqual(self.request("xia-media-" + "d" * 64).status_code, 404)
        self.assertTrue(self.item.get().exists)
        self.item.delete()
        self.assertEqual(self.request().status_code, 404)
        self.assertEqual(self.bucket.calls, [])
        self.assertEqual(self.manifest.get().to_dict()["state"], "READY")

    def test_manifest_and_library_conflicts_do_not_mutate(self):
        self.item.update({"imageUrl": self.fields["imageUrl"].replace("managed", "legacy")})
        self.assertEqual(self.request().status_code, 409)
        self.item.update(self.fields)
        self.manifest.update({"uid": "other"})
        self.assertEqual(self.request().status_code, 409)
        data = self.manifest.get().to_dict()
        data["positions"][0]["publication"]["object_generation"] = "8"
        self.manifest.update({"uid": self.uid, "positions": data["positions"]})
        # A proof change synchronized across internal records is caught by GCS generation verification.
        data["positions"][0]["publication_candidate"]["sha256"] = "d" * 64
        self.manifest.update({"positions": data["positions"]})
        self.assertEqual(self.request().status_code, 409)
        self.assertTrue(self.item.get().exists)
        self.assertFalse(self.bucket.calls)

    def test_conflicting_generation_and_absent_object(self):
        self.bucket.objects[self.path] = (8, 16, "image/png")
        response = self.request()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"logicalDeletion": "completed", "physicalDeletion": "conflict"})
        self.assert_removed()
        self.assertEqual(self.service.recover(self.uid, self.item_id), DeletionState.CONFLICT)
        self.assertFalse(self.bucket.calls)
        self.assertEqual(self.bucket.objects[self.path][0], 8)

    def test_object_already_absent(self):
        self.bucket.objects.clear()
        self.assertEqual(self.request().status_code, 204)
        self.assert_removed()
        self.assertFalse(self.bucket.calls)

    def test_storage_failure_before_removal_is_recoverable(self):
        def unavailable():
            raise ServiceUnavailable("private fixture")
        self.bucket.before_delete = unavailable
        self.assertEqual(self.request().status_code, 202)
        self.assert_removed()
        self.assertEqual(self.bucket.objects[self.path][0], 7)
        self.bucket.before_delete = lambda: None
        self.assertEqual(self.service.recover(self.uid, self.item_id), DeletionState.COMPLETED)
        self.assertNotIn(self.path, self.bucket.objects)
        self.assertEqual(self.bucket.calls, [(7, 7, 3, 15, None)] * 2)

    def test_unconfirmed_delete_recovered_without_library_and_finish_failure(self):
        def ambiguous():
            raise ServiceUnavailable("private fixture")
        self.bucket.after_delete = ambiguous
        response = self.request()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"logicalDeletion": "completed", "physicalDeletion": "pending"})
        self.assertNotIn("private fixture", response.text)
        self.assertEqual(self.link.get().to_dict()["deletion"]["failure"], "delete_unconfirmed")
        self.assert_removed()
        with patch.object(self.service, "_finish", side_effect=HTTPException(503, "fixture")):
            self.assertEqual(self.request().status_code, 202)
        self.assertEqual(self.service.recover(self.uid, self.item_id), DeletionState.COMPLETED)
        self.assertEqual(len(self.bucket.calls), 1)

    def test_transaction_failure_and_ambiguous_commit(self):

        original = self.service._start
        error = HTTPException(503, "Não foi possível processar a remoção.")
        with patch.object(self.service, "_start", side_effect=error):
            self.assertEqual(self.request().status_code, 503)
        self.assertTrue(self.item.get().exists)
        self.assertFalse(self.bucket.calls)

        def ambiguous(*args):
            original(*args)
            raise error

        with patch.object(self.service, "_start", side_effect=ambiguous):
            self.assertEqual(self.request().status_code, 503)
        self.assert_removed()
        self.assertFalse(self.bucket.calls)
        self.assertEqual(self.service.recover(self.uid, self.item_id), DeletionState.COMPLETED)

    def test_concurrent_delete_after_tombstone(self):
        barrier = Barrier(2)
        self.bucket.before_delete = lambda: barrier.wait(timeout=10)
        entered = Event()
        hook = self.bucket.before_delete
        def wait():
            entered.set()
            hook()
        self.bucket.before_delete = wait
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.service.delete, self.uid, self.item_id)
            self.assertTrue(entered.wait(10))
            second = workers.submit(self.service.recover, self.uid, self.item_id)
            self.assertIn(first.result(timeout=15), {DeletionState.PENDING, DeletionState.COMPLETED})
            self.assertEqual(second.result(timeout=15), DeletionState.COMPLETED)
        self.assert_removed()
        self.assertEqual(self.link.get().to_dict()["deletion"]["attempts"], 2)
        self.assertEqual(set(self.bucket.calls), {(7, 7, 3, 15, None)})

    def late_object(self, *, generation=8, token=None, data=b"x" * 16):
        self.bucket.objects[self.path] = (generation, len(data), "image/png")
        self.bucket.contents[self.path] = data
        self.bucket.metadata[self.path] = {
            "xia-publication": self.item_id, "xia-position": "0", "xia-upload-attempt": token or self.token,
        }
        self.bucket.created[self.path] = self.manifest.get().to_dict()["positions"][0]["removed_at"] + timedelta(seconds=1)

    def test_absence_is_rechecked_and_a_late_authorized_upload_is_cleaned(self):
        self.assertEqual(self.request().status_code, 204)
        with self.assertRaises(TransferError):
            self.store.note_upload_response(self.identity, self.lease, 0, self.token, confirmed=True)
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.ABSENT)
        untouched = "users/fixture/images/legacy.png"
        self.bucket.objects[untouched] = (8, 16, "image/png")
        self.late_object()
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CLEANED)
        self.assertEqual(self.bucket.calls, [(7, 7, 3, 15, None), (8, 8, 3, 15, None)])
        self.assertEqual(self.link.get().to_dict()["orphan_cleanup"]["uploads_unconfirmed"], 1)
        self.assertIn(untouched, self.bucket.objects)
        self.assert_removed()
        self.assertEqual(self.request().status_code, 204)

    def test_unknown_attempt_wrong_bytes_and_metadata_are_preserved(self):
        self.assertEqual(self.request().status_code, 204)
        self.late_object(token="b" * 32)
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CONFLICT)
        self.late_object(data=b"y" * 16)
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CONFLICT)
        self.late_object()
        self.bucket.metadata[self.path]["xia-position"] = "1"
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CONFLICT)
        self.late_object()
        self.bucket.created[self.path] -= timedelta(seconds=3)
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CONFLICT)
        self.assertIn(self.path, self.bucket.objects)
        self.assertEqual(len(self.bucket.calls), 1)
        self.assert_removed()

    def test_recovery_after_inconclusive_delete_and_new_live_generation(self):
        self.assertEqual(self.request().status_code, 204)
        self.late_object()

        def ambiguous():
            raise ServiceUnavailable("private fixture")
        self.bucket.after_delete = ambiguous
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.DELETE_PENDING)
        self.assertNotIn(self.path, self.bucket.objects)
        self.late_object(generation=9, token="b" * 32)
        # Resolve the exact previously verified target, not the new live generation.
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CLEANED)
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CONFLICT)
        self.assertEqual(self.bucket.objects[self.path][0], 9)
        self.assertEqual(len(self.bucket.calls), 2)

    def test_replacement_during_verification_or_conditional_delete_is_preserved(self):
        self.assertEqual(self.request().status_code, 204)
        self.late_object()
        self.bucket.before_verify = lambda: self.late_object(generation=9, token="b" * 32)
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CONFLICT)
        self.assertEqual(self.bucket.objects[self.path][0], 9)
        self.assertEqual(len(self.bucket.calls), 1)
        self.bucket.before_verify = lambda: None
        self.late_object(generation=10)

        def replaced():
            self.late_object(generation=11, token="b" * 32)
            raise PreconditionFailed("private fixture")
        self.bucket.before_delete = replaced
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CONFLICT)
        self.assertEqual(self.bucket.objects[self.path][0], 11)
        self.assertEqual(self.bucket.calls[-1][:3], (10, 10, 3))

    def test_reset_after_firestore_completion_failure_and_concurrent_checks(self):
        self.assertEqual(self.request().status_code, 204)
        self.late_object()
        original = self.cleanup._record

        def fail_completion(check, state, **kwargs):
            if state is OrphanState.CLEANED:
                raise HTTPException(503, "fixture")
            return original(check, state, **kwargs)
        with patch.object(self.cleanup, "_record", side_effect=fail_completion):
            self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.RETRYABLE)
        self.assertEqual(self.link.get().to_dict()["orphan_cleanup"]["state"], "DELETE_PENDING")
        self.assertEqual(self.cleanup.recover(self.uid, self.item_id), OrphanState.CLEANED)

        self.late_object(generation=9)
        barrier = Barrier(2)
        self.bucket.before_verify = lambda: barrier.wait(timeout=10)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: self.cleanup.recover(self.uid, self.item_id), range(2)))
        self.assertCountEqual(results, [OrphanState.CLEANED, OrphanState.CHECK_PENDING])
        self.assertEqual([call[0] for call in self.bucket.calls], [7, 8, 9])
        self.assert_removed()

    def test_ready_cross_user_and_reappearing_official_reference_are_rejected(self):
        for uid, status in (("other", 404), (self.uid, 409)):
            with self.assertRaises(HTTPException) as error:
                self.cleanup.recover(uid, self.item_id)
            self.assertEqual(error.exception.status_code, status)
        self.assertEqual(self.manifest.get().to_dict()["state"], "READY")
        self.assertEqual(self.request().status_code, 204)
        self.late_object()
        self.item.set(self.fields)
        with self.assertRaises(HTTPException) as error:
            self.cleanup.recover(self.uid, self.item_id)
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn(self.path, self.bucket.objects)
        self.assertEqual(len(self.bucket.calls), 1)
