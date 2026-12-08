"""Offline route checks for video submission with synthetic provider data."""
import unittest
from unittest.mock import AsyncMock, call, patch

import httpx
from google.api_core.exceptions import Aborted, ServiceUnavailable

import test_video_task_authorization as fixtures

routes = fixtures.routes
PRIVATE = "private-prompt https://media.invalid/?token=private-key"


class VideoCreationContractTests(unittest.TestCase):
    def setUp(self):
        fixtures.VideoTaskAuthorizationTests.setUp(self)
        self.prepare_mock = self.start_patch("prepare_video_reference", return_value="signed-frame")
        self.start_patch("create_text_to_video_task", new=self.create)
        self.start_patch("create_image_to_video_task", new=self.create)

    def start_patch(self, name, **kwargs):
        patcher = patch.object(routes, name, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def post(self, mode, **overrides):
        payload = {"prompt": "fixture", "duration": 5}
        if mode == "image-to-video":
            payload["image_url"] = "private-object-reference"
        elif mode == "extend":
            payload["source_task_id"] = "123"
        payload.update(overrides)
        return self.http.post("/video-generation/" + mode, json=payload)

    def test_three_routes_only_return_the_linked_id_and_preserve_representation(self):
        for mode in ("text-to-video", "image-to-video", "extend"):
            for duration, identifier in ((5, 987654321012345678), (10, "000987654321012345678"), (15, "new-task")):
                with self.subTest(mode=mode, duration=duration):
                    self.create.reset_mock()
                    self.attach.reset_mock()
                    self.prepare_mock.reset_mock()
                    self.create.return_value = {"taskId": identifier, "taskStatus": "RUNNING",
                                                "metadata": {"token": PRIVATE}, "videoUrl": PRIVATE}
                    result = self.post(mode, duration=duration)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json(), {"taskId": str(identifier)})
                    self.attach.assert_called_once_with("new-generation", str(identifier))
                    self.assertAlmostEqual(self.reserve.call_args.args[2], duration / 5 * 1.2)
                    if mode == "image-to-video":
                        self.prepare_mock.assert_called_once_with("alice", "private-object-reference",
                                                                  bounded_dimensions=True)
                        self.create.assert_awaited_once_with("signed-frame", "fixture", duration)
                    elif mode == "extend":
                        self.create.assert_awaited_once_with("123", "fixture", duration)
                    else:
                        self.create.assert_awaited_once_with("fixture", duration)
        self.charge.assert_not_called()
        self.release.assert_not_called()

    def test_validation_sanitizes_only_active_post_routes(self):
        for mode, body in [
            ("text-to-video", {"prompt": PRIVATE * 100, PRIVATE: PRIVATE}),
            ("image-to-video", {"image_url": {"key": PRIVATE}, "duration": PRIVATE}),
            ("extend", {"source_task_id": PRIVATE}),
        ]:
            result = self.post(mode, **body)
            self.assertEqual(result.status_code, 422)
            self.assertNotIn("private-prompt", result.text)
            self.assertNotIn("private-key", result.text)
            for issue in result.json()["detail"]:
                self.assertEqual(set(issue), {"loc", "msg", "type"})
        self.assertEqual(self.post("reference-to-video", reference_url="legacy").status_code, 410)
        self.reserve.assert_not_called()
        self.create.assert_not_awaited()

    def test_insufficient_balance_and_unexpected_value_error_are_controlled(self):
        self.reserve.side_effect = [ValueError("Créditos insuficientes."), ValueError(PRIVATE)]
        result = self.post("text-to-video")
        self.assertEqual(result.status_code, 402)
        self.assertEqual(result.json(), {"detail": "Créditos insuficientes."})
        result = self.post("text-to-video")
        self.assertEqual(result.status_code, 400)
        self.assertNotIn(PRIVATE, result.text)
        self.create.assert_not_awaited()

    def test_invalid_id_keeps_the_existing_release_policy(self):
        for identifier in (None, True, 1.25, " ", "invalid/path"):
            self.create.reset_mock()
            self.release.reset_mock()
            self.create.return_value = {"taskId": identifier, "secret": PRIVATE}
            result = self.post("image-to-video")
            self.assertEqual(result.status_code, 502)
            self.assertEqual(result.json()["detail"]["code"], "video_invalid_creation_response")
            self.assertNotIn(PRIVATE, result.text)
            self.release.assert_called_once_with("new-generation")
            self.create.assert_awaited_once()
        self.attach.assert_not_called()
        self.charge.assert_not_called()

    def test_binding_retry_never_repeats_submission_or_releases_reservation(self):
        self.create.return_value = {"taskId": "000123456789012345678"}
        expected = [call("new-generation", "000123456789012345678")] * 2
        for mode, error_status in [("text-to-video", 502), ("image-to-video", 502), ("extend", 503)]:
            for outcome in (None, ServiceUnavailable(PRIVATE)):
                with self.subTest(mode=mode, failure=outcome is not None):
                    self.create.reset_mock()
                    self.attach.reset_mock()
                    self.attach.side_effect = [Aborted(PRIVATE), outcome]
                    result = self.post(mode)
                    self.attach.assert_has_calls(expected)
                    self.assertEqual(self.attach.call_count, 2)
                    self.create.assert_awaited_once()
                    if outcome is None:
                        self.assertEqual(result.status_code, 200)
                        self.assertEqual(result.json(), {"taskId": "000123456789012345678"})
                    else:
                        self.assertEqual(result.status_code, error_status)
                        self.assertEqual(result.json()["detail"]["code"], "video_task_link_unconfirmed")
                        self.assertNotIn(PRIVATE, result.text)
        self.release.assert_not_called()
        self.charge.assert_not_called()

    def test_release_inconclusive_preserves_creation_statuses(self):
        for mode in ("text-to-video", "image-to-video"):
            self.create.reset_mock()
            self.release.reset_mock()
            response = httpx.Response(400, request=httpx.Request("POST", "https://media.invalid"))
            self.create.side_effect = httpx.HTTPStatusError(PRIVATE, request=response.request, response=response)
            self.release.side_effect = RuntimeError(PRIVATE)
            result = self.post(mode)
            self.assertEqual(result.status_code, 502)
            self.assertEqual(result.json()["detail"]["code"], "video_release_unconfirmed")
            self.assertNotIn(PRIVATE, result.text)
            self.create.assert_awaited_once()
            self.release.assert_called_once()
        self.attach.assert_not_called()
