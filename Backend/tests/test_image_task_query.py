"""Public image-task contracts and the identity gate, with no external I/O."""
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import test_image_creation_errors as creation

routes = creation.routes
TASK_ID = "987654321012345678"
PRIVATE = "private trace https://provider.invalid/?token=secret"


class ImageTaskQueryTests(unittest.TestCase):
    def setUp(self):
        creation.ImageCreationErrorTests.setUp(self)
        self.lookup = self.start_patch("get_generation_by_task_for_user",
                                       return_value={"generationId": "image-operation", "type": "image-generation"})
        self.query = self.start_patch("get_task", new_callable=AsyncMock)

    def start_patch(self, name, **kwargs):
        patcher = patch.object(routes, name, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def get(self, task_id=TASK_ID):
        return self.client.get("/image-generation/task/" + task_id)

    def assert_no_finalization(self):
        self.charge.assert_not_called()
        self.release.assert_not_called()
        self.reserve.assert_not_called()
        self.create.assert_not_awaited()

    def test_no_credentials_stop_before_lookup(self):
        self.client.app.dependency_overrides.clear()
        self.assertEqual(self.get().status_code, 401)
        self.lookup.assert_not_called()
        self.query.assert_not_awaited()
        self.assert_no_finalization()

    def test_unowned_ambiguous_missing_or_wrong_type_stop_before_provider(self):
        cases = (
            ValueError(PRIVATE),  # Unowned and ambiguous links are intentionally indistinguishable.
            None,
            {"generationId": "other", "type": "video-generation"},
        )
        for value in cases:
            with self.subTest(value_type=type(value).__name__):
                self.lookup.side_effect = [value]
                response = self.get()
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json(), {"detail": "Geração não encontrada."})
                self.lookup.assert_called_with(TASK_ID, "alice", include_image_intent=True)
        self.query.assert_not_awaited()
        self.assert_no_finalization()

    def test_nonterminal_and_unknown_states_project_only_id_and_status(self):
        for upstream, status in [("PENDING", "PENDING"), ("RUNNING", "RUNNING"), ("UNKNOWN", "UNKNOWN"),
                                 ("external-state", "UNKNOWN"), (None, "UNKNOWN"), ([], "UNKNOWN")]:
            with self.subTest(upstream=upstream):
                self.query.return_value = {"taskId": int(TASK_ID), "taskStatus": upstream,
                                           "errorMsg": PRIVATE, "metadata": {"url": PRIVATE}}
                response = self.get()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"taskId": TASK_ID, "taskStatus": status})
        self.assert_no_finalization()

    def test_invalid_or_divergent_identity_blocks_both_terminal_transitions(self):
        requested = "000" + TASK_ID
        for value in (TASK_ID, int(TASK_ID), None, True, 1.25, [], " ", requested + "/"):
            for status in ("SUCCEEDED", "FAILED"):
                with self.subTest(value=value, status=status):
                    self.query.return_value = {"taskId": value, "taskStatus": status, "errorMsg": PRIVATE}
                    response = self.get(requested)
                    self.assertEqual(response.status_code, 502)
                    self.assertEqual(response.json()["detail"]["code"], "image_invalid_task")
                    self.assertNotIn(PRIVATE, response.text)
        self.assert_no_finalization()

    def test_success_preserves_order_multiplicity_and_legacy_identity(self):
        task_id = "000" + TASK_ID
        for quantity in (1, 4, 9):
            urls = ["https://media.invalid/montage"] if quantity > 1 else []
            urls += ["https://media.invalid/a", "https://media.invalid/a"][:quantity]
            urls += [f"https://media.invalid/{i}" for i in range(2, quantity)]
            for identity in ({}, {"taskId": task_id}):
                with self.subTest(quantity=quantity, identity=identity):
                    self.charge.reset_mock()
                    self.query.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": urls, "model": PRIVATE,
                                               "errorMsg": PRIVATE, **identity}
                    response = self.get(task_id)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"taskId": task_id, "taskStatus": "SUCCEEDED",
                                                       "imageUrls": urls})
                    self.charge.assert_called_once_with("image-operation")
                    self.query.assert_awaited_with(task_id)
        self.release.assert_not_called()
        self.create.assert_not_awaited()

    def test_failed_state_only_exposes_known_controlled_diagnostics(self):
        for diagnostic, code, message in (
            ("NO FACE DETECTED IN THE INPUT IMAGE: " + PRIVATE, "image_no_face_detected",
             "Nenhum rosto foi detectado na imagem enviada."),
            (PRIVATE, "image_generation_failed", "Não foi possível concluir a geração de imagens."),
            ({"message": PRIVATE}, "image_generation_failed", "Não foi possível concluir a geração de imagens."),
        ):
            self.release.reset_mock()
            self.query.return_value = {"taskStatus": "FAILED", "errorMsg": diagnostic, "imageUrls": [PRIVATE]}
            response = self.get()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"taskId": TASK_ID, "taskStatus": "FAILED",
                                               "error": {"code": code, "message": message}})
            self.release.assert_called_once_with("image-operation")
        self.charge.assert_not_called()

    def test_success_with_unusable_media_is_still_finalized_as_success(self):
        for data, code in [
            ({}, "image_results_unavailable"),
            ({"imageUrls": []}, "image_results_unavailable"),
            ({"imageUrls": PRIVATE}, "image_results_unavailable"),
            ({"imageUrls": ["https://media.invalid/valid", {"url": PRIVATE}]}, "image_result_url_invalid"),
        ]:
            self.charge.reset_mock()
            self.query.return_value = {"taskStatus": "SUCCEEDED", **data}
            response = self.get()
            self.assertEqual(response.status_code, 502)
            self.assertEqual(response.json()["detail"]["code"], code)
            self.assertNotIn(PRIVATE, response.text)
            self.charge.assert_called_once_with("image-operation")
        self.release.assert_not_called()

    def test_unavailable_queries_and_malformed_payload_do_not_finalize(self):
        self.query.side_effect = [httpx.ReadTimeout(PRIVATE), RuntimeError(PRIVATE), None]
        for http_status, code in [(500, "image_task_unavailable"), (500, "image_task_unavailable"),
                                  (502, "image_invalid_task")]:
            response = self.get()
            self.assertEqual(response.status_code, http_status)
            self.assertEqual(response.json()["detail"]["code"], code)
            self.assertNotIn(PRIVATE, response.text)
        self.assert_no_finalization()

    def test_unconfirmed_finalization_is_distinct_from_task_failure(self):
        self.query.return_value = {"taskStatus": "SUCCEEDED", "imageUrls": ["https://media.invalid/valid"]}
        self.charge.side_effect = RuntimeError(PRIVATE)
        response = self.get()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["detail"]["code"], "image_financial_finalization_unconfirmed")
        self.assertNotIn(PRIVATE, response.text)
        self.release.assert_not_called()
        self.create.assert_not_awaited()

    def test_managed_and_malformed_intents_stop_before_provider(self):
        for intent, code in (
            ({"schemaVersion": 1, "contractVersion": 1, "requestedQuantity": 4, "transferMode": "MANAGED"},
             "image_task_managed"),
            ({"transferMode": "UNKNOWN"}, "image_task_incompatible"),
        ):
            self.lookup.return_value["reservationIntent"] = intent
            response = self.get()
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"]["code"], code)
            self.assertNotIn("imageUrls", response.json())
        self.query.assert_not_awaited()
        self.assert_no_finalization()
