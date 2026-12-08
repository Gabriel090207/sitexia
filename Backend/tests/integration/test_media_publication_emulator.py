"""Firestore transaction and fencing tests with exclusively simulated Storage."""
import asyncio
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from app.services.media_publication import PrivateMediaPublisher, PublicationError, _destination, prepare_image
from app.services.media_transfers import COLLECTION, MANAGED_INDEX, MediaTransferStore, PositionSpec, TransferIdentity
from app.services.storage_results import authorize_result_path
from test_media_publication import DATA, SOURCE, SimulatedBucket, downloaded, valid


class PublicationEmulatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
            self.skipTest("requires dedicated loopback Firestore Emulator")
        self.db = firestore.Client(project="demo-xiaswap-finance-tests", credentials=AnonymousCredentials())
        self.addCleanup(self.db.close)
        self.identity = TransferIdentity(uuid4().hex, "image-generation", "binding", "task")
        self.user = self.db.collection("users").document(self.identity.uid)
        self.library = self.user.collection("swaps")
        self.path, self.item_id = _destination(self.identity, 0, "png")
        self.item = self.library.document(self.item_id)
        self.addCleanup(self.user.delete)
        self.addCleanup(self.library.document("legacy").delete)
        self.addCleanup(self.item.delete)
        self.index = self.db.collection(MANAGED_INDEX).document(self.item_id)
        self.addCleanup(self.index.delete)
        self.addCleanup(self.db.collection(COLLECTION).document(self.identity.key).delete)
        self.user.set({"credits": 5, "reservedCredits": 1})
        self.library.document("legacy").set({"imageUrl": "legacy"})
        self.bucket = SimulatedBucket()
        self.bucket.objects["legacy"] = (b"legacy", "image/png", {}, 33)
        self.store = MediaTransferStore(self.db)
        self.store.create_or_get(self.identity, [PositionSpec(SOURCE, "image")])
        self.publisher = PrivateMediaPublisher(self.bucket, self.store)
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.media = downloaded(self.directory)

    def claim(self, runner="runner", ttl=30):
        lease = self.store.acquire(self.identity, runner, timedelta(seconds=ttl))
        self.store.start_position(self.identity, lease, 0)
        return lease

    def publish(self, lease, prepared):
        return self.publisher.publish(self.identity, lease, 0, prepared, source_digest=SOURCE)

    def state(self):
        return self.store.get(self.identity)["positions"][0]["state"]

    async def test_client_sdk_alias_cannot_authorize_managed_image_download(self):
        from test_download_authorization import routes

        lease = self.claim()
        async with prepare_image(self.media, valid) as prepared:
            proof = self.publish(lease, prepared)
        self.assertEqual(self.index.get().to_dict(), {
            "uid": self.identity.uid, "manifest_key": self.identity.key, "position": 0,
        })
        uid = self.identity.uid
        canonical = self.item.get().to_dict()["imageUrl"]
        alternative = canonical.replace("%2Fmanaged%2F", "%2f%6danaged%2f") + "?alt=media&token=fixture"
        repo = Path(__file__).resolve().parents[3]
        node_modules = repo / "Frontend/node_modules"
        alias_ids = ["client-alias", "encoded-alias"]
        for alias in alias_ids:
            self.addCleanup(self.library.document(alias).delete)
        subprocess.run(["node", "-e", """
            const { initializeApp, deleteApp } = require('firebase/app');
            const { connectFirestoreEmulator, doc, getDoc, getFirestore, setDoc, Timestamp } = require('firebase/firestore');
            const [uid, itemId, canonical, alternative] = process.argv.slice(1);
            const app = initializeApp({projectId: 'demo-xiaswap-finance-tests'});
            const db = getFirestore(app);
            connectFirestoreEmulator(db, '127.0.0.1', 8787, {mockUserToken: {sub: uid, user_id: uid}});
            Promise.all([canonical, alternative].map((imageUrl, index) => setDoc(
                doc(db, 'users', uid, 'swaps', ['client-alias', 'encoded-alias'][index]),
                {imageUrl, type: 'image-generation', createdAt: Timestamp.now()},
            ))).then(async () => {
                try {
                    await getDoc(doc(db, 'managed_media_items', itemId));
                    throw new Error('Private index readable');
                } catch (error) {
                    if (error.code !== 'permission-denied') throw error;
                }
            }).then(() => deleteApp(app)).catch(() => {process.exitCode = 1; return deleteApp(app);});
        """, uid, self.item_id, canonical, alternative], env={**os.environ, "NODE_PATH": str(node_modules)}, check=True, timeout=15)

        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser(uid, {})
        bucket = Mock(name="read_bucket")
        bucket.name = self.bucket.name
        blob = bucket.blob.return_value
        blob.generation, blob.size, blob.content_type = int(proof.object_generation), len(DATA), "image/png"
        blob.content_encoding = None
        blob.download_as_bytes.return_value = DATA

        with patch.object(routes, "db", self.db), patch.object(routes, "bucket", bucket), TestClient(app) as client:
            for alias in alias_ids:
                self.assertEqual(client.get(f"/download/{uid}/{alias}").status_code, 403)
            bucket.blob.assert_not_called()
            endpoint = f"/download/{uid}/{self.item_id}"
            self.assertEqual(client.get(endpoint).content, DATA)
            blob.download_as_bytes.assert_called_once_with(
                if_generation_match=int(proof.object_generation), raw_download=True,
            )
            blob.generation += 1
            self.assertEqual(client.get(endpoint).status_code, 409)
            self.store.record_removal(self.identity, 0, proof)
            self.assertEqual(client.get(endpoint).status_code, 404)
            self.assertEqual(client.get(f"/download/{uid}/{alias_ids[0]}").status_code, 403)
        self.assertEqual(self.user.get().to_dict(), {"credits": 5, "reservedCredits": 1})
        self.assertEqual(len(self.bucket.requests), 1)

    async def test_interruption_after_upload_and_after_commit(self):
        lease = self.claim()
        confirm = self.store.confirm_library_publication
        async with prepare_image(self.media, valid) as prepared:
            with patch.object(self.store, "confirm_library_publication", side_effect=RuntimeError("private")):
                with self.assertRaisesRegex(PublicationError, "^registration_failed$"):
                    self.publish(lease, prepared)
            self.assertIn(self.path, self.bucket.objects)
            self.assertFalse(self.item.get().exists)
            self.assertEqual(self.state(), "PROCESSING")

            def lost_response(*args):
                confirm(*args)
                raise RuntimeError("lost response")

            with patch.object(self.store, "confirm_library_publication", side_effect=lost_response):
                with self.assertRaisesRegex(PublicationError, "^registration_failed$"):
                    self.publisher.resume(self.identity, lease, 0, source_digest=SOURCE)
            self.assertEqual(self.state(), "READY")
            first = self.item.get().to_dict()
            proof = self.publisher.resume(self.identity, lease, 0, source_digest=SOURCE)
            self.assertEqual(first, self.item.get().to_dict())
            self.assertEqual(len(self.bucket.requests), 1)

            self.assertEqual(authorize_result_path(first["imageUrl"], self.identity.uid, self.bucket.name), self.path)
            self.assertEqual(len(list(self.library.stream())), 2)
            self.assertEqual(self.user.get().to_dict(), {"credits": 5, "reservedCredits": 1})
            self.assertEqual(self.library.document("legacy").get().to_dict(), {"imageUrl": "legacy"})
            self.assertEqual(self.bucket.objects["legacy"][0], b"legacy")

            original_blob = self.bucket.objects.pop(self.path)
            with self.assertRaisesRegex(PublicationError, "^object_conflict$"):
                self.publish(lease, prepared)
            self.assertEqual(self.item.get().to_dict(), first)
            self.bucket.objects[self.path] = original_blob
            self.item.delete()
            with self.assertRaisesRegex(PublicationError, "^library_conflict$"):
                self.publish(lease, prepared)
            self.assertFalse(self.item.get().exists)
            self.store.record_removal(self.identity, 0, proof)
            with self.assertRaisesRegex(PublicationError, "^removed$"):
                self.publish(lease, prepared)
            self.assertEqual(len(self.bucket.requests), 1)

    async def test_concurrent_registration_reuses_single_library_document(self):
        lease = self.claim()
        async with prepare_image(self.media, valid) as prepared:
            with patch.object(self.store, "confirm_library_publication", side_effect=RuntimeError("interrupt")):
                with self.assertRaisesRegex(PublicationError, "^registration_failed$"):
                    self.publish(lease, prepared)
        self.media.path.unlink()
        barrier = threading.Barrier(2)

        def resume():
            barrier.wait(timeout=10)
            return self.publisher.resume(self.identity, lease, 0, source_digest=SOURCE)

        proofs = await asyncio.gather(asyncio.to_thread(resume), asyncio.to_thread(resume))
        self.assertEqual(proofs[0], proofs[1])
        self.assertEqual(self.state(), "READY")
        self.assertEqual(len(list(self.library.stream())), 2)
        self.assertEqual(len(self.bucket.requests), 1)

    async def test_local_competing_confirmations_enter_transactions_in_sequence(self):
        lease = self.claim()
        async with prepare_image(self.media, valid) as prepared:
            with patch.object(self.store, "confirm_library_publication", side_effect=RuntimeError("interrupt")):
                with self.assertRaisesRegex(PublicationError, "^registration_failed$"):
                    self.publish(lease, prepared)

        first_in_transaction = threading.Event()
        second_in_transaction = threading.Event()
        release_first = threading.Event()
        both_confirming = threading.Barrier(2)
        transaction = self.store._transaction
        confirm = self.store.confirm_library_publication

        def pause_first(identity, operation):
            if operation.__name__ == "confirm":
                if first_in_transaction.is_set():
                    second_in_transaction.set()
                else:
                    first_in_transaction.set()
                    if not release_first.wait(timeout=10):
                        raise AssertionError("fixture timed out")
            return transaction(identity, operation)

        def concurrent(*args):
            both_confirming.wait(timeout=10)
            return confirm(*args)

        def resume():
            return self.publisher.resume(self.identity, lease, 0, source_digest=SOURCE)

        with patch.object(self.store, "_transaction", side_effect=pause_first), \
             patch.object(self.store, "confirm_library_publication", side_effect=concurrent):
            jobs = asyncio.gather(asyncio.to_thread(resume), asyncio.to_thread(resume))
            try:
                self.assertTrue(await asyncio.to_thread(first_in_transaction.wait, 10))
                self.assertFalse(await asyncio.to_thread(second_in_transaction.wait, 0.2))
            finally:
                release_first.set()
                proofs = await jobs
        self.assertTrue(second_in_transaction.is_set())
        self.assertEqual(proofs[0], proofs[1])
        self.assertEqual(self.state(), "READY")
        self.assertEqual(len(list(self.library.stream())), 2)
        self.assertEqual(len(self.bucket.requests), 1)

    async def test_existing_compatible_item_and_rejected_conflict(self):
        lease = self.claim()
        self.item.set({"imageUrl": "conflicting"})
        async with prepare_image(self.media, valid) as prepared:
            with self.assertRaisesRegex(PublicationError, "^library_conflict$"):
                self.publish(lease, prepared)
            self.assertFalse(self.bucket.requests)
            self.item.delete()
            with patch.object(self.store, "confirm_library_publication", side_effect=RuntimeError("interrupt")):
                with self.assertRaisesRegex(PublicationError, "^registration_failed$"):
                    self.publish(lease, prepared)
            self.item.set({"imageUrl": "conflicting"})
            with self.assertRaisesRegex(PublicationError, "^library_conflict$"):
                self.publish(lease, prepared)
            self.assertEqual(self.state(), "PROCESSING")
            self.assertEqual(self.item.get().to_dict(), {"imageUrl": "conflicting"})
            candidate = self.store.get(self.identity)["positions"][0]["publication_candidate"]
            self.assertEqual(candidate["sha256"], self.media.sha256)
            async def another_canonical_type(media):
                return replace(await valid(media), format="JPEG", mime="image/jpeg", extension="jpg")
            async with prepare_image(self.media, another_canonical_type) as different:
                with self.assertRaisesRegex(PublicationError, "^object_conflict$"):
                    self.publish(lease, different)

            from urllib.parse import quote
            fields = {
                "imageUrl": f"https://firebasestorage.googleapis.com/v0/b/{self.bucket.name}/o/{quote(self.path, safe='')}",
                "type": self.identity.kind, "createdAt": self.item.get().read_time,
            }
            self.item.set(fields)
            self.publish(lease, prepared)
            self.assertEqual(self.item.get().to_dict(), fields)
            self.assertEqual(self.state(), "READY")
            self.assertEqual(len(self.bucket.requests), 1)

    async def test_old_worker_creates_object_but_new_worker_commits_once(self):
        old = self.claim("old", ttl=2)
        uploaded, resume = threading.Event(), threading.Event()
        def pause():
            uploaded.set()
            if not resume.wait(10):
                raise RuntimeError("test timed out")

        self.bucket.after_upload = pause
        async with prepare_image(self.media, valid) as first, prepare_image(self.media, valid) as second:
            old_job = asyncio.create_task(asyncio.to_thread(self.publish, old, first))
            try:
                self.assertTrue(await asyncio.to_thread(uploaded.wait, 5))
                await asyncio.sleep(2.1)
                current = self.claim("current")
                self.assertFalse(self.item.get().exists)
                result = self.publish(current, second)
                self.assertEqual(self.bucket.objects[result.object_path][0], DATA)
            finally:
                resume.set()
                with self.assertRaisesRegex(PublicationError, "^lease_invalid$"):
                    await old_job
            self.assertEqual(self.state(), "READY")
            self.assertEqual(len(self.bucket.requests), 1)
