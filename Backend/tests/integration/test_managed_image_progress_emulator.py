"""Public managed image progress from real Firestore work and publication records."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import os
from threading import Event
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
    raise unittest.SkipTest("requires dedicated loopback Firestore Emulator")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.api_core.exceptions import ServiceUnavailable
from google.cloud.firestore_v1 import DELETE_FIELD

import test_image_creation_emulator as creation
import test_managed_image_worker_emulator as fixture
from app.dependencies import auth as auth_dependency
from app.services import managed_image_progress, managed_image_transfer
from app.services.image_generation_work import ImageTransferIntent, TransferMode
from app.services.image_work_queue import ImageWorkQueue
from app.services.media_deletion import ManagedMediaDeletion
from app.services.media_transfer_executor import RetryPolicy
from app.services.media_transfer_paths import MANAGED_INDEX, managed_item_id
from app.services.media_transfers import COLLECTION

base = fixture.base
routes = creation.routes
_OWNER = {"Authorization": "Bearer fixture-owner"}
_OUTSIDER = {"Authorization": "Bearer fixture-other"}


class _MediaFixture(unittest.TestCase):
    # Reuse the simulated external I/O without attaching async TestCase cleanups
    # to an event-loop runner that this synchronous HTTP test never starts.
    setUp = fixture.ManagedImageWorkerTests.setUp
    task_reply = fixture.ManagedImageWorkerTests.task_reply
    bind = fixture.ManagedImageWorkerTests.bind
    library = fixture.ManagedImageWorkerTests.library
    work = fixture.ManagedImageWorkerTests.work
    due_now = fixture.ManagedImageWorkerTests.due_now


class ManagedImageProgressTests(unittest.TestCase):
    def setUp(self):
        self.media = _MediaFixture()
        self.addCleanup(self.media.doCleanups)
        self.media.setUp()
        self.uid = self.media.finance.uid
        self.db = base.client
        app = FastAPI()
        app.include_router(routes.router)
        self.client = self.enterContext(TestClient(app))
        self.enterContext(patch.object(
            auth_dependency.auth, "verify_id_token",
            side_effect=lambda token: {"uid": self.uid if token == "fixture-owner" else "another-owner"},
        ))
        self.enterContext(patch.object(base.firebase_stub, "bucket", self.media.bucket, create=True))
        self.legacy_query = self.enterContext(patch.object(routes, "get_task", new_callable=AsyncMock))
        self.legacy_create = self.enterContext(patch.object(routes, "create_text_to_image_task", new_callable=AsyncMock))

    def get(self, task_id, headers=_OWNER):
        return self.client.get(f"/image-generation/v1/tasks/{task_id}", headers=headers)

    def generation(self, identity):
        return self.db.collection("generations").document(identity.binding_id)

    def manifest(self, identity):
        return self.db.collection(COLLECTION).document(identity.key)

    def index(self, identity, position):
        return self.db.collection(MANAGED_INDEX).document(managed_item_id(identity.key, position))

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["detail"]["code"], code)
        self.assertEqual(response.headers["cache-control"], "private, no-store")

    def payload(self, response, task_id, status, *, paused=False, wait_reason=None):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        body = response.json()
        self.assertEqual(set(body), {"taskId", "contractVersion", "generation", "isPaused", "waitReason", "transfer"})
        self.assertEqual(body["taskId"], task_id)
        self.assertEqual(body["contractVersion"], 1)
        self.assertEqual(body["generation"], {"status": status})
        self.assertIs(body["isPaused"], paused)
        self.assertEqual(body["waitReason"], wait_reason)
        return body

    def transfer(self, response, task_id, status, terminal, *, paused=False, wait_reason=None):
        body = self.payload(response, task_id, "SUCCEEDED", paused=paused, wait_reason=wait_reason)["transfer"]
        self.assertEqual(set(body), {"status", "isTerminal", "items"})
        self.assertEqual(body["status"], status)
        self.assertIs(body["isTerminal"], terminal)
        return body["items"]

    def observe(self, identity, status="SUCCEEDED", *, urls=None):
        observation = {
            "taskId": identity.task_id, "taskStatus": status,
            "imageUrls": self.media.urls[identity.task_id] if urls is None else urls,
        }
        with patch.object(managed_image_transfer, "get", AsyncMock(return_value=observation)):
            return asyncio.run(managed_image_transfer.ManagedImageTransfers(fixture.POLICY).observe(
                self.uid, identity.binding_id,
            ))

    def process(self, identity, **options):
        # The worker discovers globally; give this fixture an unambiguous first schedule.
        self.media.work(identity).update({"nextCheckAt": datetime(1970, 1, 2, tzinfo=UTC)})
        worker = fixture.build_worker(self.media.bucket, **options)
        report = asyncio.run(worker.run_once(limit=1, concurrency=1, start_seconds=5))
        self.assertEqual([result.work_id for result in report.results], [identity.binding_id], repr(report))
        return report.results[0]

    def test_authorization_validates_identity_without_disclosing_other_tasks(self):
        known_id = "000987654321012345678901234567890123456789"
        with patch.object(self.media.finance, "task_id", return_value=known_id[3:]):
            identity = self.media.bind(1, ["red"])
        response = self.get(identity.task_id, {})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")
        missing = self.get(str(uuid4().int))
        other = self.get(identity.task_id, _OUTSIDER)
        self.error(missing, 404, "image_progress_not_found")
        self.assertEqual(other.status_code, missing.status_code)
        self.assertEqual(other.json(), missing.json())
        self.error(self.get("%20"), 400, "image_progress_invalid_task_id")
        self.assertGreater(len(identity.task_id), 30)
        self.assertEqual(identity.task_id, known_id)
        self.generation(identity).update({"type": "video-generation"})
        wrong_kind = self.get(identity.task_id)
        self.assertEqual(wrong_kind.status_code, missing.status_code)
        self.assertEqual(wrong_kind.json(), missing.json())
        self.generation(identity).update({"type": "image-generation"})
        self.assertIsNone(self.payload(self.get(identity.task_id), identity.task_id, "PENDING")["transfer"])
        self.media.provider.assert_not_awaited()
        self.legacy_query.assert_not_awaited()
        self.assertFalse(self.manifest(identity).get().exists)

    def test_legacy_and_old_tasks_are_unchanged_and_managed_creation_remains_disabled(self):
        task_id = self.media.finance.task_id()
        self.legacy_create.return_value = {"taskId": task_id}
        payload = {"prompt": "simulação local", "style": "realistic", "quantity": 1}
        response = self.client.post(
            "/image-generation/text-to-image", json={**payload, "transferMode": "MANAGED"}, headers=_OWNER,
        )
        self.assertEqual(response.status_code, 422)
        self.legacy_create.assert_not_awaited()
        response = self.client.post("/image-generation/text-to-image", json=payload, headers=_OWNER)
        self.assertEqual(response.json(), {"taskId": task_id})
        self.legacy_create.assert_awaited_once()
        generation_id = base.credits.get_generation_by_task_for_user(task_id, self.uid)["generationId"]
        generation = self.db.collection("generations").document(generation_id)
        self.error(self.get(task_id), 409, "image_progress_incompatible_mode")
        generation.update({"reservationIntent": DELETE_FIELD})
        self.error(self.get(task_id), 409, "image_progress_incompatible_mode")
        self.legacy_query.return_value = {"taskId": task_id, "taskStatus": "RUNNING"}
        response = self.client.get(f"/image-generation/task/{task_id}", headers=_OWNER)
        self.assertEqual(response.json(), {"taskId": task_id, "taskStatus": "RUNNING"})
        self.legacy_query.assert_awaited_once_with(task_id)
        self.legacy_query.reset_mock()
        managed = self.media.bind(1, ["red"])
        response = self.client.get(f"/image-generation/task/{managed.task_id}", headers=_OWNER)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "image_task_managed")
        self.legacy_query.assert_not_awaited()
        self.media.provider.assert_not_awaited()

    def test_rejects_incompatible_versions_work_and_manifest(self):
        identity = self.media.bind(1, ["red"])
        generation = self.generation(identity)
        work = self.media.work(identity)
        for ref, field in ((generation, "reservationIntent.contractVersion"), (work, "contractVersion")):
            with self.subTest(field=field):
                ref.update({field: 99})
                self.error(self.get(identity.task_id), 409, "image_progress_incompatible_version")
                ref.update({field: 1})
        work.update({"requestedQuantity": 4})
        self.error(self.get(identity.task_id), 409, "image_progress_inconsistent")
        work.update({"requestedQuantity": 1})
        self.observe(identity)
        self.manifest(identity).update({"schema_version": 99})
        self.error(self.get(identity.task_id), 409, "image_progress_inconsistent")

    def test_generation_states_follow_authorized_observation_and_not_financial_status(self):
        identity = self.media.bind(1, ["red"])
        for status in ("PENDING", "RUNNING", "UNKNOWN"):
            with self.subTest(status=status):
                self.observe(identity, status)
                body = self.payload(self.get(identity.task_id), identity.task_id, status)
                self.assertIsNone(body["transfer"])
        self.observe(identity, "FAILED")
        self.media.finance.balances(5, 0)
        self.assertIsNone(self.payload(self.get(identity.task_id), identity.task_id, "FAILED")["transfer"])
        paid_without_observation = self.media.bind(1, ["blue"])
        base.credits.charge_reserved_generation(paid_without_observation.binding_id)
        before = self.get(paid_without_observation.task_id)
        self.assertEqual(before.status_code, 200, before.text)
        self.assertNotIn(before.json()["generation"]["status"], {"SUCCEEDED", "FAILED"})
        self.assertIsNone(before.json()["transfer"])
        self.observe(paid_without_observation)
        self.generation(paid_without_observation).update({"creditStatus": "released"})
        self.error(self.get(paid_without_observation.task_id), 409, "image_progress_inconsistent")
        self.assertEqual(self.generation(paid_without_observation).get().to_dict()["creditStatus"], "released")

    def test_authorized_success_with_no_images_stays_separate_from_generation_failure(self):
        identity = self.media.bind(1, ["red"])
        with self.assertRaises(managed_image_transfer.ObservationError) as unavailable:
            self.observe(identity, urls=[])
        self.assertEqual(unavailable.exception.code, managed_image_transfer.ObservationCode.INVALID_RESULTS)
        items = self.transfer(self.get(identity.task_id), identity.task_id, "UNAVAILABLE", True)
        self.assertEqual(items, [])
        self.assertFalse(self.manifest(identity).get().exists)
        self.media.finance.balances(4.5, 0)

    def test_later_success_cannot_reverse_persisted_release(self):
        identity = self.media.bind(1, ["red"])
        base.credits.release_reserved_generation(identity.binding_id)
        with self.assertRaises(managed_image_transfer.ObservationError) as conflict:
            self.observe(identity)
        self.assertEqual(conflict.exception.code, managed_image_transfer.ObservationCode.FINANCIAL_CONFLICT)
        self.error(self.get(identity.task_id), 409, "image_progress_inconsistent")
        self.media.finance.balances(5, 0)
        self.assertFalse(self.manifest(identity).get().exists)

    def test_views_success_before_manifest_queued_and_processing_without_side_effects(self):
        identity = self.media.bind(1, ["red"])
        entered, resume = Event(), Event()
        service = managed_image_transfer.ManagedImageTransfers(fixture.POLICY)
        original = service._store.create_or_get

        def delayed(*args, **kwargs):
            entered.set()
            if not resume.wait(10):
                raise AssertionError("manifest fixture did not resume")
            return original(*args, **kwargs)

        with patch.object(service._store, "create_or_get", side_effect=delayed), ThreadPoolExecutor(1) as pool:
            observing = pool.submit(lambda: asyncio.run(service.observe(self.uid, identity.binding_id)))
            try:
                self.assertTrue(entered.wait(8))
                items = self.transfer(self.get(identity.task_id), identity.task_id, "PENDING_MANIFEST", False)
                self.assertEqual(items, [])
                self.assertFalse(self.manifest(identity).get().exists)
                self.assertEqual(self.media.provider.await_count, 1)
            finally:
                resume.set()
            observing.result(timeout=8)
        items = self.transfer(self.get(identity.task_id), identity.task_id, "QUEUED", False)
        self.assertEqual(items, [{"position": 0, "role": "result", "status": "PENDING"}])
        lease = self.media.store.acquire(identity, "fixture", timedelta(minutes=1))
        self.media.store.start_position(identity, lease, 0)
        items = self.transfer(self.get(identity.task_id), identity.task_id, "PROCESSING", False)
        self.assertEqual(items, [{"position": 0, "role": "result", "status": "PROCESSING"}])
        manifest_ref = self.manifest(identity)
        manifest_snapshot = manifest_ref.get()
        manifest_ref.update({"lease.expires_at": manifest_snapshot.read_time - timedelta(seconds=1)})
        items = self.transfer(self.get(identity.task_id), identity.task_id, "QUEUED", False, wait_reason="RECOVERY")
        self.assertEqual(items, [{"position": 0, "role": "result", "status": "PENDING"}])
        self.assertEqual(manifest_ref.get().to_dict()["positions"][0]["state"], "PROCESSING")

    def test_partial_backoff_pause_terminal_results_and_unavailable_media(self):
        active = self.media.bind(4, ["red", "blue"])

        class TemporarilyUnavailableWire(fixture.MediaWire):
            async def read(self, max_bytes, timeout=None):
                if b"/1?signature=fixture HTTP/" in b"".join(self.writes):
                    if not self.reads:
                        self.parts = [b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"]
                    return await fixture.Wire.read(self, max_bytes, timeout)
                return await super().read(max_bytes, timeout)

        original_dial = self.media.dial.side_effect
        try:
            self.media.dial.side_effect = lambda *args: TemporarilyUnavailableWire(
                self.media.downloads, self.media.bodies,
            )
            self.process(active, retry=RetryPolicy(2, 600, 600, 0))
        finally:
            self.media.dial.side_effect = original_dial
        items = self.transfer(self.get(active.task_id), active.task_id, "PARTIAL", False, wait_reason="BACKOFF")
        self.assertEqual(items, [
            {"position": 0, "role": "result", "status": "READY", "itemId": managed_item_id(active.key, 0)},
            {"position": 1, "role": "result", "status": "PENDING"},
        ])
        self.assertEqual(self.manifest(active).get().to_dict()["positions"][1]["state"], "RETRYABLE")
        self.media.due_now(active)
        queue = ImageWorkQueue(self.db)
        candidate = next(candidate for candidate in queue.discover(20) if candidate.work_id == active.binding_id)
        lease = queue.acquire(candidate, "fixture-pause", timedelta(seconds=30))
        queue.finish(lease, delay=None, outcome="paused_infrastructure", failures=8)
        self.assertEqual(self.transfer(self.get(active.task_id), active.task_id, "PARTIAL", False, paused=True), items)
        self.assertNotIn("nextCheckAt", self.media.work(active).get().to_dict())

        terminal = self.media.bind(4, ["red", b"unsupported bytes"])
        outcome = self.process(terminal)
        positions = self.manifest(terminal).get().to_dict()["positions"]
        self.assertEqual([position["state"] for position in positions], ["READY", "UNAVAILABLE"],
                         (outcome, [position["failure"] for position in positions]))
        items = self.transfer(self.get(terminal.task_id), terminal.task_id, "PARTIAL", True)
        self.assertEqual(items[1], {
            "position": 1, "role": "result", "status": "UNAVAILABLE", "code": "image_result_unavailable",
        })

        unavailable = self.media.bind(1, [b"unsupported bytes"])
        self.process(unavailable)
        items = self.transfer(self.get(unavailable.task_id), unavailable.task_id, "UNAVAILABLE", True)
        self.assertEqual(items, [{
            "position": 0, "role": "result", "status": "UNAVAILABLE", "code": "image_result_unavailable",
        }])

    def test_real_worker_publishes_lots_and_queries_are_repeatable_read_only(self):
        for quantity, count in ((1, 1), (4, 4), (4, 5), (9, 9), (9, 10)):
            with self.subTest(quantity=quantity, count=count):
                identity = self.media.bind(quantity, ["red"] * count)
                self.media.urls[identity.task_id][-1] = self.media.urls[identity.task_id][0]
                self.process(identity)
                manifest = self.manifest(identity)
                manifest_data = manifest.get().to_dict()
                refs = [self.generation(identity), self.media.work(identity), manifest, self.media.finance.user]
                for position in range(count):
                    item_id = managed_item_id(identity.key, position)
                    refs.extend((self.media.library.document(item_id), self.index(identity, position)))
                before = [ref.get().update_time for ref in refs]
                calls = (self.media.provider.await_count, self.media.dial.await_count,
                         len(self.media.bucket.requests), len(self.media.bucket.reads))
                with ThreadPoolExecutor(4) as pool:
                    responses = list(pool.map(lambda _: self.get(identity.task_id), range(4)))
                self.assertEqual([response.json() for response in responses], [responses[0].json()] * 4)
                items = self.transfer(responses[0], identity.task_id, "READY", True)
                self.assertEqual(items, [
                    {"position": position, "role": "montage" if position == 0 and count > quantity else "result",
                     "status": "READY", "itemId": managed_item_id(identity.key, position)}
                    for position in range(count)
                ])
                for secret in (identity.binding_id, identity.key, self.uid, "signature=fixture", fixture.HOST,
                               manifest_data["positions"][0]["publication"]["sha256"],
                               manifest_data["positions"][0]["publication"]["object_path"]):
                    self.assertNotIn(secret, responses[0].text)
                self.assertEqual([ref.get().update_time for ref in refs], before)
                self.assertEqual((self.media.provider.await_count, self.media.dial.await_count,
                                  len(self.media.bucket.requests), len(self.media.bucket.reads)), calls)
        self.media.finance.balances(2.5, 0)
        self.legacy_query.assert_not_awaited()
        self.legacy_create.assert_not_awaited()

    def test_ready_association_must_match_library_and_index(self):
        identity = self.media.bind(1, ["red"])
        self.process(identity)
        item_id = managed_item_id(identity.key, 0)
        library = self.media.library.document(item_id)
        index = self.index(identity, 0)
        original = index.get().to_dict()
        index.update({"position": 1})
        response = self.get(identity.task_id)
        self.error(response, 409, "image_progress_inconsistent")
        self.assertNotIn(item_id, response.text)
        index.set(original)
        library.update({"imageUrl": "https://untrusted.invalid/fixture-private-result"})
        response = self.get(identity.task_id)
        self.error(response, 409, "image_progress_inconsistent")
        self.assertNotIn("untrusted.invalid", response.text)
        library.delete()
        response = self.get(identity.task_id)
        self.error(response, 409, "image_progress_inconsistent")
        self.assertNotIn(item_id, response.text)

    def test_concurrent_removal_projects_one_consistent_snapshot(self):
        identity = self.media.bind(1, ["red"])
        self.process(identity)
        item_id = managed_item_id(identity.key, 0)
        ready_read, deleted = Event(), Event()
        original = managed_image_progress._ready_item_ids

        def hold_snapshot(*args, **kwargs):
            ready_read.set()
            if not deleted.wait(10):
                raise AssertionError("deletion fixture did not complete")
            return original(*args, **kwargs)

        with patch.object(managed_image_progress, "_ready_item_ids", side_effect=hold_snapshot):
            with ThreadPoolExecutor(1) as pool:
                request = pool.submit(self.get, identity.task_id)
                try:
                    self.assertTrue(ready_read.wait(8))
                    ManagedMediaDeletion(self.db, self.media.bucket)._start(self.uid, item_id, allow_new=True)
                finally:
                    deleted.set()
                concurrent = request.result(timeout=8)
        self.assertEqual(concurrent.status_code, 200, concurrent.text)
        if concurrent.json()["transfer"]["status"] == "READY":
            items = self.transfer(concurrent, identity.task_id, "READY", True)
            self.assertEqual(items, [{"position": 0, "role": "result", "status": "READY", "itemId": item_id}])
        else:
            items = self.transfer(concurrent, identity.task_id, "REMOVED", True)
            self.assertEqual(items, [{"position": 0, "role": "result", "status": "REMOVED"}])
        items = self.transfer(self.get(identity.task_id), identity.task_id, "REMOVED", True)
        self.assertEqual(items, [{"position": 0, "role": "result", "status": "REMOVED"}])

    def test_unavailable_firestore_returns_sanitized_retryable_error(self):
        identity = self.media.bind(1, ["red"])
        with patch.object(self.db, "transaction", side_effect=ServiceUnavailable("fixture-private-key")):
            response = self.get(identity.task_id)
        self.error(response, 503, "image_progress_unavailable")
        self.assertEqual(response.headers["retry-after"], "5")
        self.assertNotIn("fixture-private-key", response.text)
        self.media.provider.assert_not_awaited()
