"""Exercise the managed image worker with loopback Firestore and simulated external I/O."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import hashlib
import io
from ipaddress import ip_address
import multiprocessing
import os
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
    raise unittest.SkipTest("requires dedicated loopback Firestore Emulator")

import httpcore
from PIL import Image

import test_face_swap_emulator as base
from app.services import managed_image_transfer, media_download
from app.services.image_generation_work import COLLECTION as WORK_COLLECTION, ImageTransferIntent, TransferMode
from app.services.image_validation import ImageValidationPolicy
from app.services.image_validation_executor import ImageExecutionPolicy
from app.services.image_work_queue import ImageWorkQueue, WorkLeaseLost, require_work_lease
from app.services.managed_image_worker import ManagedImageWorker
from app.services.media_transfer_paths import MANAGED_INDEX, managed_item_id
from app.services.media_transfers import (
    COLLECTION, CaptureKind, CaptureProof, Failure, ManifestUnavailable, MediaTransferStore,
    ObservedPositionSpec, Publication, TransferIdentity,
)
from test_media_download import ADDRESS, HOST, POLICY, Wire
from test_media_publication import SimulatedBucket
from test_media_transfer_executor_emulator import DOWNLOAD, LIMITS, RETRY
from test_media_transfers_emulator import abort_manifest_commits


def png(color):
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(buffer, format="PNG")
    return buffer.getvalue()


def build_worker(bucket, *, policy=POLICY, limits=LIMITS, retry=RETRY, **options):
    return ManagedImageWorker(
        bucket=bucket, origin_policy=policy, download_limits=DOWNLOAD,
        validation=ImageValidationPolicy(max_frames=10, max_total_pixels=1000),
        isolation=ImageExecutionPolicy(4, 0.1), limits=limits, retry=retry, **options,
    )


class MediaWire(Wire):
    def __init__(self, wire_log, bodies):
        super().__init__()
        self.wire_log = wire_log
        self.bodies = bodies

    async def read(self, max_bytes, timeout=None):
        if not self.reads:
            request = b"".join(self.writes)
            target = request.split(b" ", 2)[1].decode("ascii")
            self.wire_log.append(target)
            body = self.bodies[target]
            self.parts = [f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode(), body]
        return await super().read(max_bytes, timeout)


def stopped_observation(task_id, urls, entered, release, result):
    """Block the independent event loop to model a process paused past its lease."""
    async def observation(*args, **kwargs):
        entered.set()
        if not release.wait(15):
            raise AssertionError("stale process was not released")
        return {"taskId": task_id, "taskStatus": "SUCCEEDED", "imageUrls": urls}

    async def run():
        bucket = SimulatedBucket()
        worker = build_worker(bucket, executor_id="stopped-process", work_lease_seconds=5, work_renew_seconds=0.5)
        with patch.object(managed_image_transfer, "get", AsyncMock(side_effect=observation)), patch.object(
            httpcore.AnyIOBackend, "connect_tcp", new_callable=AsyncMock,
            side_effect=AssertionError("stale process attempted media I/O"),
        ) as dial, patch.object(
            media_download, "_resolve_addresses", AsyncMock(return_value=[ip_address(ADDRESS)]),
        ) as dns:
            report = await worker.run_once(limit=1, concurrency=1, start_seconds=5)
            result.send(([entry.outcome for entry in report.results], dns.await_count,
                         dial.await_count, len(bucket.requests)))

    try:
        asyncio.run(run())
    finally:
        result.close()


class ManagedImageWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.finance = base.EmulatorFinanceTests()
        self.finance.setUp()
        self.addCleanup(self.finance.tearDown)
        self.bucket = SimulatedBucket()
        self.store = MediaTransferStore(base.client)
        self.urls = {}
        self.bodies = {}
        self.downloads = []
        self.provider = self.enterContext(patch.object(managed_image_transfer, "get", new_callable=AsyncMock))
        self.provider.side_effect = self.task_reply
        self.enterContext(patch.object(media_download, "_resolve_addresses", AsyncMock(return_value=[ip_address(ADDRESS)])))
        self.dial = self.enterContext(patch.object(httpcore.AnyIOBackend, "connect_tcp", new_callable=AsyncMock))
        self.dial.side_effect = lambda *args: MediaWire(self.downloads, self.bodies)

    async def task_reply(self, path, *, log_response):
        self.assertFalse(log_response)
        task = path.rsplit("/", 1)[-1]
        return {"taskId": task, "taskStatus": "SUCCEEDED", "imageUrls": self.urls[task]}

    def bind(self, quantity, colors, *, policy_host=HOST):
        task = "000" + self.finance.task_id()
        key = base.credits.reserve_generation_credits(
            self.finance.uid, uuid4().hex, 0.5, "image-generation", "text-to-image",
            reservation_intent=ImageTransferIntent(quantity, TransferMode.MANAGED).to_document(),
        )["generationId"]
        base.credits.attach_generation_task(key, task, image_owner=self.finance.uid)
        identity = TransferIdentity(self.finance.uid, "image-generation", key, task)
        work = self.work(identity)
        self.addCleanup(work.delete)
        self.addCleanup(base.client.collection(COLLECTION).document(identity.key).delete)
        urls = []
        for index, color in enumerate(colors):
            data = png(color) if isinstance(color, str) else color
            target = f"/{task}/{index}?signature=fixture"
            self.bodies[target] = data
            urls.append(f"https://{policy_host}{target}")
            item_id = managed_item_id(identity.key, index)
            self.addCleanup(self.library.document(item_id).delete)
            self.addCleanup(base.client.collection(MANAGED_INDEX).document(item_id).delete)
        self.urls[task] = urls
        return identity

    @property
    def library(self):
        return self.finance.user.collection("swaps")

    def work(self, identity):
        return base.client.collection(WORK_COLLECTION).document(identity.binding_id)

    def due_now(self, identity):
        self.work(identity).update({"nextCheckAt": self.work(identity).get().read_time - timedelta(seconds=1)})

    def assert_positions(self, identity, states):
        manifest = self.store.get(identity)
        self.assertEqual([position["state"] for position in manifest["positions"]], states)
        return manifest

    async def test_ready_batches_from_persisted_work_keep_order_and_duplicates(self):
        cases = ((1, 1), (4, 4), (4, 5), (9, 9), (9, 10))
        for quantity, count in cases:
            identity = self.bind(quantity, ["red", "blue"] * (count // 2) + ["red"] * (count % 2))
            if count > 1:
                self.urls[identity.task_id][-1] = self.urls[identity.task_id][0]
            head = len(self.downloads)
            worker = build_worker(self.bucket, limits=replace(LIMITS, positions_per_run=4))
            report = await worker.run_once(limit=1, concurrency=1, start_seconds=5)
            self.assertEqual([result.work_id for result in report.results], [identity.binding_id])
            manifest = self.assert_positions(identity, ["READY"] * count)
            urls = self.urls[identity.task_id]
            targets = [url.split(HOST)[1] for url in urls]
            self.assertEqual(self.downloads[head:], targets)
            self.assertEqual(manifest["verified_quantity"], quantity)
            self.assertEqual(manifest["positions"][0]["role"], "montage" if count > quantity else "result")
            published = [position["publication"] for position in manifest["positions"]]
            self.assertEqual(len({item["library_item_id"] for item in published}), count)
            for index, item in enumerate(published):
                self.assertEqual(item["library_item_id"], managed_item_id(identity.key, index))
                body, *_ = self.bucket.objects[item["object_path"]]
                self.assertEqual(body, self.bodies[targets[index]])
                self.assertEqual(item["sha256"], hashlib.sha256(body).hexdigest())
            self.assertNotIn("signature=fixture", repr((manifest, self.work(identity).get().to_dict())))
        self.assertEqual(self.provider.await_count, len(cases))
        self.finance.balances(2.5, 0)
        self.assertEqual(len(list(self.library.stream())), sum(count for _, count in cases))
        await build_worker(self.bucket).run_once(limit=10, concurrency=1, start_seconds=5)
        self.assertEqual(self.provider.await_count, len(cases))
        self.assertEqual(len(self.bucket.requests), sum(count for _, count in cases))

    async def test_partial_terminal_failure_and_removed_position_are_not_republished(self):
        identity = self.bind(4, ["red", b"invalid fixture"])
        worker = build_worker(self.bucket)
        await worker.run_once(limit=1, concurrency=1, start_seconds=5)
        self.assert_positions(identity, ["READY", "UNAVAILABLE"])
        self.assertEqual(len(self.bucket.requests), 1)
        publication = self.store.get(identity)["positions"][0]["publication"]
        self.store.record_removal(identity, 0, Publication(**publication))
        await build_worker(self.bucket).run_once(limit=3, concurrency=1, start_seconds=5)
        self.assert_positions(identity, ["REMOVED", "UNAVAILABLE"])
        self.provider.assert_awaited_once()
        self.assertEqual(len(self.bucket.requests), 1)
        self.finance.balances(4.5, 0)

    async def test_pagination_skips_future_work_and_limits_each_cycle(self):
        due = [self.bind(1, ["red"]) for _ in range(3)]
        future = self.bind(1, ["red"])
        clock = self.work(future).get().read_time
        for identity in due:
            self.work(identity).update({"nextCheckAt": clock - timedelta(minutes=1)})
        self.work(future).update({"nextCheckAt": clock + timedelta(hours=1)})
        worker = build_worker(self.bucket)
        page = await worker.run_once(limit=2, concurrency=1, start_seconds=5)
        following = await worker.run_once(limit=2, concurrency=1, start_seconds=5, after=page.next_cursor)
        self.assertEqual([x.work_id for x in page.results + following.results],
                         sorted(identity.binding_id for identity in due))
        self.assertIsNone(self.store.get(future))
        self.assertEqual(self.provider.await_count, 3)

    async def test_capacity_is_reserved_before_external_observation(self):
        first, second = [self.bind(1, ["red"]) for _ in range(2)]
        clock = self.work(first).get().read_time
        self.work(first).update({"nextCheckAt": clock - timedelta(minutes=2)})
        self.work(second).update({"nextCheckAt": clock - timedelta(minutes=1)})
        entered = asyncio.Event()
        release = asyncio.Event()

        async def paused(path, **kwargs):
            if path.endswith(first.task_id):
                entered.set()
                await release.wait()
            return await self.task_reply(path, **kwargs)

        self.provider.side_effect = paused
        worker = build_worker(self.bucket, limits=replace(LIMITS, jobs=1))
        active = asyncio.create_task(worker.run_once(limit=1, concurrency=1, start_seconds=5))
        try:
            await asyncio.wait_for(entered.wait(), 8)
            discover = worker._queue.discover
            queued = asyncio.Event()
            loop = asyncio.get_running_loop()

            def mark_discovery(*args, **kwargs):
                candidates = discover(*args, **kwargs)
                loop.call_soon_threadsafe(queued.set)
                return candidates

            with patch.object(worker._queue, "discover", mark_discovery):
                waiting = asyncio.create_task(worker.run_once(limit=1, concurrency=1, start_seconds=0.3))
                await asyncio.wait_for(queued.wait(), 4)
                await asyncio.sleep(0.4)
                self.assertEqual(self.provider.await_count, 1)
                self.assertIsNone(self.store.get(second))
        finally:
            release.set()
            await asyncio.wait_for(active, 12)
        deferred = await asyncio.wait_for(waiting, 4)
        self.assertEqual(deferred.results, ())
        await worker.run_once(limit=1, concurrency=1, start_seconds=5)
        self.assert_positions(first, ["READY"])
        self.assert_positions(second, ["READY"])

    async def test_restart_after_charge_and_after_manifest_without_original_bytes(self):
        charged = self.bind(1, ["red"])
        base.credits.charge_reserved_generation(charged.binding_id)
        await build_worker(self.bucket).run_once(limit=1, concurrency=1, start_seconds=5)
        self.assert_positions(charged, ["READY"])
        self.finance.balances(4.5, 0)

        lost = self.bind(1, ["red"])
        service = managed_image_transfer.ManagedImageTransfers(POLICY)
        self.assertIsNotNone((await service.observe(lost.uid, lost.binding_id))._original)
        observed_calls = self.provider.await_count
        downloads = len(self.downloads)
        await build_worker(self.bucket).run_once(limit=1, concurrency=1, start_seconds=5)
        self.assert_positions(lost, ["UNAVAILABLE"])
        self.assertEqual(self.provider.await_count, observed_calls)
        self.assertEqual(len(self.downloads), downloads)
        self.finance.balances(4, 0)

    async def test_restart_after_sha_can_renew_only_matching_bytes(self):
        for color in ("red", "blue"):
            identity = self.bind(1, [color])
            observation = await managed_image_transfer.ManagedImageTransfers(POLICY).observe(
                identity.uid, identity.binding_id,
            )
            lease = self.store.acquire(identity, "stopped-worker", timedelta(seconds=30))
            self.store.start_position(identity, lease, 0)
            data = png("red")
            self.store.establish_content(
                identity, lease, 0, hashlib.sha256(data).hexdigest(), len(data),
                capture=CaptureProof(CaptureKind.ORIGINAL, observation._original.observation_id),
            )
            self.store.release(identity, lease)
            await build_worker(self.bucket).run_once(limit=1, concurrency=1, start_seconds=5)
            if color == "red":
                self.assert_positions(identity, ["READY"])
            else:
                manifest = self.assert_positions(identity, ["UNAVAILABLE"])
                self.assertEqual(manifest["positions"][0]["failure"], Failure.CONTENT_MISMATCH)
        self.assertEqual(len(self.bucket.requests), 1)
        self.finance.balances(4, 0)

    async def test_resume_ambiguous_confirmation_at_attempt_limit_reuses_private_object(self):
        identity = self.bind(1, ["red"])
        retry = replace(RETRY, attempts=1)
        confirm = MediaTransferStore.confirm_library_publication

        def lost_confirmation(store, *args, **kwargs):
            with abort_manifest_commits():
                return confirm(store, *args, **kwargs)

        with patch.object(MediaTransferStore, "confirm_library_publication", lost_confirmation):
            await build_worker(self.bucket, retry=retry).run_once(limit=1, concurrency=1, start_seconds=5)
        manifest = self.assert_positions(identity, ["RETRYABLE"])
        self.assertIn(manifest["positions"][0]["publication_candidate"]["object_path"], self.bucket.objects)
        self.assertEqual(list(self.library.stream()), [])
        self.due_now(identity)
        await build_worker(self.bucket, retry=retry).run_once(limit=1, concurrency=1, start_seconds=5)
        manifest = self.assert_positions(identity, ["READY"])
        self.assertEqual(manifest["positions"][0]["attempts"], 1)
        self.provider.assert_awaited_once()
        self.assertEqual(self.dial.await_count, 1)
        self.assertEqual(len(self.bucket.requests), 1)
        self.assertEqual(len(list(self.library.stream())), 1)
        self.finance.balances(4.5, 0)

    async def test_commit_acknowledgement_loss_preserves_official_publication(self):
        identity = self.bind(1, ["red"])
        confirm = MediaTransferStore.confirm_library_publication

        def commit_then_lose_response(store, *args, **kwargs):
            confirm(store, *args, **kwargs)
            raise ManifestUnavailable("fixture acknowledgement lost")

        with patch.object(MediaTransferStore, "confirm_library_publication", commit_then_lose_response):
            await build_worker(self.bucket).run_once(limit=1, concurrency=1, start_seconds=5)
        self.assert_positions(identity, ["READY"])
        await build_worker(self.bucket).run_once(limit=1, concurrency=1, start_seconds=5)
        self.provider.assert_awaited_once()
        self.assertEqual(len(list(self.library.stream())), 1)
        self.assertEqual(len(self.bucket.requests), 1)
        self.finance.balances(4.5, 0)

    async def test_disallows_unapproved_host_and_inconsistent_identity(self):
        invalid = self.bind(1, ["red"], policy_host="unapproved.invalid")
        mismatch = self.bind(1, ["red"])
        self.work(mismatch).update({"taskId": "unrelated"})
        await build_worker(self.bucket).run_once(limit=2, concurrency=1, start_seconds=5)
        self.assertIsNone(self.store.get(invalid))
        self.assertIsNone(self.store.get(mismatch))
        self.provider.assert_awaited_once()
        self.dial.assert_not_awaited()
        self.assertEqual(self.bucket.requests, [])
        self.finance.balances(4.5, 0.5)


    async def test_pending_generation_waits_without_consuming_position_attempts(self):
        identity = self.bind(1, ["red"])
        self.provider.side_effect = None
        self.provider.return_value = {"taskStatus": "RUNNING"}
        worker = build_worker(self.bucket)
        await worker.run_once(limit=1, concurrency=1, start_seconds=5)
        snapshot = self.work(identity).get()
        self.assertGreater(snapshot.to_dict()["nextCheckAt"], snapshot.read_time)
        self.assertIsNone(self.store.get(identity))
        await worker.run_once(limit=1, concurrency=1, start_seconds=5)
        self.provider.assert_awaited_once()
        self.finance.balances(5, 0.5)

        self.provider.side_effect = self.task_reply
        self.due_now(identity)
        await worker.run_once(limit=1, concurrency=1, start_seconds=5)
        manifest = self.assert_positions(identity, ["READY"])
        self.assertEqual(manifest["positions"][0]["attempts"], 1)

    async def test_expired_context_does_not_authorize_uncaptured_bytes(self):
        identity = self.bind(1, ["red"])
        clock = iter((0,))
        with patch.object(managed_image_transfer, "monotonic", side_effect=lambda: next(clock, 301)):
            await build_worker(self.bucket).run_once(limit=1, concurrency=1, start_seconds=5)
        self.assert_positions(identity, ["UNAVAILABLE"])
        self.provider.assert_awaited_once()
        self.dial.assert_not_awaited()
        self.finance.balances(4.5, 0)

    async def test_independent_process_can_recover_and_fence_old_observation(self):
        identity = self.bind(1, ["red"])
        spawn = multiprocessing.get_context("spawn")
        entered, release = spawn.Event(), spawn.Event()
        reader, writer = spawn.Pipe(duplex=False)
        old = spawn.Process(
            target=stopped_observation,
            args=(identity.task_id, self.urls[identity.task_id], entered, release, writer),
        )
        old.start()
        writer.close()
        survivor = build_worker(self.bucket, executor_id="surviving-process")
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 10))
            claimed = self.work(identity).get()
            first_lease = claimed.to_dict()["dispatchLease"]
            self.assertLess(claimed.read_time, first_lease["expiresAt"])
            await survivor.run_once(limit=1, concurrency=1, start_seconds=1)
            self.provider.assert_not_awaited()
            deadline = monotonic() + 8
            while self.work(identity).get().read_time < first_lease["expiresAt"]:
                self.assertLess(monotonic(), deadline)
                await asyncio.sleep(0.05)
            await survivor.run_once(limit=1, concurrency=1, start_seconds=5)
            manifest = self.assert_positions(identity, ["READY"])
            self.assertEqual(self.work(identity).get().to_dict()["dispatchAcquisition"], 2)

            release.set()
            self.assertTrue(await asyncio.to_thread(reader.poll, 8))
            self.assertEqual(reader.recv(), (["lease_lost"], 0, 0, 0))
            await asyncio.to_thread(old.join, 5)
            self.assertEqual(old.exitcode, 0)
            self.assertEqual(self.store.get(identity), manifest)
            self.assertEqual(self.work(identity).get().to_dict()["dispatchAcquisition"], 2)
            self.assertEqual(len(self.bucket.requests), 1)
            self.provider.assert_awaited_once()
            self.finance.balances(4.5, 0)
        finally:
            release.set()
            if old.is_alive():
                await asyncio.to_thread(old.join, 2)
            if old.is_alive():
                old.terminate()
                await asyncio.to_thread(old.join, 5)
            old.close()
            reader.close()

    async def test_empty_origin_and_stopped_cycle_leave_scheduled_work_unchanged(self):
        identity = self.bind(1, ["red"])
        expected = self.work(identity).get().to_dict()
        unconfigured = build_worker(self.bucket, policy=media_download.MediaOriginPolicy())
        report = await unconfigured.run_once(limit=1, concurrency=1, start_seconds=5)
        self.assertEqual(report.status, "origins_unconfigured")
        self.assertEqual(report.results, ())

        stop = asyncio.Event()
        stop.set()
        report = await build_worker(self.bucket).run_once(limit=1, concurrency=1, start_seconds=5, stop=stop)
        self.assertEqual(report.status, "paused")
        self.assertEqual(report.results, ())
        self.assertEqual(self.work(identity).get().to_dict(), expected)
        self.assertIsNone(self.store.get(identity))
        self.provider.assert_not_awaited()
        self.dial.assert_not_awaited()


    async def test_guarded_manifest_create_rejects_old_work_lease_after_funding(self):
        identity = self.bind(1, ["red"])
        base.credits.charge_reserved_generation(identity.binding_id)
        queue = ImageWorkQueue(base.client)
        candidate = queue.discover(1)[0]
        stale = queue.acquire(candidate, "first-claim", timedelta(seconds=0.25))
        ref = self.work(identity)
        expires_at = ref.get().to_dict()["dispatchLease"]["expiresAt"]
        deadline = monotonic() + 5
        while ref.get().read_time < expires_at:
            self.assertLess(monotonic(), deadline)
            await asyncio.sleep(0.025)
        current = queue.acquire(candidate, "current-claim", timedelta(seconds=10))
        self.assertEqual(current.acquisition, stale.acquisition + 1)

        def guarded_manifest(lease):
            def guard(transaction):
                require_work_lease(ref.get(transaction=transaction), lease)
            positions = [ObservedPositionSpec(uuid4().hex * 2, "image")]
            return self.store.create_or_get(identity, positions, verified_quantity=1, guard=guard)

        with self.assertRaises(WorkLeaseLost):
            guarded_manifest(stale)
        self.assertIsNone(self.store.get(identity))
        self.assertEqual(guarded_manifest(current)["state"], "QUEUED")
        self.finance.balances(4.5, 0)
        self.provider.assert_not_awaited()
