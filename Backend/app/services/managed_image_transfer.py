"""Authorized backend observation and transfer origin resolution for managed images."""
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from time import monotonic
from urllib.parse import quote
from uuid import uuid4

from firebase_admin import firestore
from google.api_core.exceptions import Aborted

from app.services import generation_credits
from app.services.deepswap import get
from app.services.firestore_transactions import isolated_transactional
from app.services.image_work_queue import WorkLease, WorkLeaseLost, require_work_lease
from app.services.image_generation_work import COLLECTION, ImageTransferIntent, ImageWorkPhase, TransferMode
from app.services.media_download import MediaDownloadError, MediaOriginPolicy, _origin
from app.services.media_transfer_executor import OriginEvidence, OriginUnavailable, ResolvedOrigin
from app.services.media_transfer_threads import drained_thread
from app.services.media_transfers import (
    MAX_POSITIONS, CaptureKind, CaptureProof, ManifestIntentConflict, ManifestUnavailable, MediaTransferStore,
    ObservedPositionSpec, TransferError, TransferIdentity,
)


_ORIGIN_CONTEXT_SECONDS = 300


class ObservationCode(StrEnum):
    INCOMPATIBLE_WORK = "incompatible_work"
    IDENTITY_MISMATCH = "identity_mismatch"
    TASK_UNAVAILABLE = "task_unavailable"
    INVALID_RESPONSE = "invalid_response"
    FINANCIAL_CONFLICT = "financial_conflict"
    INVALID_RESULTS = "invalid_results"
    MANIFEST_CONFLICT = "manifest_conflict"
    ORIGINAL_UNAVAILABLE = "original_unavailable"
    CONTENTION = "contention"
    INFRASTRUCTURE = "infrastructure"


class ObservationError(Exception):
    def __init__(self, code: ObservationCode):
        self.code = code
        super().__init__(code.value)

    @property
    def retryable(self):
        return self.code in {ObservationCode.TASK_UNAVAILABLE, ObservationCode.CONTENTION, ObservationCode.INFRASTRUCTURE}


@dataclass(frozen=True)
class ManagedImageWork:
    identity: TransferIdentity
    quantity: int
    phase: ImageWorkPhase
    credit_status: str
    observed_status: str | None = None


@dataclass(frozen=True, repr=False)
class _OriginalObservation:
    identity: TransferIdentity
    observation_id: str
    urls: tuple[str, ...]
    expires_at: float


@dataclass(frozen=True)
class ImageObservation:
    status: str
    phase: ImageWorkPhase
    identity: TransferIdentity
    _original: _OriginalObservation | None = field(default=None, repr=False)

    @property
    def has_live_original(self) -> bool:
        return self._original is not None and self._original.expires_at > monotonic()


class ManagedImageTransfers:
    def __init__(self, origin_policy: MediaOriginPolicy):
        self._db = generation_credits.db
        self._store = MediaTransferStore(self._db)
        self._policy = origin_policy

    def _load(self, uid, work_id, transaction=None, *, work_lease=None):
        try:
            generation_credits._identifier(uid)
            generation_credits._identifier(work_id)
        except ValueError:
            raise ObservationError(ObservationCode.IDENTITY_MISMATCH) from None
        work_ref = self._db.collection(COLLECTION).document(work_id)
        generation_ref = self._db.collection(generation_credits.GENERATIONS_COLLECTION).document(work_id)
        generation = generation_ref.get(transaction=transaction).to_dict()
        if not generation or generation.get("userId") != uid:
            raise ObservationError(ObservationCode.IDENTITY_MISMATCH)
        snapshot = work_ref.get(transaction=transaction)
        if work_lease is not None:
            require_work_lease(snapshot, work_lease)
        work = snapshot.to_dict()
        try:
            intent = ImageTransferIntent.from_generation(generation)
            if not work or intent is None or intent.modality is not TransferMode.MANAGED:
                raise ValueError
            task = generation_credits._identifier(generation.get("taskId"))
            if task in (".", ".."):
                raise ValueError
            identity = TransferIdentity(uid, "image-generation", work_id, task)
            identity.key
            expected = {
                "schemaVersion": 1, "workId": work_id, "userId": uid, "generationId": work_id,
                "taskId": task, "type": identity.kind, "intentField": "reservationIntent",
                "contractVersion": 1, "requestedQuantity": intent.requested_quantity,
                "transferMode": intent.modality.value,
            }
            if (generation.get("generationId") != work_id or generation.get("type") != identity.kind
                    or any(type(work.get(k)) is not type(v) or work[k] != v for k, v in expected.items())):
                raise ValueError
            credit_status = generation["creditStatus"]
            if credit_status not in ("reserved", "charged", "released"):
                raise ValueError
            return ManagedImageWork(
                identity, intent.requested_quantity, ImageWorkPhase(work["phase"]), credit_status,
                work.get("observedStatus"),
            )
        except (KeyError, ValueError, TypeError):
            raise ObservationError(ObservationCode.INCOMPATIBLE_WORK) from None

    def locate(self, uid: str, work_id: str) -> ManagedImageWork:
        try:
            return self._load(uid, work_id)
        except ObservationError:
            raise
        except Exception:
            raise ObservationError(ObservationCode.INFRASTRUCTURE) from None

    def _advance(self, work, phase, *, charge=None, work_lease=None, observed_status=None):
        identity = work.identity

        @isolated_transactional
        def update(transaction):
            current = self._load(identity.uid, identity.binding_id, transaction, work_lease=work_lease)
            if current.identity != identity or current.quantity != work.quantity:
                raise ObservationError(ObservationCode.IDENTITY_MISMATCH)
            state = current.credit_status
            if charge is not None and state == "reserved":
                state = generation_credits.finalize_generation_in_transaction(
                    transaction, identity.binding_id, charge,
                )["creditStatus"]
            compatible = charge is None or state == ("charged" if charge else "released")
            target = phase if compatible else ImageWorkPhase.CONFLICT
            if current.phase in {ImageWorkPhase.MANIFEST_ESTABLISHED, ImageWorkPhase.GENERATION_FAILED}:
                target = current.phase
            elif charge is None and phase is ImageWorkPhase.GENERATING and state != "reserved":
                target = current.phase
            elif phase is ImageWorkPhase.MANIFEST_ESTABLISHED and state != "charged":
                raise ObservationError(ObservationCode.FINANCIAL_CONFLICT)
            updates = {}
            if current.phase is not target:
                updates["phase"] = target.value
            # Record only the allowlisted, authorized observation. Queue recovery
            # phases and conflicting financial evidence cannot overwrite it.
            if (observed_status is not None and observed_status != current.observed_status and compatible
                    and (charge is not None or state == "reserved")):
                updates["observedStatus"] = observed_status
            if updates:
                ref = self._db.collection(COLLECTION).document(identity.binding_id)
                transaction.update(ref, {**updates, "updatedAt": firestore.SERVER_TIMESTAMP})
            return target, compatible

        try:
            phase, compatible = update(self._db.transaction())
        except (ObservationError, WorkLeaseLost):
            raise
        except Exception as error:
            # A missing acknowledgement can hide a committed financial decision.
            current = (self.locate(identity.uid, identity.binding_id) if work_lease is None
                       else self._load(identity.uid, identity.binding_id, work_lease=work_lease))
            if current.identity != identity or current.quantity != work.quantity:
                raise ObservationError(ObservationCode.IDENTITY_MISMATCH) from None
            expected_credit = "charged" if charge else "released"
            if charge is not None and current.credit_status not in ("reserved", expected_credit):
                raise ObservationError(ObservationCode.FINANCIAL_CONFLICT) from None
            if (current.phase is phase and (charge is None or current.credit_status == expected_credit)
                    and (observed_status is None or observed_status == current.observed_status)):
                return phase
            contention = isinstance(error, Aborted) or isinstance(error.__cause__, Aborted)
            code = ObservationCode.CONTENTION if contention else ObservationCode.INFRASTRUCTURE
            raise ObservationError(code) from None
        if not compatible:
            raise ObservationError(ObservationCode.FINANCIAL_CONFLICT)
        return phase

    async def _task(self, identity):
        try:
            result = await get(f"/openapi/v1/tasks/{quote(identity.task_id, safe='')}", log_response=False)
        except Exception:
            raise ObservationError(ObservationCode.TASK_UNAVAILABLE) from None
        if not isinstance(result, dict):
            raise ObservationError(ObservationCode.INVALID_RESPONSE)
        if "taskId" in result:
            returned = result["taskId"]
            if type(returned) not in (str, int) or str(returned) != identity.task_id:
                raise ObservationError(ObservationCode.IDENTITY_MISMATCH)
        status = result.get("taskStatus")
        if status not in ("PENDING", "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN"):
            status = "UNKNOWN"
        return status, result.get("imageUrls")

    def _urls(self, urls):
        if not isinstance(urls, list) or not 0 < len(urls) <= MAX_POSITIONS:
            raise ObservationError(ObservationCode.INVALID_RESULTS)
        try:
            for url in urls:
                if not isinstance(url, str) or len(url) > 8192:
                    raise ValueError
                _origin(url, self._policy)
        except (ValueError, MediaDownloadError):
            raise ObservationError(ObservationCode.INVALID_RESULTS) from None
        return tuple(urls)

    def _manifest(self, work):
        try:
            manifest = self._store.get(work.identity)
        except TransferError:
            raise ObservationError(ObservationCode.MANIFEST_CONFLICT) from None
        except Exception:
            raise ObservationError(ObservationCode.INFRASTRUCTURE) from None
        if manifest is not None and work.credit_status != "charged":
            current = self.locate(work.identity.uid, work.identity.binding_id)
            if current.identity != work.identity or current.credit_status != "charged":
                raise ObservationError(ObservationCode.FINANCIAL_CONFLICT)
        if manifest is not None:
            try:
                intent, positions = manifest["intent"], manifest["positions"]
                if (manifest["schema_version"] != 2 or manifest["verified_quantity"] != work.quantity
                        or not 0 < len(intent) == len(positions) == manifest["total"] <= MAX_POSITIONS
                        or len({item["observation_id"] for item in intent}) != 1
                        or any(
                            type(source["position"]) is not int or source["position"] != index
                            or source["source_digest"] is not None or source["media_type"] != "image"
                            or any(position.get(key) != value for key, value in source.items())
                            for index, (source, position) in enumerate(zip(intent, positions))
                        )):
                    raise ValueError
            except (KeyError, TypeError, ValueError, AttributeError):
                raise ObservationError(ObservationCode.MANIFEST_CONFLICT) from None
        return manifest

    async def observe(self, uid: str, work_id: str, *, work_lease: WorkLease | None = None) -> ImageObservation:
        work = await drained_thread(self.locate, uid, work_id)
        identity = work.identity
        advance = partial(self._advance, work, work_lease=work_lease)
        guard = None
        if work_lease is not None:
            if (work_lease.uid, work_lease.work_id) != (uid, work_id):
                raise WorkLeaseLost("work lease does not match observation")

            def guard(transaction=None):
                current = self._load(uid, work_id, transaction, work_lease=work_lease)
                if current.identity != identity or current.quantity != work.quantity:
                    raise ObservationError(ObservationCode.IDENTITY_MISMATCH)
                if transaction is not None and current.credit_status != "charged":
                    raise ObservationError(ObservationCode.FINANCIAL_CONFLICT)

            await drained_thread(guard)
        if await drained_thread(self._manifest, work):
            phase = await drained_thread(advance, ImageWorkPhase.MANIFEST_ESTABLISHED)
            return ImageObservation("SUCCEEDED", phase, identity)
        try:
            status, urls = await self._task(identity)
        except ObservationError as error:
            if error.retryable:
                await drained_thread(advance, ImageWorkPhase.RETRYABLE)
            raise
        if status == "FAILED":
            phase = await drained_thread(advance, ImageWorkPhase.GENERATION_FAILED, charge=False, observed_status=status)
            return ImageObservation(status, phase, identity)
        if status != "SUCCEEDED":
            phase = await drained_thread(advance, ImageWorkPhase.GENERATING, observed_status=status)
            return ImageObservation(status, phase, identity)
        await drained_thread(advance, ImageWorkPhase.AWAITING_MANIFEST, charge=True, observed_status=status)
        try:
            urls = self._urls(urls)
        except ObservationError:
            await drained_thread(advance, ImageWorkPhase.RESULTS_UNAVAILABLE)
            raise
        observation = uuid4().hex + uuid4().hex
        intent = [ObservedPositionSpec(observation, "image")] * len(urls)
        original = None
        try:
            create_options = {"verified_quantity": work.quantity}
            if guard is not None:
                create_options["guard"] = guard
            manifest = await drained_thread(self._store.create_or_get, identity, intent, **create_options)
        except ManifestIntentConflict:
            current = await drained_thread(self.locate, uid, work_id)
            manifest = await drained_thread(self._manifest, current)
            if manifest is None:
                raise ObservationError(ObservationCode.CONTENTION) from None
        except TransferError:
            raise ObservationError(ObservationCode.MANIFEST_CONFLICT) from None
        except (WorkLeaseLost, ObservationError):
            raise
        except Exception as error:
            current = await drained_thread(self.locate, uid, work_id)
            manifest = await drained_thread(self._manifest, current)
            if manifest is None:
                await drained_thread(advance, ImageWorkPhase.RETRYABLE)
                code = ObservationCode.CONTENTION if isinstance(error, (Aborted, ManifestUnavailable)) else ObservationCode.INFRASTRUCTURE
                raise ObservationError(code) from None
        if len(manifest["intent"]) == len(urls) and all(
            item.get("observation_id") == observation for item in manifest["intent"]
        ):
            original = _OriginalObservation(identity, observation, urls, monotonic() + _ORIGIN_CONTEXT_SECONDS)
        phase = await drained_thread(advance, ImageWorkPhase.MANIFEST_ESTABLISHED)
        return ImageObservation(status, phase, identity, original)

    def resolver(self, observation: ImageObservation):
        """Bind a future executor to this invocation's identity and ephemeral context."""
        renewed_urls = None
        renewal_expires = 0.0

        async def resolve(identity: TransferIdentity, index: int) -> ResolvedOrigin | None:
            nonlocal renewed_urls, renewal_expires
            if identity != observation.identity:
                return None
            try:
                work = await drained_thread(self.locate, identity.uid, identity.binding_id)
                if work.identity != identity:
                    return None
                manifest = await drained_thread(self._manifest, work)
                if not manifest or type(index) is not int or not 0 <= index < len(manifest["positions"]):
                    return None
                item = manifest["positions"][index]
                if item["state"] != "PROCESSING":
                    return None
                evidence = tuple(OriginEvidence(p["position"], p["source_digest"]) for p in manifest["intent"])
                original = observation._original
                if (original and original.identity == identity and original.expires_at > monotonic()
                        and len(original.urls) == len(evidence)
                        and all(p.get("observation_id") == original.observation_id for p in manifest["intent"])):
                    return ResolvedOrigin(original.urls[index], evidence,
                                          CaptureProof(CaptureKind.ORIGINAL, original.observation_id))
                if self._store.content_identity(item) is None:
                    raise ObservationError(ObservationCode.ORIGINAL_UNAVAILABLE)
                if renewed_urls is None or renewal_expires <= monotonic():
                    status, raw_urls = await self._task(identity)
                    if status != "SUCCEEDED":
                        return None
                    urls = self._urls(raw_urls)
                    if len(urls) != len(evidence):
                        return None
                    if original and any(
                        url in original.urls and original.urls[i] != url for i, url in enumerate(urls)
                    ):
                        return None
                    renewed_urls, renewal_expires = urls, monotonic() + _ORIGIN_CONTEXT_SECONDS
                return ResolvedOrigin(renewed_urls[index], evidence, CaptureProof(CaptureKind.RENEWED))
            except ObservationError as error:
                if error.retryable:
                    raise OriginUnavailable(error.code.value) from None
                return None
        return resolve
