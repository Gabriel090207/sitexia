"""Real manifests, HTTP parser and image subprocess, with fake wire and bucket."""
import asyncio
import hashlib
import io
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4
from unittest.mock import AsyncMock, patch
from ipaddress import ip_address

import httpcore
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
from PIL import Image

from app.services import media_download
from app.services.image_validation import ImageValidationPolicy
from app.services.image_validation_executor import ImageExecutionCode, ImageExecutionError, ImageExecutionPolicy
from app.services.media_publication import PrivateMediaPublisher, PublicationError, _destination, prepare_image
from app.services.media_transfer_executor import (
    ExecutorLimits, MediaTransferExecutor, OriginEvidence, ResolvedOrigin, RetryPolicy, RunStatus,
)
from app.services.media_transfers import (
    COLLECTION, CaptureKind, CaptureProof, ContentConflict, LeaseLost, MediaTransferStore,
    ObservedPositionSpec, PositionSpec, Publication, PublicationConflict, TransferIdentity,
)
from test_media_download import ADDRESS, POLICY, URL, response
from test_media_publication import SimulatedBucket, downloaded, valid
import test_media_transfers_emulator


LIMITS = ExecutorLimits(2, 2, 1, 1, 1, 8192, 12, 40, 30, 8)
DOWNLOAD = media_download.MediaDownloadLimits(2048, 2048, 64, 1, 2, 3)
RETRY = RetryPolicy(2, 0.05, 0.1, 0)


class ExecutorEmulatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
            self.skipTest("dedicated loopback emulator required")
        self.db = firestore.Client(project="demo-xiaswap-finance-tests", credentials=AnonymousCredentials())
        self.addCleanup(self.db.close)
        self.store = MediaTransferStore(self.db)
        self.bucket = SimulatedBucket()
        output = io.BytesIO()
        Image.new("RGB", (2, 2), "red").save(output, format="PNG")
        self.data = output.getvalue()
        self.enterContext(patch.object(media_download, "_resolve_addresses", AsyncMock(return_value=[ip_address(ADDRESS)])))
        self.dial = self.enterContext(patch.object(httpcore.AnyIOBackend, "connect_tcp", new_callable=AsyncMock))
        self.dial.side_effect = self.wire

    def wire(self, *args):
        return response(self.data, headers=f"Content-Length: {len(self.data)}\r\n".encode())

    def setup_work(self, count=1, quantity=None, kind="image-generation", media="image", *, external=None, legacy=False):
        identity = TransferIdentity(uuid4().hex, kind, "authorized", "fixture")
        self.addCleanup(self.db.collection(COLLECTION).document(identity.key).delete)
        library = self.db.collection("users").document(identity.uid).collection("swaps")
        self.addCleanup(lambda: [doc.reference.delete() for doc in library.stream()])
        observation = uuid4().hex + uuid4().hex
        digest = "a" * 64 if legacy else external
        evidence = tuple(OriginEvidence(index, digest) for index in range(count))
        spec = PositionSpec(digest, media) if legacy else ObservedPositionSpec(observation, media, external)
        self.store.create_or_get(identity, [spec] * count, verified_quantity=quantity)
        capture = None if legacy else CaptureProof(CaptureKind.ORIGINAL, observation_id=observation)
        resolver = AsyncMock(return_value=ResolvedOrigin(URL, evidence, capture))
        return identity, resolver

    def executor(self, resolver, limits=LIMITS, isolation=None):
        return MediaTransferExecutor(
            self.store, PrivateMediaPublisher(self.bucket, self.store), resolver, origin_policy=POLICY,
            download_limits=DOWNLOAD, validation=ImageValidationPolicy(max_frames=10, max_total_pixels=1000),
            isolation=isolation or ImageExecutionPolicy(4, 0.1), limits=limits, retry=RETRY,
        )

    async def test_batches_use_real_validation_and_preserve_order(self):
        for count, quantity in ((1, 1), (4, 4), (5, 4), (9, 9), (10, 9)):
            identity, resolver = self.setup_work(count, quantity)
            result = await self.executor(resolver).run(identity, "first")
            self.assertEqual((result.status, result.published), (RunStatus.FINISHED, count))
            manifest = self.store.get(identity)
            self.assertEqual([call.args[1] for call in resolver.await_args_list], list(range(count)))
            self.assertEqual(manifest["positions"][0]["role"], "montage" if count == quantity + 1 else "result")
            self.assertEqual(len({item["publication"]["object_path"] for item in manifest["positions"]}), count)
            self.assertEqual({item["publication"]["sha256"] for item in manifest["positions"]},
                             {hashlib.sha256(self.data).hexdigest()})
            library = self.db.collection("users").document(identity.uid).collection("swaps")
            self.assertEqual(len(list(library.stream())), count)
            self.assertTrue(all(self.bucket.objects[item["publication"]["object_path"]][0] == self.data
                                for item in manifest["positions"]))

    async def test_partial_resume_without_download_then_original_capture(self):
        identity, resolver = self.setup_work(2)
        executor = self.executor(resolver, replace(LIMITS, positions_per_run=1))
        with patch.object(self.store, "confirm_library_publication", side_effect=RuntimeError("private error")):
            self.assertEqual((await executor.run(identity, "first")).failed, 1)
        self.assertEqual(self.dial.await_count, 1)
        await asyncio.sleep(0.12)
        self.assertEqual((await executor.run(identity, "second")).recovered, 1)
        self.assertEqual(self.dial.await_count, 1)
        self.assertEqual((await executor.run(identity, "third")).published, 1)
        self.assertEqual(self.dial.await_count, 2)
        self.assertEqual(self.store.get(identity)["state"], "READY")

    async def test_invalid_origin_video_invalid_file_and_validation_timeout(self):
        identity, resolver = self.setup_work()
        resolver.return_value = replace(resolver.return_value, positions=())
        self.assertEqual((await self.executor(resolver).run(identity, "a")).failed, 1)
        self.assertEqual(self.store.get(identity)["positions"][0]["failure"], "source_identity")
        identity, resolver = self.setup_work(kind="video-generation", media="video")
        self.assertEqual((await self.executor(resolver).run(identity, "a")).failed, 1)
        resolver.assert_not_called()
        self.dial.assert_not_called()
        identity, resolver = self.setup_work()
        self.assertEqual((await self.executor(resolver, isolation=ImageExecutionPolicy(0.001, 0.1))
                          .run(identity, "a")).failed, 1)
        self.assertEqual(self.store.get(identity)["positions"][0]["failure"], "validation_timeout")
        self.data = b"invalid image fixture"
        identity, resolver = self.setup_work()
        self.assertEqual((await self.executor(resolver).run(identity, "a")).failed, 1)
        self.assertEqual(self.store.get(identity)["state"], "UNAVAILABLE")

    async def test_retains_upload_resources_during_cancel_and_renews(self):
        identity, resolver = self.setup_work()
        entrant, release = threading.Event(), threading.Event()

        def block():
            entrant.set()
            if not release.wait(12):
                raise RuntimeError("fixture timeout")

        self.bucket.before_upload = block
        executor = self.executor(resolver, replace(LIMITS, renew_seconds=0.2))
        task = asyncio.create_task(executor.run(identity, "first"))
        try:
            self.assertTrue(await asyncio.to_thread(entrant.wait, 7))
            lease = self.store.get(identity)["lease"]
            await asyncio.sleep(0.5)
            self.assertGreater(self.store.get(identity)["lease"]["expires_at"], lease["expires_at"])
            self.assertEqual((await executor.run(identity, "second")).status, RunStatus.NOT_ACQUIRED)
            task.cancel()
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.store.get(identity)["state"], "READY")
        self.assertIsNone(self.store.get(identity)["lease"])
        self.assertEqual(len(self.bucket.requests), 1)
        self.assertEqual(len(self.bucket.objects), 1)

    async def test_loss_during_download_and_retry_limit(self):
        identity, resolver = self.setup_work()
        waiting = asyncio.Event()
        async def dial(*args):
            waiting.set()
            await asyncio.sleep(60)

        self.dial.side_effect = dial
        with patch.object(self.store, "renew", side_effect=LeaseLost("fixture")):
            task = asyncio.create_task(self.executor(resolver, replace(LIMITS, lease_seconds=2, renew_seconds=0.5)).run(identity, "old"))
            await asyncio.wait_for(waiting.wait(), 3)
            self.assertEqual((await task).status, RunStatus.LEASE_LOST)
        self.assertFalse(self.bucket.requests)
        await asyncio.sleep(2.05)
        self.dial.side_effect = lambda *args: response(b"x", headers=b"Content-Length: 20\r\n")
        self.assertEqual((await self.executor(resolver).run(identity, "new")).failed, 1)
        record = self.store.get(identity)["positions"][0]
        self.assertEqual((record["attempts"], record["state"]), (2, "UNAVAILABLE"))

    async def test_expired_upload_cannot_confirm_and_another_executor_recovers(self):
        identity, resolver = self.setup_work()
        entered, finish = threading.Event(), threading.Event()

        def pause_after_upload():
            entered.set()
            if not finish.wait(12):
                raise RuntimeError("fixture timeout")

        self.bucket.after_upload = pause_after_upload
        executor = self.executor(resolver, replace(LIMITS, lease_seconds=1.5, renew_seconds=0.6))
        renew = self.store.renew

        def renew_only_current(identity, lease, ttl):
            if lease.executor_id == "old":
                raise LeaseLost("simulated heartbeat interruption")
            renew(identity, lease, ttl)

        with patch.object(self.store, "renew", side_effect=renew_only_current):
            task = asyncio.create_task(executor.run(identity, "old"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 7))
                await asyncio.sleep(1.6)
                result = await executor.run(identity, "current")
                self.assertEqual(result.recovered, 1)
                self.assertEqual(self.dial.await_count, 1)
            finally:
                finish.set()
                self.assertEqual((await task).status, RunStatus.LEASE_LOST)
        self.assertEqual(len(self.bucket.requests), 1)
        self.assertEqual(self.store.get(identity)["state"], "READY")

    async def test_confirmation_contention_at_attempt_limit_preserves_upload(self):
        identity, resolver = self.setup_work()
        executor = self.executor(resolver)
        executor._retry = replace(RETRY, attempts=1)
        confirm = self.store.confirm_library_publication

        def abort_confirmation(*args, **kwargs):
            with test_media_transfers_emulator.abort_manifest_commits() as commit:
                try:
                    confirm(*args, **kwargs)
                finally:
                    self.assertEqual(commit.call_count, 5)

        with patch.object(self.store, "confirm_library_publication", side_effect=abort_confirmation):
            result = await executor.run(identity, "first")
        self.assertEqual((result.status, result.recovered, result.failed), (RunStatus.INFRASTRUCTURE, 0, 0))
        pending = self.store.get(identity)["positions"][0]
        self.assertEqual((pending["state"], pending["attempts"]), ("RETRYABLE", 1))
        self.assertIn(pending["publication_candidate"]["object_path"], self.bucket.objects)
        library = self.db.collection("users").document(identity.uid).collection("swaps")
        self.assertEqual(list(library.stream()), [])

        result = await executor.run(identity, "next")
        self.assertEqual((result.status, result.recovered, result.failed), (RunStatus.FINISHED, 1, 0))
        ready = self.store.get(identity)["positions"][0]
        self.assertEqual((ready["state"], ready["attempts"]), ("READY", 1))
        self.assertEqual(self.dial.await_count, 1)
        self.assertEqual(len(self.bucket.requests), 1)
        self.assertEqual(len(list(library.stream())), 1)

    async def test_disk_reservation_caps_inflight_positions(self):
        first, resolver_first = self.setup_work()
        second, resolver_second = self.setup_work()
        entered = asyncio.Event()

        async def resolver(identity, index):
            if identity == first:
                entered.set()
                await asyncio.sleep(60)
            return await resolver_second(identity, index)

        executor = self.executor(resolver, replace(LIMITS, temporary_bytes=4096))
        one = asyncio.create_task(executor.run(first, "one"))
        try:
            await asyncio.wait_for(entered.wait(), 4)
            two = asyncio.create_task(executor.run(second, "two"))
            await asyncio.sleep(0.25)
            resolver_second.assert_not_called()
        finally:
            one.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await one
        self.assertEqual((await two).published, 1)

    async def test_cancellation_before_and_after_acquisition(self):
        identity, resolver = self.setup_work()
        executor = self.executor(resolver, replace(LIMITS, jobs=1))
        async with executor._jobs:
            waiting = asyncio.create_task(executor.run(identity, "queued"))
            await asyncio.sleep(0)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
        self.assertEqual(self.store.get(identity)["attempts"], 0)
        entered, release = threading.Event(), threading.Event()
        original = self.store.eligible_positions

        def paused(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("fixture timeout")
            return original(*args)

        with patch.object(self.store, "eligible_positions", side_effect=paused):
            running = asyncio.create_task(executor.run(identity, "claimed"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                self.assertIsNotNone(self.store.get(identity)["lease"])
                running.cancel()
                await asyncio.sleep(0)
                self.assertFalse(running.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await running
        self.assertIsNone(self.store.get(identity)["lease"])
        self.assertEqual(self.store.get(identity)["positions"][0]["attempts"], 0)
        resolver.assert_not_called()
        self.assertEqual((await executor.run(identity, "next")).published, 1)

    async def test_renewed_origin_cannot_establish_initial_hash(self):
        identity, resolver = self.setup_work()
        resolver.return_value = replace(resolver.return_value, capture=CaptureProof(CaptureKind.RENEWED))
        executor = self.executor(resolver)
        self.assertEqual((await executor.run(identity, "runner")).failed, 1)
        self.assertEqual((await executor.run(identity, "runner")).status, RunStatus.NOT_ACQUIRED)
        item = self.store.get(identity)["positions"][0]
        self.assertEqual((item["state"], item["failure"]), ("UNAVAILABLE", "source_identity"))
        self.assertNotIn("content_evidence", item)
        self.dial.assert_not_called()
        self.assertFalse(self.bucket.requests)

    async def test_hash_persisted_before_validation_and_renewed_bytes_checked(self):
        for identical in (True, False):
            identity, resolver = self.setup_work()
            digest = hashlib.sha256(self.data).hexdigest()
            original_bytes = self.data

            async def interrupt_before_validation(*args, **kwargs):
                item = self.store.get(identity)["positions"][0]
                self.assertEqual(item["content_evidence"]["sha256"], digest)
                self.assertNotIn("publication_candidate", item)
                raise ImageExecutionError(ImageExecutionCode.TIMEOUT)

            with patch("app.services.media_transfer_executor.validate_image_isolated", interrupt_before_validation):
                self.assertEqual((await self.executor(resolver).run(identity, "runner")).failed, 1)
            baseline = self.store.get(identity)["positions"][0]["content_evidence"]
            await asyncio.sleep(0.12)
            resolver.return_value = replace(resolver.return_value, url=URL + "&renewed=1",
                                            capture=CaptureProof(CaptureKind.RENEWED))
            if not identical:
                self.data = bytes([self.data[0] ^ 1]) + self.data[1:]
            result = await self.executor(resolver).run(identity, "retry")
            item = self.store.get(identity)["positions"][0]
            self.assertEqual(item["content_evidence"], baseline)
            if identical:
                self.assertEqual(result.published, 1)
                self.assertEqual(self.bucket.objects[item["publication"]["object_path"]][0], original_bytes)
            else:
                self.assertEqual(item["failure"], "content_mismatch")
                self.assertIsNone(item["publication"])
                self.assertNotIn("publication_candidate", item)
            self.assertNotIn(URL, repr(self.store.get(identity)))
            self.data = original_bytes

    async def test_interruption_before_evidence_and_original_retry(self):
        identity, resolver = self.setup_work()
        with patch.object(self.store, "establish_content", side_effect=RuntimeError("interruption")):
            self.assertEqual((await self.executor(resolver).run(identity, "runner")).status,
                             RunStatus.INFRASTRUCTURE)
        self.assertNotIn("content_evidence", self.store.get(identity)["positions"][0])
        self.assertEqual((await self.executor(resolver).run(identity, "retry")).published, 1)

    async def test_external_proof_and_legacy_without_baseline(self):
        external_digest = "c" * 64
        identity, resolver = self.setup_work(external=external_digest)
        resolver.return_value = replace(resolver.return_value,
                                        capture=CaptureProof(CaptureKind.EXTERNAL, external_digest=external_digest))
        self.assertEqual((await self.executor(resolver).run(identity, "runner")).published, 1)
        self.assertEqual(self.store.get(identity)["positions"][0]["content_evidence"]["capture"], "external")

        for changed in ("order", "cardinality"):
            identity, resolver = self.setup_work(2, external=external_digest)
            vector = resolver.return_value.positions
            resolver.return_value = replace(resolver.return_value,
                                            positions=vector[::-1] if changed == "order" else vector[:1])
            self.assertEqual((await self.executor(resolver).run(identity, "runner")).failed, 2)
            self.assertEqual(self.store.get(identity)["state"], "UNAVAILABLE")

        identity, resolver = self.setup_work(legacy=True)
        self.assertEqual(self.store.get(identity)["schema_version"], 1)
        self.assertEqual((await self.executor(resolver).run(identity, "runner")).failed, 1)
        self.assertNotIn("content_evidence", self.store.get(identity)["positions"][0])
        self.assertEqual(self.dial.await_count, 1)

    async def test_content_fencing_and_conflicting_publication(self):
        identity, resolver = self.setup_work()
        lease = self.store.acquire(identity, "runner", timedelta(seconds=30))
        self.store.start_position(identity, lease, 0)
        proof = resolver.return_value.capture
        digest = "b" * 64
        await asyncio.gather(*(asyncio.to_thread(
            self.store.establish_content, identity, lease, 0, digest, 12, capture=proof,
        ) for _ in range(2)))
        item = self.store.get(identity)["positions"][0]
        with self.assertRaises(ContentConflict):
            self.store.establish_content(identity, lease, 0, "d" * 64, 12, capture=proof)
        path, item_id = _destination(identity, 0, "png")
        with self.assertRaises(PublicationConflict):
            self.store.pin_publication(identity, lease, 0, None, {
                "object_path": path, "library_item_id": item_id, "sha256": "d" * 64,
                "mime": "image/png", "size_bytes": 12,
            })
        self.store.release(identity, lease)
        current = self.store.acquire(identity, "other", timedelta(seconds=30))
        self.store.start_position(identity, current, 0)
        with self.assertRaises(LeaseLost):
            self.store.establish_content(identity, lease, 0, digest, 12, capture=proof)
        self.assertEqual(self.store.get(identity)["positions"][0]["content_evidence"], item["content_evidence"])
        self.store.release(identity, current)

    async def test_stale_observation_and_incomplete_download_leave_no_content_evidence(self):
        identity, resolver = self.setup_work()
        self.dial.side_effect = lambda *args: response(b"x", headers=b"Content-Length: 20\r\n")
        self.assertEqual((await self.executor(resolver).run(identity, "runner")).failed, 1)
        self.assertNotIn("content_evidence", self.store.get(identity)["positions"][0])
        await asyncio.sleep(0.12)
        resolver.return_value = replace(resolver.return_value,
                                        capture=CaptureProof(CaptureKind.ORIGINAL, observation_id="f" * 64))
        self.assertEqual((await self.executor(resolver).run(identity, "retry")).failed, 1)
        self.assertEqual(self.dial.await_count, 1)
        self.assertNotIn("content_evidence", self.store.get(identity)["positions"][0])

    async def test_legacy_candidate_recovers_without_promoting_source_digest(self):
        identity, resolver = self.setup_work(legacy=True)
        lease = self.store.acquire(identity, "previous", timedelta(seconds=30))
        self.store.start_position(identity, lease, 0)
        publisher = PrivateMediaPublisher(self.bucket, self.store)
        with tempfile.TemporaryDirectory() as directory:
            async with prepare_image(downloaded(directory, self.data), valid) as prepared:
                with patch.object(self.store, "confirm_library_publication", side_effect=RuntimeError("interrupted")):
                    with self.assertRaisesRegex(PublicationError, "^registration_failed$"):
                        publisher.publish(identity, lease, 0, prepared, source_digest="a" * 64)
        self.store.release(identity, lease)
        manifest = self.store.get(identity)
        self.assertNotIn("content_evidence", manifest["positions"][0])
        self.assertEqual((await self.executor(resolver).run(identity, "resume")).recovered, 1)
        result = self.store.get(identity)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["positions"][0]["state"], "READY")
        self.store.record_removal(identity, 0, Publication(**result["positions"][0]["publication"]))
        self.assertEqual((await self.executor(resolver).run(identity, "removed")).status, RunStatus.NOT_ACQUIRED)
        resolver.assert_not_called()
        self.dial.assert_not_called()
        self.assertEqual(len(self.bucket.requests), 1)
