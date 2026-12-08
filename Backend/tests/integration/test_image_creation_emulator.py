"""Image creation through FastAPI with loopback Firestore and mocked provider."""
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_face_swap_emulator as base

fake_provider = types.ModuleType("app.services.deepswap")
fake_provider.create_text_to_image_task = AsyncMock()
fake_provider.get_task = AsyncMock()
with patch.dict(base.sys.modules, {"app.services.deepswap": fake_provider}):
    from app.routes import image_generation as routes


class ImageCreationFinanceTests(unittest.TestCase):
    def setUp(self):
        self.finance = base.EmulatorFinanceTests("test_reserve_sufficient_balance")
        self.finance.setUp()
        self.addCleanup(self.finance.tearDown)
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser(self.finance.uid, {})
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.create = AsyncMock()
        self.query = AsyncMock()
        for name, mock in (("create_text_to_image_task", self.create), ("get_task", self.query)):
            patcher = patch.object(routes, name, mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self):
        return self.client.post("/image-generation/text-to-image", json={
            "prompt": "local fixture", "style": "realistic", "quantity": 4,
        })

    def test_post_links_before_success_and_repeat_queries_charge_once(self):
        task_id = self.finance.task_id()
        self.create.return_value = {"taskId": int(task_id), "private": "external fixture"}
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"taskId": task_id})
        generation = base.credits.get_generation_by_task_for_user(task_id, self.finance.uid)
        self.assertEqual(generation["type"], "image-generation")
        self.finance.balances(5, 0.8)

        self.query.return_value = {"taskId": task_id, "taskStatus": "SUCCEEDED", "imageUrls": ["https://media.invalid/image"]}
        for _ in range(2):
            self.assertEqual(self.client.get("/image-generation/task/" + task_id).status_code, 200)
        self.finance.balances(4.2, 0)
        self.create.assert_awaited_once()

    def test_public_quantities_persist_as_legacy_even_with_managed_request_fields(self):
        for quantity in (1, 4, 9):
            with self.subTest(quantity=quantity):
                self.finance.user.update({"credits": 20})
                task_id = "000" + self.finance.task_id()
                self.create.return_value = {"taskId": task_id}
                payload = {
                    "prompt": "fixture", "style": "realistic", "quantity": quantity,
                }
                self.assertEqual(self.client.post("/image-generation/text-to-image", json={
                    **payload,
                    "transferMode": "MANAGED", "contractVersion": 1,
                }).status_code, 422)
                response = self.client.post("/image-generation/text-to-image", json=payload)
                self.assertEqual(response.json(), {"taskId": task_id})
                key = base.credits.get_generation_by_task_for_user(task_id, self.finance.uid)["generationId"]
                self.assertEqual(self.generation(key)["reservationIntent"], {
                    "schemaVersion": 1, "contractVersion": 1,
                    "requestedQuantity": quantity, "transferMode": "LEGACY",
                })
                self.assertEqual(self.create.await_args.args[-1], quantity)
                self.assertFalse(base.client.collection("image_generation_work").document(key).get().exists)

    def test_timeout_preserves_reservation_without_resubmission(self):
        self.create.side_effect = httpx.ReadTimeout("external fixture")
        response = self.post()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"]["code"], "image_creation_unconfirmed")
        self.assertNotIn("external fixture", response.text)
        self.finance.balances(5, 0.8)
        self.create.assert_awaited_once()
        self.query.assert_not_awaited()

    def create_linked_task(self, task_id):
        self.create.return_value = {"taskId": task_id}
        self.assertEqual(self.post().status_code, 200)
        return base.credits.get_generation_by_task_for_user(task_id, self.finance.uid)["generationId"]

    def generation(self, generation_id):
        return base.client.collection("generations").document(generation_id).get().to_dict()

    def test_wrong_identity_and_unknown_preserve_the_actual_reservation(self):
        task_id = "000" + self.finance.task_id()
        generation_id = self.create_linked_task(task_id)
        for status in ("FAILED", "SUCCEEDED"):
            self.query.return_value = {"taskId": int(task_id), "taskStatus": status}
            response = self.client.get("/image-generation/task/" + task_id)
            self.assertEqual(response.status_code, 502)
            self.assertEqual(response.json()["detail"]["code"], "image_invalid_task")
            self.assertEqual(self.generation(generation_id)["creditStatus"], "reserved")
        self.query.return_value = {"taskStatus": "external-unknown"}
        response = self.client.get("/image-generation/task/" + task_id)
        self.assertEqual(response.json(), {"taskId": task_id, "taskStatus": "UNKNOWN"})
        self.finance.balances(5, 0.8)
        self.create.assert_awaited_once()

    def test_success_without_usable_media_charges_once_and_cannot_be_released(self):
        task_id = self.finance.task_id()
        generation_id = self.create_linked_task(task_id)
        self.query.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": []}
        for _ in range(2):
            response = self.client.get("/image-generation/task/" + task_id)
            self.assertEqual(response.status_code, 502)
            self.assertEqual(response.json()["detail"]["code"], "image_results_unavailable")
        self.assertEqual(self.generation(generation_id)["creditStatus"], "charged")
        self.finance.balances(4.2, 0)
        self.create.assert_awaited_once()

    def test_confirmed_failure_releases_once(self):
        task_id = self.finance.task_id()
        generation_id = self.create_linked_task(task_id)
        self.query.return_value = {"taskId": task_id, "taskStatus": "FAILED", "errorMsg": "private"}
        for _ in range(2):
            response = self.client.get("/image-generation/task/" + task_id)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["error"]["code"], "image_generation_failed")
            self.assertNotIn("private", response.text)
        self.assertEqual(self.generation(generation_id)["creditStatus"], "released")
        self.finance.balances(5, 0)
        self.create.assert_awaited_once()

    def test_actual_ownership_and_ambiguous_link_fail_closed(self):
        task_id = self.finance.task_id()
        self.create_linked_task(task_id)
        self.client.app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser("other-owner", {})
        self.assertEqual(self.client.get("/image-generation/task/" + task_id).status_code, 404)
        self.client.app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser(self.finance.uid, {})
        duplicate = base.client.collection("generations").document()
        duplicate.set({"taskId": task_id, "userId": self.finance.uid, "type": "image-generation"})
        self.assertEqual(self.client.get("/image-generation/task/" + task_id).status_code, 404)
        self.finance.balances(5, 0.8)
        self.query.assert_not_awaited()


class ImageWorkTests(unittest.TestCase):
    def setUp(self):
        self.finance = base.EmulatorFinanceTests("test_reserve_sufficient_balance")
        self.finance.setUp()
        self.addCleanup(self.finance.tearDown)
        self.uid = self.finance.uid
        self.task_id = "000" + self.finance.task_id()

    def reserve(self, mode="MANAGED", quantity=4):
        from app.services.image_generation_work import ImageTransferIntent, TransferMode
        return base.credits.reserve_generation_credits(
            self.uid, "same-operation", 0.8, "image-generation", "text-to-image",
            reservation_intent=ImageTransferIntent(quantity, TransferMode(mode)).to_document(),
        )["generationId"]

    def test_concurrent_link_and_replay_share_one_work(self):
        key = self.reserve()
        work = base.client.collection("image_generation_work").document(key)
        self.addCleanup(work.delete)
        results = self.finance.parallel(lambda _: base.credits.attach_generation_task(
            key, self.task_id, image_owner=self.uid,
        ))
        self.assertEqual([result["taskId"] for result in results], [self.task_id] * 2)
        data = work.get().to_dict()
        self.assertEqual(data["phase"], "AWAITING_OBSERVATION")
        self.assertEqual((data["taskId"], data["requestedQuantity"], data["transferMode"]), (self.task_id, 4, "MANAGED"))
        self.assertEqual(data["nextCheckAt"], data["createdAt"])
        self.assertEqual(base.credits.attach_generation_task(key, self.task_id, image_owner=self.uid)["taskId"], self.task_id)
        self.assertEqual(work.get().to_dict(), data)
        for uid, task in (("another", self.task_id), (self.uid, "different-task")):
            with self.assertRaises(ValueError):
                base.credits.attach_generation_task(key, task, image_owner=uid)
        self.finance.balances(5, 0.8)
        with self.assertRaises(ValueError):
            self.reserve(mode="LEGACY")
        with self.assertRaises(ValueError):
            self.reserve(quantity=9)
        base.credits.charge_reserved_generation(key)
        base.credits.charge_reserved_generation(key)
        self.finance.balances(4.2, 0)
        self.assertEqual(work.get().to_dict(), data)
        work.delete()
        with self.assertRaisesRegex(ValueError, "Registro de trabalho incompatível"):
            base.credits.attach_generation_task(key, self.task_id, image_owner=self.uid)
        self.assertFalse(work.get().exists)

    def test_conflicting_work_leaves_task_unbound(self):
        key = self.reserve()
        work = base.client.collection("image_generation_work").document(key)
        generation = base.client.collection("generations").document(key)
        self.addCleanup(work.delete)
        work.set({"taskId": "conflicting"})
        with self.assertRaisesRegex(ValueError, "Registro de trabalho incompatível"):
            base.credits.attach_generation_task(key, self.task_id, image_owner=self.uid)
        self.assertIsNone(generation.get().to_dict()["taskId"])
        self.assertEqual(work.get().to_dict(), {"taskId": "conflicting"})
        work.delete()
        generation.update({"reservationIntent.schemaVersion": 99})
        with self.assertRaisesRegex(ValueError, "Intenção de imagem incompatível"):
            base.credits.attach_generation_task(key, self.task_id, image_owner=self.uid)
        self.assertFalse(work.get().exists)

    def test_commit_interruption_replays_without_resubmission(self):
        from google.api_core.exceptions import ServiceUnavailable

        key = self.reserve()
        work = base.client.collection("image_generation_work").document(key)
        self.addCleanup(work.delete)
        generation = base.client.collection("generations").document(key)
        api = base.client._firestore_api
        commit = api.commit

        for after_commit in (False, True):
            def interrupted(*args, **kwargs):
                if after_commit:
                    commit(*args, **kwargs)
                raise ServiceUnavailable("synthetic ambiguous commit")

            with patch.object(api, "commit", side_effect=interrupted):
                with self.assertRaises(ServiceUnavailable):
                    base.credits.attach_generation_task(key, self.task_id, image_owner=self.uid)
            self.assertEqual(work.get().exists, after_commit)
            self.assertEqual(generation.get().to_dict()["taskId"], self.task_id if after_commit else None)
        self.assertEqual(base.credits.attach_generation_task(key, self.task_id, image_owner=self.uid)["taskId"], self.task_id)
        self.assertTrue(work.get().exists)
        self.finance.balances(5, 0.8)
