"""Private manifest operations against the dedicated local Firestore emulator."""
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from google.api_core.exceptions import Aborted, DeadlineExceeded
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
from google.cloud.firestore_v1.transaction import Transaction

from app.services.media_transfers import (
    COLLECTION, CaptureKind, CaptureProof, Failure, LeaseLost, ManifestIntentConflict,
    ManifestUnavailable, MediaTransferStore, ObservedPositionSpec, PositionSpec, Publication,
    TransferError, TransferIdentity,
)

TTL = timedelta(seconds=30)


def abort_manifest_commits():
    attempts = 0

    def abort(transaction):
        nonlocal attempts
        attempts += 1
        if attempts % 5:
            transaction._rollback()
        raise Aborted("fixture")

    return patch.object(Transaction, "_commit", autospec=True, side_effect=abort)


class MediaTransfersEmulatorTests(unittest.TestCase):
    def setUp(self):
        if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
            self.skipTest("requires dedicated loopback Firestore Emulator")
        self.db = firestore.Client(project="demo-xiaswap-finance-tests", credentials=AnonymousCredentials())
        self.addCleanup(self.db.close)
        self.store = MediaTransferStore(self.db)
        self.identity = self.identity_for("image-generation")
        self.positions = [PositionSpec("a" * 64, "image"), PositionSpec("b" * 64, "image")]
        self.proof = Publication(f"users/{self.identity.uid}/images/asset", "1", "c" * 64,
                                 "image/png", 512, "library-doc")

    def identity_for(self, kind, uid=None, binding="ownership/internal"):
        identity = TransferIdentity(uid or uuid4().hex, kind, binding, "external/task")
        self.addCleanup(self.db.collection(COLLECTION).document(identity.key).delete)
        return identity

    def test_concurrent_creation_and_acquisition(self):
        barrier = threading.Barrier(2)

        def claim(index):
            store = MediaTransferStore(self.db)
            barrier.wait(timeout=10)
            store.create_or_get(self.identity, self.positions)
            barrier.wait(timeout=20)
            return store.acquire(self.identity, f"worker-{index}", TTL)

        with ThreadPoolExecutor(max_workers=2) as pool:
            leases = list(pool.map(claim, range(2)))
        self.assertEqual(sum(lease is not None for lease in leases), 1)
        self.assertEqual(self.store.get(self.identity)["attempts"], 1)

    def test_concurrent_distinct_observations_preserve_the_winning_intent(self):
        barrier = threading.Barrier(2)
        observations = ("a" * 64, "b" * 64)

        def create(index):
            specs = [ObservedPositionSpec(observations[index], "image")] * (index + 1)
            barrier.wait(timeout=10)
            try:
                return self.store.create_or_get(self.identity, specs)
            except ManifestIntentConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(create, range(2)))
        winners = [outcome for outcome in outcomes if outcome is not None]
        self.assertEqual(len(winners), 1)
        winner = self.store.get(self.identity)
        self.assertEqual(winner, winners[0])
        for index, outcome in enumerate(outcomes):
            proof = CaptureProof(CaptureKind.ORIGINAL, observation_id=observations[index])
            self.assertEqual(self.store.capture_authorized(winner["positions"][0], proof), outcome is not None)
        self.assertEqual(winner["schema_version"], 2)

    def test_inconclusive_create_checks_for_a_committed_winner(self):
        ref = self.store._reference(self.identity)
        create = ref.create

        with patch.object(self.store, "_reference", return_value=ref):
            with patch.object(ref, "create", side_effect=DeadlineExceeded("fixture")):
                with self.assertRaises(DeadlineExceeded):
                    self.store.create_or_get(self.identity, self.positions)
                self.assertIsNone(self.store.get(self.identity))

            def commit_then_timeout(*args, **kwargs):
                create(*args, **kwargs)
                raise DeadlineExceeded("fixture")

            with patch.object(ref, "create", side_effect=commit_then_timeout):
                result = self.store.create_or_get(self.identity, self.positions)

        self.assertEqual(self.store.get(self.identity), result)
        self.assertEqual(self.store.create_or_get(self.identity, self.positions), result)

    def test_acquire_and_renew_report_exhausted_contention_without_mutating(self):
        self.store.create_or_get(self.identity, self.positions)
        before = self.store.get(self.identity)
        with abort_manifest_commits() as commit:
            with self.assertRaises(ManifestUnavailable):
                self.store.acquire(self.identity, "first", TTL)
            self.assertEqual(commit.call_count, 5)
        self.assertEqual(self.store.get(self.identity), before)

        lease = self.store.acquire(self.identity, "first", TTL)
        acquired = self.store.get(self.identity)
        with abort_manifest_commits() as commit:
            with self.assertRaises(ManifestUnavailable):
                self.store.renew(self.identity, lease, TTL * 2)
            self.assertEqual(commit.call_count, 5)
        self.assertEqual(self.store.get(self.identity), acquired)
        self.store.renew(self.identity, lease, TTL * 2)
        self.assertGreater(self.store.get(self.identity)["lease"]["expires_at"], acquired["lease"]["expires_at"])

    def test_renew_rechecks_fencing_after_local_wait(self):
        self.store.create_or_get(self.identity, self.positions)
        lease = self.store.acquire(self.identity, "first", timedelta(seconds=1))
        ref = self.store._reference(self.identity)
        expires_at = self.store.get(self.identity)["lease"]["expires_at"]
        entered, release, renewing = threading.Event(), threading.Event(), threading.Event()
        transaction = self.store._transaction

        def pause(identity, operation):
            if operation.__name__ == "read":
                entered.set()
                self.assertTrue(release.wait(5))
            else:
                renewing.set()
            return transaction(identity, operation)

        with patch.object(self.store, "_transaction", side_effect=pause), ThreadPoolExecutor(2) as pool:
            read = pool.submit(self.store.eligible_positions, self.identity, lease, 1)
            try:
                self.assertTrue(entered.wait(3))
                renew = pool.submit(self.store.renew, self.identity, lease, TTL)
                self.assertFalse(renewing.wait(0.1))
                deadline = time.monotonic() + 3
                while ref.get().read_time < expires_at:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
            finally:
                release.set()
            for job in (read, renew):
                with self.assertRaises(LeaseLost):
                    job.result(timeout=5)
        self.assertTrue(renewing.is_set())
        self.assertEqual(self.store.get(self.identity)["lease"]["expires_at"], expires_at)
        self.assertEqual(self.store.acquire(self.identity, "next", TTL).acquisition, lease.acquisition + 1)

    def test_identity_conflict_and_legacy_isolation(self):
        self.store.create_or_get(self.identity, self.positions)
        other_kind = self.identity_for("face-swap", self.identity.uid)
        other_owner = self.identity_for("image-generation")
        self.assertIsNone(self.store.get(other_kind))
        self.assertIsNone(self.store.get(other_owner))
        self.store.create_or_get(other_kind, [PositionSpec("a" * 64, "unknown")])
        self.store.create_or_get(other_owner, self.positions)
        for specs, quantity in ((self.positions[::-1], None), (self.positions, 1), (self.positions[:1], None)):
            with self.assertRaisesRegex(TransferError, "conflicting manifest"):
                self.store.create_or_get(self.identity, specs, verified_quantity=quantity)
        self.assertIsNone(self.store.get(self.identity)["verified_quantity"])

    def test_recovery_renewal_and_fencing(self):
        store, identity = self.store, self.identity
        store.create_or_get(identity, self.positions)
        first = store.acquire(identity, "worker-a", timedelta(milliseconds=600))
        store.start_position(identity, first, 0)
        store.complete_position(identity, first, 0, self.proof)
        store.start_position(identity, first, 1)
        time.sleep(0.7)
        with self.assertRaises(LeaseLost):
            store.release(identity, first)
        second = store.acquire(identity, "worker-b", TTL)
        self.assertGreater(second.acquisition, first.acquisition)
        data = store.get(identity)
        self.assertEqual(data["state"], "PARTIAL")
        self.assertEqual(data["positions"][0]["publication"]["sha256"], self.proof.sha256)
        self.assertEqual(data["positions"][1]["failure"], "lease_interrupted")
        for stale in (
            lambda: store.start_position(identity, first, 1),
            lambda: store.fail_position(identity, first, 1, Failure.INVALID_MEDIA),
            lambda: store.complete_position(identity, first, 1, self.proof),
            lambda: store.renew(identity, first, TTL),
            lambda: store.release(identity, first),
        ):
            with self.assertRaises(LeaseLost):
                stale()
        self.assertEqual(store.get(identity), data)
        store.renew(identity, second, TTL * 2)
        self.assertGreater(store.get(identity)["lease"]["expires_at"], data["lease"]["expires_at"])
        store.start_position(identity, second, 1)
        store.release(identity, second)
        third = store.acquire(identity, "worker-b", TTL)
        self.assertGreater(third.acquisition, second.acquisition)
        with self.assertRaises(LeaseLost):
            store.start_position(identity, second, 1)
        store.start_position(identity, third, 1)
        with self.assertRaisesRegex(TransferError, "another position"):
            store.complete_position(identity, third, 1, self.proof)
        store.complete_position(identity, third, 1, replace(self.proof, library_item_id="second-doc"))
        data = store.create_or_get(identity, self.positions)
        self.assertEqual(data["state"], "READY")
        self.assertEqual([item["attempts"] for item in data["positions"]], [1, 3])
        with self.assertRaises(TransferError):
            store.start_position(identity, third, 0)
        store.release(identity, third)
        self.assertIsNone(store.acquire(identity, "worker-c", TTL))

    def test_retry_definitive_failure_removal_and_side_effects(self):
        store, identity = self.store, self.identity
        user = self.db.collection("users").document(identity.uid)
        self.addCleanup(user.delete)
        user.set({"credits": 5, "reservedCredits": 1})
        store.create_or_get(identity, self.positions)
        lease = store.acquire(identity, "worker", TTL)
        with self.assertRaises(TransferError):
            store.record_removal(identity, 0, self.proof)
        with self.assertRaises(TransferError):
            store.complete_position(identity, lease, 0, self.proof)
        store.start_position(identity, lease, 0)
        self.assertEqual(store.get(identity)["state"], "PROCESSING")
        with self.assertRaisesRegex(TransferError, "another position is already processing"):
            store.start_position(identity, lease, 1)
        with self.assertRaisesRegex(TransferError, "^invalid failure category$"):
            store.fail_position(identity, lease, 0, "raw signed URL or exception")
        store.fail_position(identity, lease, 0, Failure.INVALID_MEDIA)
        store.start_position(identity, lease, 1)
        store.fail_position(identity, lease, 1, Failure.SOURCE_UNAVAILABLE, retry_after=TTL)
        with self.assertRaises(TransferError):
            store.start_position(identity, lease, 1)
        store.release(identity, lease)
        self.assertIsNone(store.acquire(identity, "worker", TTL))
        self.assertEqual(store.get(identity)["state"], "QUEUED")

        other = self.identity_for("image-generation")
        store.create_or_get(other, self.positions[:1])
        lease = store.acquire(other, "worker", TTL)
        store.start_position(other, lease, 0)
        store.fail_position(other, lease, 0, Failure.INVALID_MEDIA)
        self.assertEqual(store.get(other)["state"], "UNAVAILABLE")

        ready = self.identity_for("image-generation", identity.uid, "another-binding")
        store.create_or_get(ready, self.positions[:1])
        lease = store.acquire(ready, "worker", TTL)
        with self.assertRaises(LeaseLost):
            store.start_position(identity, lease, 0)
        store.start_position(ready, lease, 0)
        store.complete_position(ready, lease, 0, self.proof)
        store.record_removal(ready, 0, self.proof)
        tombstone = store.get(ready)
        store.record_removal(ready, 0, self.proof)
        self.assertEqual(store.create_or_get(ready, self.positions[:1]), tombstone)
        with self.assertRaises(TransferError):
            store.complete_position(ready, lease, 0, self.proof)
        store.release(ready, lease)
        self.assertIsNone(store.acquire(ready, "worker", TTL))
        self.assertEqual(tombstone["state"], "REMOVED")
        self.assertEqual(user.get().to_dict(), {"credits": 5, "reservedCredits": 1})
        self.assertFalse(user.collection("swaps").document(self.proof.library_item_id).get().exists)
