"""Owner-scoped managed identity checks using synthetic documents."""
import unittest
from urllib.parse import quote
from unittest.mock import Mock

from fastapi import HTTPException

from app.services.media_transfer_paths import COLLECTION, MANAGED_INDEX, managed_item_id
from app.services.storage_results import authorize_result_path, resolve_managed_library_object


class ManagedStorageResultTests(unittest.TestCase):
    uid = "alice"
    key = "a" * 64
    bucket = "fixture-bucket"
    item_id = managed_item_id(key, 0)
    path = f"users/alice/videos/managed/{item_id}.mp4"

    def setUp(self):
        self.db = Mock()
        self.proof = {
            "object_path": self.path, "object_generation": "7", "sha256": "b" * 64,
            "mime": "video/mp4", "size_bytes": 16, "library_item_id": self.item_id,
        }
        self.position = {
            "position": 0, "state": "READY", "publication": self.proof,
            "publication_candidate": {k: v for k, v in self.proof.items() if k != "object_generation"},
            "content_evidence": {"algorithm": "sha256", "sha256": "b" * 64, "size_bytes": 16},
        }
        self.data = {
            MANAGED_INDEX: {"uid": self.uid, "manifest_key": self.key, "position": 0},
            COLLECTION: {"uid": self.uid, "key": self.key, "kind": "video-generation", "total": 1,
                         "schema_version": 2, "positions": [self.position]},
        }

        def collection(name):
            ref = Mock()
            ref.document.return_value.get.return_value.to_dict.return_value = self.data[name]
            return ref

        self.db.collection.side_effect = collection
        self.item = {"type": "video-generation", "videoUrl": self.url(self.path)}

    def url(self, path):
        return f"https://firebasestorage.googleapis.com/v0/b/{self.bucket}/o/{quote(path, safe='')}"

    def resolve(self, item_id=None, path=None):
        return resolve_managed_library_object(
            self.db, self.uid, item_id or self.item_id, self.item, path or self.path, self.bucket,
        )

    def assert_status(self, status, item_id=None, path=None):
        with self.assertRaises(HTTPException) as error:
            self.resolve(item_id, path)
        self.assertEqual(error.exception.status_code, status)

    def test_legacy_lookalikes_and_no_additional_reads(self):
        for suffix in ("managed.png", "managed-old/file.png", "batch/managed/output.png"):
            path = f"users/alice/images/{suffix}"
            self.assertIsNone(self.resolve("legacy", path))
        self.assert_status(409, path="users/alice/images/legacy.png")
        self.assert_status(403, path=self.path.replace("/alice/", "/bob/"))
        self.db.collection.assert_not_called()

    def test_equivalent_addresses_have_same_managed_identity_and_alias_is_rejected(self):
        alternate = self.url(self.path).replace("%2Fmanaged%2F", "%2f%6danaged%2f") + "?token=fixture"
        self.assertEqual(authorize_result_path(alternate, self.uid, self.bucket), self.path)
        self.item["imageUrl"] = alternate
        record = self.resolve()
        self.assertEqual((record.uid, record.manifest_key, record.position), (self.uid, self.key, 0))
        self.assertEqual(record.object_generation, "7")
        self.db.reset_mock()
        self.assert_status(403, item_id="alias")
        self.assert_status(403, path=f"users/alice/videos/managed/nested/{self.item_id}.mp4")
        self.db.collection.assert_not_called()
        self.item["imageUrl"] = self.url("users/alice/videos/other.mp4")
        self.assert_status(409)

    def test_invalid_address_conventions(self):
        for value in (
            self.url(self.path).replace("%2Fmanaged", "%252Fmanaged"),
            self.url(self.path).replace("%2Fmanaged", "%2F..%2Fmanaged"),
            self.url(self.path).replace("fixture-bucket", "another-bucket"),
            self.url(self.path) + "#",
            self.url(self.path).replace("%2Fmanaged", "%2F%FF"),
        ):
            with self.assertRaises(HTTPException) as error:
                authorize_result_path(value, self.uid, self.bucket)
            self.assertEqual(error.exception.status_code, 403)

    def test_wrong_owner_absent_proof_and_inconsistent_state(self):
        for state, status in (("REMOVED", 404), ("PROCESSING", 409), ("UNAVAILABLE", 409)):
            self.position["state"] = state
            self.assert_status(status)
        self.position["state"] = "READY"
        self.data[COLLECTION]["uid"] = "bob"
        self.assert_status(409)
        self.data[COLLECTION]["uid"] = self.uid
        self.position["content_evidence"]["sha256"] = "c" * 64
        self.assert_status(409)
        self.data[MANAGED_INDEX] = None
        self.assert_status(409)

    def test_exact_object_generation_and_metadata(self):
        record = self.resolve()
        record.verify_blob(Mock(generation=7, size=16, content_type="video/mp4", content_encoding=None))
        for blob in (
            Mock(generation=8, size=16, content_type="video/mp4", content_encoding=None),
            Mock(generation=7, size=17, content_type="video/mp4", content_encoding=None),
            Mock(generation=7, size=16, content_type="video/webm", content_encoding=None),
            Mock(generation=7, size=16, content_type="video/mp4", content_encoding="gzip"),
        ):
            with self.assertRaises(HTTPException) as error:
                record.verify_blob(blob)
            self.assertEqual(error.exception.status_code, 409)
