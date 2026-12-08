"""Private, versioned intent for standalone image generation."""

from dataclasses import dataclass
from enum import StrEnum

COLLECTION = "image_generation_work"


class TransferMode(StrEnum):
    LEGACY = "LEGACY"
    MANAGED = "MANAGED"


@dataclass(frozen=True)
class ImageTransferIntent:
    requested_quantity: int
    modality: TransferMode = TransferMode.LEGACY

    def __post_init__(self):
        if type(self.requested_quantity) is not int or self.requested_quantity not in (1, 4, 9):
            raise ValueError("Quantidade de imagens inválida.")
        if not isinstance(self.modality, TransferMode):
            raise ValueError("Modalidade de transferência inválida.")

    def to_document(self):
        return {
            "schemaVersion": 1,
            "contractVersion": 1,
            "requestedQuantity": self.requested_quantity,
            "transferMode": self.modality.value,
        }

    @classmethod
    def from_generation(cls, generation):
        if "reservationIntent" not in generation:
            return None
        raw = generation["reservationIntent"]
        if (not isinstance(raw, dict) or type(raw.get("schemaVersion")) is not int
                or raw["schemaVersion"] != 1 or type(raw.get("contractVersion")) is not int
                or raw["contractVersion"] != 1):
            raise ValueError("Intenção de imagem incompatível.")
        try:
            return cls(raw["requestedQuantity"], TransferMode(raw["transferMode"]))
        except (KeyError, TypeError, ValueError):
            raise ValueError("Intenção de imagem incompatível.") from None


class ImageWorkPhase(StrEnum):
    AWAITING_OBSERVATION = "AWAITING_OBSERVATION"
    GENERATING = "GENERATING"
    AWAITING_MANIFEST = "AWAITING_MANIFEST"
    MANIFEST_ESTABLISHED = "MANIFEST_ESTABLISHED"
    GENERATION_FAILED = "GENERATION_FAILED"
    CONFLICT = "CONFLICT"
    RETRYABLE = "RETRYABLE"
    RESULTS_UNAVAILABLE = "RESULTS_UNAVAILABLE"
