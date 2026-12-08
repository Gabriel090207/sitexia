import unittest

from app.services.media_transfers import (
    CaptureKind, CaptureProof, MediaTransferStore, ObservedPositionSpec,
    PositionSpec, Publication, TransferError, TransferIdentity, _aggregate, _intent,
)


class MediaTransferContractTests(unittest.TestCase):
    def test_capture_proofs_are_distinct_from_content_and_legacy_digests(self):
        observation, evidence = "a" * 64, "b" * 64
        item = _intent(self.identity, [ObservedPositionSpec(observation, "image", evidence)], None)[0]
        self.assertTrue(MediaTransferStore.capture_authorized(item, CaptureProof(CaptureKind.ORIGINAL, observation)))
        self.assertTrue(MediaTransferStore.capture_authorized(
            item, CaptureProof(CaptureKind.EXTERNAL, external_digest=evidence),
        ))
        self.assertFalse(MediaTransferStore.capture_authorized(item, CaptureProof(CaptureKind.RENEWED, observation)))
        legacy = {"source_digest": evidence, "publication_candidate": {"sha256": "c" * 64, "size_bytes": 3}}
        self.assertFalse(MediaTransferStore.capture_authorized(
            legacy, CaptureProof(CaptureKind.EXTERNAL, external_digest=evidence),
        ))
        self.assertEqual(MediaTransferStore.content_identity(legacy), ("c" * 64, 3))
        self.assertIsNone(MediaTransferStore.content_identity(item))

    identity = TransferIdentity("owner", "image-generation", "generations/internal", "task/é")

    def test_key_preserves_identity_boundaries(self):
        self.assertRegex(self.identity.key, r"^[a-f0-9]{64}$")
        self.assertEqual(self.identity.key, TransferIdentity(**vars(self.identity)).key)
        for field, value in {
            "uid": "another", "kind": "video-generation", "binding_id": "other", "task_id": "task/e",
        }.items():
            self.assertNotEqual(self.identity.key, TransferIdentity(**(vars(self.identity) | {field: value})).key)
        with self.assertRaises(TransferError):
            TransferIdentity("../owner", "image-generation", "binding", "task").key

    def test_order_multiplicity_and_montage(self):
        for quantity, count, montage in ((1, 1, False), (4, 4, False), (4, 5, True),
                                          (9, 10, True), (None, 5, False), (None, 10, False)):
            positions = _intent(self.identity, [PositionSpec("a" * 64, "image")] * count, quantity)
            self.assertEqual([item["position"] for item in positions], list(range(count)))
            self.assertEqual([item["source_digest"] for item in positions], ["a" * 64] * count)
            self.assertEqual([item["position"] for item in positions if item["role"] == "montage"],
                             [0] if montage else [])

    def test_invalid_intent_and_publication(self):
        for spec, quantity in ((PositionSpec("https://private.invalid", "image"), 1),
                               (PositionSpec("a" * 64, "video"), 1),
                               (PositionSpec("a" * 64, "image"), True)):
            with self.assertRaises(TransferError):
                _intent(self.identity, [spec], quantity)
        for path, size in (("users/other/images/asset", 1), ("users/owner/images/../asset", 1),
                           ("users/owner/images/asset?token=secret", 1), ("users/owner/images/asset", 0)):
            with self.assertRaisesRegex(TransferError, "^invalid publication proof$"):
                Publication(path, "1", "a" * 64, "image/png", size, "doc").validate(
                    self.identity, {"media_type": "image"})

    def test_aggregate_ignores_tombstones_and_distinguishes_partial(self):
        for states, expected in (
            (["REMOVED"], "REMOVED"), (["READY", "REMOVED"], "READY"),
            (["READY", "UNAVAILABLE"], "PARTIAL"), (["PROCESSING", "PENDING"], "PROCESSING"),
            (["UNAVAILABLE", "RETRYABLE"], "QUEUED"), (["REMOVED", "UNAVAILABLE"], "UNAVAILABLE"),
        ):
            self.assertEqual(_aggregate([{"state": state} for state in states]), expected)
