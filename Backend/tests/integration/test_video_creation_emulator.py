"""Video submission contracts using loopback Firestore and a fake provider."""
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_face_swap_emulator as base

fake_provider = types.ModuleType("app.services.deepswap")
for name in ("create_image_to_video_task", "create_text_to_video_task",
             "create_video_extend_task", "get_video_task"):
    setattr(fake_provider, name, AsyncMock())
with patch.dict(base.sys.modules, {"app.services.deepswap": fake_provider}):
    from app.routes import video_generation as routes


class VideoCreationFinanceTests(unittest.TestCase):
    def setUp(self):
        self.finance = base.EmulatorFinanceTests("test_reserve_sufficient_balance")
        self.finance.setUp()
        self.addCleanup(self.finance.tearDown)
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[routes.get_current_user] = lambda: routes.AuthenticatedUser(self.finance.uid, {})
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.text = AsyncMock()
        self.extend = AsyncMock()
        self.query = AsyncMock()
        for name, mock in (("create_text_to_video_task", self.text),
                           ("create_video_extend_task", self.extend), ("get_video_task", self.query)):
            patcher = patch.object(routes, name, mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def assert_balances(self, credits, reserved):
        user = self.finance.user.get().to_dict()
        # Credit arithmetic uses floats; ignore representation noise only.
        self.assertAlmostEqual(user["credits"], credits, places=12)
        self.assertAlmostEqual(user["reservedCredits"], reserved, places=12)

    def create_source(self, task_id):
        self.text.return_value = {"taskId": int(task_id), "private": "external fixture"}
        result = self.client.post("/video-generation/text-to-video", json={"prompt": "fixture", "duration": 5})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"taskId": task_id})

    def post_extension(self, task_id):
        return self.client.post("/video-generation/extend", json={
            "source_task_id": task_id, "prompt": "fixture", "duration": 10,
        })

    def test_extension_links_new_task_and_query_charges_it_once(self):
        source, extension = "987654321012345678", "987654321012345679"
        self.create_source(source)
        self.extend.return_value = {"taskId": int(extension), "videoUrl": "external fixture"}
        result = self.post_extension(source)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"taskId": extension})
        self.extend.assert_awaited_once_with(source, "fixture", 10)
        original = base.credits.get_generation_by_task_for_user(source, self.finance.uid)
        created = base.credits.get_generation_by_task_for_user(extension, self.finance.uid)
        self.assertNotEqual(original["generationId"], created["generationId"])
        self.assert_balances(5, 3.6)
        result = {"taskId": extension, "taskStatus": "SUCCEEDED", "videoUrl": "https://media.invalid/legacy-result"}
        self.query.return_value = {**result, "coverUrl": "https://media.invalid/cover", "diagnostics": "private"}
        for _ in range(2):
            response = self.client.get("/video-generation/task/" + extension)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), result)
        self.assert_balances(2.6, 1.2)
        self.extend.assert_awaited_once()

    def test_ambiguous_extension_preserves_both_reservations_without_retry(self):
        source = "987654321012345678"
        self.create_source(source)
        self.extend.side_effect = httpx.ReadTimeout("private-provider-diagnostic")
        result = self.post_extension(source)
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["detail"]["code"], "video_creation_unconfirmed")
        self.assertNotIn("private-provider-diagnostic", result.text)
        self.assert_balances(5, 3.6)
        self.extend.assert_awaited_once()
        self.query.assert_not_awaited()

    def test_query_guards_identity_and_keeps_terminal_credits_when_media_is_missing(self):
        task = "987654321012345678"
        self.create_source(task)
        route = "/video-generation/task/" + task
        for status in ("FAILED", "SUCCEEDED"):
            self.query.return_value = {"taskId": "000" + task, "taskStatus": status}
            result = self.client.get(route)
            self.assertEqual(result.status_code, 502)
            self.assertEqual(result.json()["detail"]["code"], "video_invalid_task")
            self.assert_balances(5, 1.2)
        self.query.return_value = {"taskStatus": "SUCCEEDED"}
        for _ in range(2):
            result = self.client.get(route)
            self.assertEqual(result.status_code, 502)
            self.assertEqual(result.json()["detail"]["code"], "video_results_unavailable")
            self.assert_balances(3.8, 0)
        self.query.return_value = {"taskStatus": "FAILED", "errorMsg": "private"}
        result = self.client.get(route)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["taskStatus"], "FAILED")
        self.assertEqual(result.json()["error"]["code"], "video_generation_failed")
        self.assert_balances(3.8, 0)
        self.text.assert_awaited_once()
        self.extend.assert_not_awaited()

    def test_failed_legacy_observation_releases_once_without_a_new_submission(self):
        task = "987654321012345678"
        self.create_source(task)
        self.query.return_value = {"taskStatus": "FAILED", "errorMsg": "private"}
        for _ in range(2):
            result = self.client.get("/video-generation/task/" + task)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json(), {"taskId": task, "taskStatus": "FAILED", "error": {
                "code": "video_generation_failed", "message": "A geração do vídeo falhou.",
            }})
            self.assert_balances(5, 0)
        self.text.assert_awaited_once()
        self.extend.assert_not_awaited()
