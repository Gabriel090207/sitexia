"""Read-only, owner-scoped projection of managed image progress."""

from datetime import datetime
from enum import StrEnum
import re

from fastapi import HTTPException
from google.cloud.firestore_v1.base_query import FieldFilter

from app.services.firestore_transactions import isolated_transactional
from app.services.image_generation_work import COLLECTION as WORK_COLLECTION
from app.services.image_generation_work import ImageTransferIntent, ImageWorkPhase, TransferMode
from app.services.media_transfer_paths import COLLECTION as MANIFEST_COLLECTION
from app.services.media_transfer_paths import MANAGED_INDEX, SCHEMA_VERSION, managed_item_id
from app.services.media_transfers import MAX_POSITIONS, TransferError, TransferIdentity, _aggregate
from app.services.storage_results import (
    managed_link_identity, verified_managed_publication, verify_managed_library_record,
)


_READ_TIMEOUT = 10
_KIND = "image-generation"
_CONTRACT_VERSION = 1
_PENDING_STATES = {"PENDING", "RETRYABLE", "PROCESSING"}
_POSITION_STATES = _PENDING_STATES | {"READY", "UNAVAILABLE", "REMOVED"}
_OBSERVED_STATES = {"PENDING", "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN"}
_SUCCEEDED_PHASES = {
    ImageWorkPhase.AWAITING_MANIFEST, ImageWorkPhase.MANIFEST_ESTABLISHED, ImageWorkPhase.RESULTS_UNAVAILABLE,
}


class ProgressCode(StrEnum):
    INVALID_TASK_ID = "invalid_task_id"
    NOT_FOUND = "not_found"
    INCOMPATIBLE_MODE = "incompatible_mode"
    INCOMPATIBLE_VERSION = "incompatible_version"
    INCONSISTENT = "inconsistent"
    UNAVAILABLE = "unavailable"


class ProgressError(Exception):
    def __init__(self, code: ProgressCode):
        super().__init__(code.value)
        self.code = code


def _inconsistent():
    return ProgressError(ProgressCode.INCONSISTENT)


def _task_identifier(task_id):
    return (
        isinstance(task_id, str) and 0 < len(task_id) <= 4096 and bool(task_id.strip())
        and task_id not in (".", "..") and "/" not in task_id and "\\" not in task_id
        and task_id.isprintable()
    )


def _compatible_versions(data):
    for key, value in (("schemaVersion", 1), ("contractVersion", _CONTRACT_VERSION)):
        if type(data.get(key)) is not int or data[key] != value:
            raise ProgressError(ProgressCode.INCOMPATIBLE_VERSION)


def _managed_intent(generation):
    raw = generation.get("reservationIntent")
    if "reservationIntent" not in generation:
        raise ProgressError(ProgressCode.INCOMPATIBLE_MODE)
    if not isinstance(raw, dict):
        raise _inconsistent()
    _compatible_versions(raw)
    try:
        intent = ImageTransferIntent.from_generation(generation)
    except (TypeError, ValueError):
        raise _inconsistent() from None
    if intent.modality is not TransferMode.MANAGED:
        raise ProgressError(ProgressCode.INCOMPATIBLE_MODE)
    return intent


def _work_phase(work, identity, intent):
    if not isinstance(work, dict):
        raise _inconsistent()
    _compatible_versions(work)
    expected = {
        "workId": identity.binding_id,
        "userId": identity.uid,
        "generationId": identity.binding_id,
        "taskId": identity.task_id,
        "type": identity.kind,
        "intentField": "reservationIntent",
        "requestedQuantity": intent.requested_quantity,
        "transferMode": intent.modality.value,
    }
    if any(type(work.get(key)) is not type(value) or work[key] != value for key, value in expected.items()):
        raise _inconsistent()
    try:
        return ImageWorkPhase(work["phase"])
    except (KeyError, ValueError, TypeError):
        raise _inconsistent() from None


def _generation_status(phase, work, credit_status, has_manifest):
    observed = work.get("observedStatus")
    if "observedStatus" in work and (not isinstance(observed, str) or observed not in _OBSERVED_STATES):
        raise _inconsistent()
    if credit_status not in ("reserved", "charged", "released") or phase is ImageWorkPhase.CONFLICT:
        raise _inconsistent()
    if has_manifest and phase not in {
        ImageWorkPhase.AWAITING_MANIFEST, ImageWorkPhase.MANIFEST_ESTABLISHED, ImageWorkPhase.RETRYABLE,
    }:
        raise _inconsistent()
    if phase is ImageWorkPhase.MANIFEST_ESTABLISHED and not has_manifest:
        raise _inconsistent()

    if has_manifest or phase in _SUCCEEDED_PHASES:
        expected = "SUCCEEDED"
    elif phase is ImageWorkPhase.GENERATION_FAILED:
        expected = "FAILED"
    else:
        expected = None
    if expected is not None:
        if (observed is not None and observed != expected
                or credit_status != ("charged" if expected == "SUCCEEDED" else "released")):
            raise _inconsistent()
        return expected
    if observed in {"SUCCEEDED", "FAILED"}:
        if (phase is not ImageWorkPhase.RETRYABLE
                or credit_status != ("charged" if observed == "SUCCEEDED" else "released")):
            raise _inconsistent()
        return observed
    if observed is not None:
        return observed
    if phase is ImageWorkPhase.AWAITING_OBSERVATION and credit_status == "reserved":
        return "PENDING"
    return "UNKNOWN"


def _manifest_positions(manifest, identity, quantity):
    if (type(manifest.get("schema_version")) is not int or manifest["schema_version"] != SCHEMA_VERSION
            or manifest.get("uid") != identity.uid or manifest.get("key") != identity.key
            or manifest.get("kind") != identity.kind
            or type(manifest.get("verified_quantity")) is not int or manifest["verified_quantity"] != quantity):
        raise _inconsistent()
    total = manifest.get("total")
    intent = manifest.get("intent")
    positions = manifest.get("positions")
    if (type(total) is not int or not 1 <= total <= MAX_POSITIONS or not isinstance(intent, list)
            or not isinstance(positions, list) or len(intent) != total or len(positions) != total):
        raise _inconsistent()
    observations = set()
    montage = quantity in (4, 9) and total == quantity + 1
    for index, (intended, position) in enumerate(zip(intent, positions)):
        if not isinstance(position, dict) or not isinstance(intended, dict):
            raise _inconsistent()
        role = "montage" if montage and index == 0 else "result"
        observation = intended.get("observation_id")
        wanted = {
            "position": index, "role": role, "media_type": "image",
            "source_digest": None, "observation_id": observation,
        }
        state = position.get("state")
        if (
            type(intended.get("position")) is not int or intended != wanted
            or type(position.get("position")) is not int
            or any(key not in position or position[key] != value for key, value in wanted.items())
            or not isinstance(observation, str) or re.fullmatch(r"[0-9a-f]{64}", observation) is None
            or not isinstance(state, str) or state not in _POSITION_STATES
        ):
            raise _inconsistent()
        observations.add(observation)
    if len(observations) != 1 or _aggregate(positions) != manifest.get("state"):
        raise _inconsistent()
    return positions


def _ready_item_ids(db, transaction, identity, manifest, ready_positions, bucket_name):
    """Check the stored publication proof and both official records in the same snapshot."""
    if not ready_positions:
        return {}
    if not isinstance(bucket_name, str) or not bucket_name:
        raise ProgressError(ProgressCode.UNAVAILABLE)
    library = db.collection("users").document(identity.uid).collection("swaps")
    index = db.collection(MANAGED_INDEX)
    refs = {}
    for position in ready_positions:
        item_id = managed_item_id(identity.key, position)
        refs[position] = (item_id, library.document(item_id), index.document(item_id))
    snapshots = db.get_all(
        [ref for _, item, link in refs.values() for ref in (item, link)],
        transaction=transaction, retry=None, timeout=_READ_TIMEOUT,
    )
    records = {snapshot.reference.path: snapshot.to_dict() for snapshot in snapshots}
    ids = {}
    for position, (item_id, item_ref, link_ref) in refs.items():
        try:
            proof = verified_managed_publication(manifest, identity.uid, identity.key, position, item_id)
            link = records.get(link_ref.path)
            if (managed_link_identity(link, identity.uid, item_id) != (identity.key, position)
                    or link.get("deletion") is not None):
                raise _inconsistent()
            item = records.get(item_ref.path)
            if not isinstance(item, dict) or not item.get("imageUrl"):
                raise _inconsistent()
            verify_managed_library_record(item, bucket_name, identity.kind, proof)
        except HTTPException:
            raise _inconsistent() from None
        ids[position] = item_id
    return ids


def _future(timestamp, read_time):
    return isinstance(timestamp, datetime) and timestamp.utcoffset() is not None and timestamp > read_time


def _lease_active(data, key, read_time):
    return isinstance(data, dict) and _future(data.get(key), read_time)


def _transfer_projection(db, transaction, identity, manifest, phase, status, quantity, read_time, bucket_name):
    if manifest is None:
        if status != "SUCCEEDED":
            return None
        unavailable = phase is ImageWorkPhase.RESULTS_UNAVAILABLE
        return {
            "status": "UNAVAILABLE" if unavailable else "PENDING_MANIFEST",
            "isTerminal": unavailable,
            "items": [],
        }

    positions = _manifest_positions(manifest, identity, quantity)
    ready_positions = [item["position"] for item in positions if item["state"] == "READY"]
    item_ids = _ready_item_ids(db, transaction, identity, manifest, ready_positions, bucket_name)
    lease_active = _lease_active(manifest.get("lease"), "expires_at", read_time)
    items = []
    for item in positions:
        position, state = item["position"], item["state"]
        if state == "RETRYABLE" or (state == "PROCESSING" and not lease_active):
            state = "PENDING"
        public = {"position": position, "role": item["role"], "status": state}
        if state == "READY":
            public["itemId"] = item_ids[position]
        elif state == "UNAVAILABLE":
            public["code"] = "image_result_unavailable"
        items.append(public)
    return {
        "status": _aggregate([{"state": item["status"]} for item in items]),
        "isTerminal": not any(item["status"] in _PENDING_STATES for item in items),
        "items": items,
    }


def _waiting(work, manifest, transfer, generation_status, read_time):
    if generation_status == "FAILED" or (transfer is not None and transfer["isTerminal"]):
        return False, None

    lease = work.get("dispatchLease")
    receipt = work.get("dispatchResult")
    acquisition = work.get("dispatchAcquisition")
    current_receipt = (
        isinstance(receipt, dict) and type(acquisition) is int and receipt.get("acquisition") == acquisition
    )
    scheduled = work.get("nextCheckAt")
    outcome = receipt.get("outcome") if current_receipt else None
    if (lease is None and scheduled is None and isinstance(outcome, str) and outcome.startswith("paused_")):
        return True, None

    work_active = _lease_active(lease, "expiresAt", read_time)
    unfinished = []
    if manifest is not None:
        unfinished = [item for item in manifest["positions"] if item["state"] in _PENDING_STATES]
        manifest_lease = manifest.get("lease")
        if _lease_active(manifest_lease, "expires_at", read_time):
            return False, None
        if unfinished and (manifest_lease is not None or any(item["state"] == "PROCESSING" for item in unfinished)):
            return False, "RECOVERY"
    if lease is not None and not work_active:
        return False, "RECOVERY"
    if work_active:
        return False, None

    failures = receipt.get("failures") if current_receipt else None
    failed_dispatch = type(failures) is int and failures > 0 and _future(scheduled, read_time)
    delayed_positions = unfinished and all(
        item["state"] == "RETRYABLE" and _future(item.get("available_at"), read_time) for item in unfinished
    )
    return False, "BACKOFF" if failed_dispatch or delayed_positions else None


def read_managed_image_progress(uid: str, task_id: str, *, db=None, bucket_name=None) -> dict:
    """Auth, work, manifest and the READY associations all use a read-only Firestore snapshot."""
    if not _task_identifier(task_id):
        raise ProgressError(ProgressCode.INVALID_TASK_ID)

    if not isinstance(uid, str) or not uid:
        raise ProgressError(ProgressCode.NOT_FOUND)

    try:
        from app.services.generation_credits import GENERATIONS_COLLECTION

        if db is None:
            from app.services import firebase

            db = firebase.db
            if bucket_name is None:
                bucket_name = firebase.bucket.name

        @isolated_transactional
        def read(transaction):
            matches = list(
                db.collection(GENERATIONS_COLLECTION)
                .where(filter=FieldFilter("taskId", "==", task_id))
                .limit(2).stream(transaction=transaction, retry=None, timeout=_READ_TIMEOUT)
            )
            if len(matches) != 1:
                raise ProgressError(ProgressCode.NOT_FOUND)
            generation_snapshot = matches[0]
            generation = generation_snapshot.to_dict()
            if generation.get("userId") != uid or generation.get("type") != _KIND:
                raise ProgressError(ProgressCode.NOT_FOUND)
            intent = _managed_intent(generation)
            binding_id = generation_snapshot.id
            if generation.get("generationId") != binding_id or generation.get("taskId") != task_id:
                raise _inconsistent()
            identity = TransferIdentity(uid, _KIND, binding_id, task_id)
            work = db.collection(WORK_COLLECTION).document(binding_id).get(
                transaction=transaction, retry=None, timeout=_READ_TIMEOUT,
            ).to_dict()
            phase = _work_phase(work, identity, intent)
            manifest_snapshot = db.collection(MANIFEST_COLLECTION).document(identity.key).get(
                transaction=transaction, retry=None, timeout=_READ_TIMEOUT,
            )
            manifest = manifest_snapshot.to_dict()
            status = _generation_status(phase, work, generation.get("creditStatus"), manifest is not None)
            read_time = manifest_snapshot.read_time
            if not isinstance(read_time, datetime) or read_time.utcoffset() is None:
                raise ProgressError(ProgressCode.UNAVAILABLE)
            transfer = _transfer_projection(
                db, transaction, identity, manifest, phase, status, intent.requested_quantity, read_time, bucket_name,
            )
            paused, wait_reason = _waiting(work, manifest, transfer, status, read_time)
            return {
                "contractVersion": _CONTRACT_VERSION,
                "taskId": task_id,
                "generation": {"status": status},
                "transfer": transfer,
                "isPaused": paused,
                "waitReason": wait_reason,
            }

        return read(db.transaction(read_only=True, max_attempts=1))
    except ProgressError:
        raise
    except TransferError:
        raise _inconsistent() from None
    except Exception:
        raise ProgressError(ProgressCode.UNAVAILABLE) from None
