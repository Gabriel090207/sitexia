"""Private image observation against loopback Firestore, with simulated provider responses."""
import asyncio
from dataclasses import asdict, replace
from datetime import timedelta
import os
import threading
import unittest
from unittest.mock import AsyncMock, patch

if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
    raise unittest.SkipTest("requires dedicated loopback Firestore Emulator")

from google.api_core.exceptions import DeadlineExceeded
from google.cloud.firestore_v1 import DELETE_FIELD

import test_face_swap_emulator as base
import test_image_creation_emulator as creation
from app.services import image_reconciliation
from app.services import managed_image_transfer as managed
from app.services.image_generation_work import ImageWorkPhase
from app.services.media_download import MediaOriginPolicy
from app.services.media_transfer_paths import MANAGED_INDEX, managed_item_id, managed_object_path
from app.services.media_transfers import COLLECTION, CaptureKind, Publication, TransferIdentity

URL = "https://fixture.invalid/image?signature=fictional"
OTHER = "https://fixture.invalid/other"
Code = managed.ObservationCode


class ManagedImageObservationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = creation.ImageWorkTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.uid = self.fixture.uid
        self.task = self.fixture.task_id
        self.service = managed.ManagedImageTransfers(MediaOriginPolicy(frozenset({"fixture.invalid"})))
        self.provider = self.enterContext(patch.object(managed, "get", new_callable=AsyncMock))

    def bind(self, quantity=4, mode="MANAGED"):
        self.key = self.fixture.reserve(mode, quantity)
        base.credits.attach_generation_task(self.key, self.task, image_owner=self.uid)
        self.work = base.client.collection("image_generation_work").document(self.key)
        self.generation = base.client.collection("generations").document(self.key)
        self.identity = TransferIdentity(self.uid, "image-generation", self.key, self.task)
        self.manifest = base.client.collection(COLLECTION).document(self.identity.key)
        self.addCleanup(self.work.delete)
        self.addCleanup(self.manifest.delete)

    def observe(self):
        return asyncio.run(self.service.observe(self.uid, self.key))

    def assert_code(self, code):
        with self.assertRaises(managed.ObservationError) as caught:
            self.observe()
        self.assertEqual(caught.exception.code, code)

    def test_authorization_precedes_query_and_uses_private_intent(self):
        self.bind()
        with self.assertRaises(managed.ObservationError) as caught:
            self.service.locate("other-owner", self.key)
        self.assertEqual(caught.exception.code, Code.IDENTITY_MISMATCH)
        for field, value in (("taskId", "other"), ("requestedQuantity", 9), ("contractVersion", True),
                             ("schemaVersion", 2), ("intentField", "clientIntent")):
            with self.subTest(field=field):
                original = self.work.get().to_dict()
                self.work.update({field: value})
                self.assert_code(Code.INCOMPATIBLE_WORK)
                self.work.set(original)
        self.provider.assert_not_awaited()

    def test_legacy_work_is_not_authorized(self):
        self.bind(mode="LEGACY")
        self.assert_code(Code.INCOMPATIBLE_WORK)
        self.provider.assert_not_awaited()

    def test_statuses_and_task_identity(self):
        self.bind()
        for status in ("PENDING", "RUNNING", "UNKNOWN", "unrecognized"):
            self.provider.return_value = {"taskId": self.task, "taskStatus": status}
            self.assertEqual(self.observe().status, status if status != "unrecognized" else "UNKNOWN")
            self.provider.assert_awaited_with(f"/openapi/v1/tasks/{self.task}", log_response=False)
        self.provider.return_value = []
        self.assert_code(Code.INVALID_RESPONSE)
        for invalid in (None, True, int(self.task), "unrelated", []):
            self.provider.return_value = {"taskId": invalid, "taskStatus": "SUCCEEDED"}
            self.assert_code(Code.IDENTITY_MISMATCH)
        self.fixture.finance.balances(5, 0.8)
        self.assertFalse(self.manifest.get().exists)
        self.provider.return_value = {"taskStatus": "FAILED"}
        self.assertEqual(self.observe().phase, ImageWorkPhase.GENERATION_FAILED)
        self.provider.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": [URL]}
        self.assert_code(Code.FINANCIAL_CONFLICT)
        self.fixture.finance.balances(5, 0)

    def test_charged_result_validation_and_recovery(self):
        self.bind()
        for invalid in ([], [False], ["https://other.invalid/"], [URL] * 65):
            self.provider.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": invalid}
            self.assert_code(Code.INVALID_RESULTS)
            self.assertFalse(self.manifest.get().exists)
        self.fixture.finance.balances(4.2, 0)
        self.provider.return_value = {"taskStatus": "FAILED"}
        self.assert_code(Code.FINANCIAL_CONFLICT)
        self.provider.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": [URL, URL, OTHER]}
        result = self.observe()
        self.assertEqual(result.phase, ImageWorkPhase.MANIFEST_ESTABLISHED)
        snapshot = self.manifest.get().to_dict()
        self.assertEqual(snapshot["total"], 3)
        self.assertEqual(snapshot["verified_quantity"], 4)
        self.assertNotIn("signature", repr(snapshot) + repr(self.work.get().to_dict()) + repr(result))
        self.provider.reset_mock()
        self.assertIsNone(self.observe()._original)
        self.provider.assert_not_awaited()

    def test_concurrent_observations_keep_only_winners_references(self):
        self.bind()
        # Reconciliation may have charged the work before observing its media.
        base.credits.charge_reserved_generation(self.key)
        gate = threading.Barrier(2)

        async def reply(*args, **kwargs):
            index = gate.wait(10)
            return {"taskStatus": "SUCCEEDED", "imageUrls": [URL] if index else [OTHER] * 5}

        self.provider.side_effect = reply
        results = self.fixture.finance.parallel(lambda _: self.observe())
        winners = [x for x in results if x._original]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        snapshot = self.manifest.get().to_dict()
        self.assertEqual(snapshot["total"], len(winner._original.urls))
        self.assertEqual(snapshot["intent"][0]["observation_id"], winner._original.observation_id)
        self.assertEqual(snapshot["intent"][0]["role"], "montage" if snapshot["total"] == 5 else "result")
        self.fixture.finance.balances(4.2, 0)
        lease = self.service._store.acquire(self.identity, "executor", timedelta(seconds=30))
        self.service._store.start_position(self.identity, lease, 0)
        origin = asyncio.run(self.service.resolver(winner)(self.identity, 0))
        self.assertEqual((origin.url, origin.capture.kind), (winner._original.urls[0], CaptureKind.ORIGINAL))
        loser = next(x for x in results if x._original is None)
        self.assertIsNone(asyncio.run(self.service.resolver(loser)(self.identity, 0)))

    def test_renewed_reference_needs_content_and_matching_cardinality(self):
        self.bind(9)
        self.provider.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": [URL] + [OTHER] * 9}
        original = self.observe()
        snapshot = self.manifest.get().to_dict()
        self.assertEqual([item["role"] for item in snapshot["intent"]], ["montage"] + ["result"] * 9)
        recovered = self.observe()
        store = self.service._store
        lease = store.acquire(self.identity, "executor", timedelta(seconds=30))
        store.start_position(self.identity, lease, 0)
        resolve = self.service.resolver(recovered)
        self.assertIsNone(asyncio.run(resolve(self.identity, 0)))
        self.assertIsNone(asyncio.run(resolve(self.identity, 1)))
        source = asyncio.run(self.service.resolver(original)(self.identity, 0))
        store.establish_content(self.identity, lease, 0, "a" * 64, 3, capture=source.capture)
        self.provider.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": [OTHER]}
        self.assertIsNone(asyncio.run(resolve(self.identity, 0)))
        self.provider.return_value["imageUrls"] *= 10
        candidate = asyncio.run(resolve(self.identity, 0))
        self.assertEqual((candidate.url, candidate.capture.kind), (OTHER, CaptureKind.RENEWED))
        self.assertEqual(store.content_identity(store.get(self.identity)["positions"][0]), ("a" * 64, 3))
        expired = replace(original, _original=replace(original._original, expires_at=0))
        self.provider.return_value["imageUrls"] = [OTHER, URL] + [OTHER] * 8
        self.assertIsNone(asyncio.run(self.service.resolver(expired)(self.identity, 0)))
        item_id = managed_item_id(self.identity.key, 0)
        path = managed_object_path(self.uid, self.identity.kind, item_id, "png")
        publication = Publication(path, "1", "a" * 64, "image/png", 3, item_id)
        self.addCleanup(store._library_item(self.identity, item_id).delete)
        self.addCleanup(base.client.collection(MANAGED_INDEX).document(item_id).delete)
        candidate = asdict(publication)
        del candidate["object_generation"]
        store.pin_publication(self.identity, lease, 0, None, candidate)
        store.confirm_library_publication(self.identity, lease, 0, publication, {"imageUrl": OTHER})
        self.provider.reset_mock()
        self.assertIsNone(asyncio.run(resolve(self.identity, 0)))
        store.record_removal(self.identity, 0, publication)
        self.assertIsNone(asyncio.run(resolve(self.identity, 0)))
        self.provider.assert_not_awaited()

    def test_inconclusive_manifest_write_and_gap_after_charge(self):
        self.bind(1)
        self.provider.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": [URL]}
        store = self.service._store
        create = store.create_or_get
        with patch.object(store, "create_or_get", side_effect=DeadlineExceeded("fixture")):
            self.assert_code(Code.INFRASTRUCTURE)
        self.assertFalse(self.manifest.get().exists)
        self.fixture.finance.balances(4.2, 0)

        def committed(*args, **kwargs):
            create(*args, **kwargs)
            raise DeadlineExceeded("fixture")

        with patch.object(store, "create_or_get", side_effect=committed):
            result = self.observe()
        self.assertIsNotNone(result._original)
        self.assertEqual(self.manifest.get().to_dict()["intent"][0]["observation_id"],
                         result._original.observation_id)
        self.fixture.finance.balances(4.2, 0)

    def test_actual_get_blocks_managed_before_provider(self):
        self.bind()
        routes = creation.routes
        app = creation.FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser(self.uid, {})
        with creation.TestClient(app) as client, patch.object(routes, "get_task", new_callable=AsyncMock) as query:
            response = client.get(f"/image-generation/task/{self.task}")
            self.generation.update({"reservationIntent": DELETE_FIELD})
            incompatible = client.get(f"/image-generation/task/{self.task}")
        self.assertEqual(incompatible.status_code, 409)
        self.assertEqual(incompatible.json()["detail"]["code"], "image_task_incompatible")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "image_task_managed")
        self.assertNotIn("imageUrls", response.text)
        query.assert_not_awaited()
        self.fixture.finance.balances(5, 0.8)

    def test_reconciliation_and_observation_share_financial_decision(self):
        self.bind()
        gate = threading.Barrier(2)

        async def results(*args, **kwargs):
            gate.wait(10)
            return {"taskStatus": "SUCCEEDED", "imageUrls": [URL] * 4}

        def concurrent(index):
            if index == 0:
                return self.observe()
            gate.wait(10)
            return asyncio.run(image_reconciliation.reconcile_image_reservations())

        self.provider.side_effect = results
        with patch.object(image_reconciliation, "list_reserved_image_generations",
                          return_value=[self.generation.get()]), patch.object(
            image_reconciliation, "get", AsyncMock(return_value={"taskId": self.task, "taskStatus": "SUCCEEDED"}),
        ) as reconciliation_query:
            try:
                observation, reconciliation = self.fixture.finance.parallel(concurrent)
                self.assertIn(reconciliation["results"][0]["outcome"], {"charged", "kept_error"})
            except managed.ObservationError as error:
                self.assertTrue(error.retryable)
                self.provider.side_effect = None
                self.provider.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": [URL] * 4}
                observation = self.observe()
            reconciliation_query.assert_awaited_once()
        self.assertEqual(self.generation.get().to_dict()["creditStatus"], "charged")
        self.assertEqual(observation.phase, ImageWorkPhase.MANIFEST_ESTABLISHED)
        self.assertEqual(self.manifest.get().to_dict()["total"], 4)
        self.fixture.finance.balances(4.2, 0)
