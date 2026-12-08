import unittest

from app.services.image_generation_work import ImageTransferIntent, TransferMode


class ImageTransferIntentTests(unittest.TestCase):
    def test_legacy_and_known_modes(self):
        self.assertIsNone(ImageTransferIntent.from_generation({"cost": 0.8}))
        for quantity in (1, 4, 9):
            for mode in TransferMode:
                intent = ImageTransferIntent(quantity, mode)
                self.assertEqual(ImageTransferIntent.from_generation({"reservationIntent": intent.to_document()}), intent)

    def test_malformed_intent_never_falls_back(self):
        original = ImageTransferIntent(4).to_document()
        for raw in (None, {}, {**original, "requestedQuantity": True},
                    {**original, "requestedQuantity": 2}, {**original, "transferMode": "UNKNOWN"},
                    {**original, "contractVersion": 2}, {**original, "schemaVersion": True}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                ImageTransferIntent.from_generation({"reservationIntent": raw})
