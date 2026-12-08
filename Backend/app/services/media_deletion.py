"""Authorized, recoverable deletion of backend-managed library items."""
from dataclasses import dataclass
from enum import StrEnum
import logging
import re
from threading import Lock
from weakref import WeakValueDictionary

from fastapi import HTTPException
from google.api_core.exceptions import NotFound, PreconditionFailed

from app.services.firestore_transactions import isolated_transactional
from app.services.media_transfer_paths import COLLECTION, MANAGED_INDEX
from app.services.media_transfers import mark_position_removed
from app.services.storage_results import (
    ManagedLibraryObject, managed_link_identity, verified_managed_publication, verify_managed_library_record,
)

logger = logging.getLogger(__name__)
_TIMEOUT = 15
_READ_TIMEOUT = 10
_LOCK_GUARD = Lock()
_ITEM_LOCKS = WeakValueDictionary()


class DeletionState(StrEnum):
    PENDING = "PENDING"
    RETRYABLE = "RETRYABLE"
    COMPLETED = "COMPLETED"
    CONFLICT = "CONFLICT"


class DeletionFailure(StrEnum):
    STORAGE_UNAVAILABLE = "storage_unavailable"
    DELETE_UNCONFIRMED = "delete_unconfirmed"
    GENERATION_CONFLICT = "generation_conflict"
    PROOF_CONFLICT = "proof_conflict"


@dataclass(frozen=True)
class _Attempt:
    proof: ManagedLibraryObject
    number: int
    state: DeletionState


def _missing():
    return HTTPException(404, "Resultado não encontrado.")


def _conflict():
    return HTTPException(409, "Referência do resultado inconsistente.")


def removal_transaction(db, item_id, operation):
    # Avoid local read-lock contention without holding this guard during GCS I/O.
    with _LOCK_GUARD:
        lock = _ITEM_LOCKS.get(item_id)
        if lock is None:
            lock = _ITEM_LOCKS[item_id] = Lock()
    if not lock.acquire(timeout=_READ_TIMEOUT):
        raise HTTPException(503, "Não foi possível processar a remoção.")
    try:
        return isolated_transactional(operation)(db.transaction(max_attempts=3))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Não foi possível processar a remoção.") from None
    finally:
        lock.release()


class ManagedMediaDeletion:
    def __init__(self, db, bucket):
        self._db = db
        self._bucket = bucket

    @classmethod
    def from_runtime(cls):
        from app.services.firebase import bucket, db
        return cls(db, bucket)

    def delete(self, uid: str, item_id: str) -> DeletionState:
        """Authorize a new deletion or continue a persisted one."""
        return self._run(uid, item_id, allow_new=True)

    def recover(self, uid: str, item_id: str) -> DeletionState:
        """Continue from a previously authorized private intent."""
        return self._run(uid, item_id, allow_new=False)

    def _transaction(self, item_id, operation):
        return removal_transaction(self._db, item_id, operation)

    def _start(self, uid, item_id, allow_new):
        link_ref = self._db.collection(MANAGED_INDEX).document(item_id)
        library_ref = self._db.collection("users").document(uid).collection("swaps").document(item_id)

        def start(transaction):
            snapshot = link_ref.get(transaction=transaction, timeout=_READ_TIMEOUT, retry=None)
            link = snapshot.to_dict()
            if not isinstance(link, dict) or link.get("uid") != uid:
                raise _missing()
            now = snapshot.read_time
            if now is None:
                raise RuntimeError("read time unavailable")
            key, index = managed_link_identity(link, uid, item_id)
            manifest_ref = self._db.collection(COLLECTION).document(key)
            manifest = manifest_ref.get(transaction=transaction, timeout=_READ_TIMEOUT, retry=None).to_dict()
            item = library_ref.get(transaction=transaction, timeout=_READ_TIMEOUT, retry=None).to_dict()
            intent = link.get("deletion")
            if intent is None and (not allow_new or item is None):
                raise _missing()

            proof = verified_managed_publication(manifest, uid, key, index, item_id, removed=intent is not None)
            target = self._target(proof)
            if intent is None:
                verify_managed_library_record(item, self._bucket.name, manifest["kind"], proof)
                intent = {**target, "state": DeletionState.PENDING.value, "attempts": 0,
                          "created_at": now, "updated_at": now, "failure": None}
                mark_position_removed(transaction, manifest_ref, manifest, index, now)
                transaction.delete(library_ref)
            else:
                if (item is not None or not isinstance(intent, dict)
                        or any(intent.get(field) != value for field, value in target.items())
                        or type(intent.get("attempts")) is not int or intent["attempts"] < 1):
                    raise _conflict()

            try:
                state = DeletionState(intent["state"])
            except (KeyError, TypeError, ValueError):
                raise _conflict() from None
            if state in {DeletionState.COMPLETED, DeletionState.CONFLICT}:
                return _Attempt(proof, intent["attempts"], state)
            intent.update(attempts=intent["attempts"] + 1, updated_at=now, last_attempt_at=now)
            transaction.update(link_ref, {"deletion": intent})
            return _Attempt(proof, intent["attempts"], state)

        return self._transaction(item_id, start)

    def _target(self, proof):
        return {"bucket": self._bucket.name, "object_path": proof.object_path,
                "object_generation": proof.object_generation}

    def _remove_object(self, proof):
        generation = int(proof.object_generation)
        try:
            live = self._bucket.blob(proof.object_path)
            target = self._bucket.blob(proof.object_path, generation=generation)
            try:
                live.reload(timeout=_TIMEOUT, retry=None)
            except NotFound:
                # A versioned bucket can retain the authorized generation without a live object.
                try:
                    target.reload(if_generation_match=generation, timeout=_TIMEOUT, retry=None)
                except NotFound:
                    return DeletionState.COMPLETED, None
                live = target
            if str(live.generation) != proof.object_generation:
                return DeletionState.CONFLICT, DeletionFailure.GENERATION_CONFLICT
            try:
                proof.verify_blob(live)
            except HTTPException:
                return DeletionState.CONFLICT, DeletionFailure.PROOF_CONFLICT
            if type(live.metageneration) is not int or live.metageneration < 1:
                return DeletionState.CONFLICT, DeletionFailure.PROOF_CONFLICT
            try:
                target.delete(
                    if_generation_match=generation, if_metageneration_match=live.metageneration,
                    timeout=_TIMEOUT, retry=None,
                )
            except NotFound:
                # The request names the exact generation, not just the current object.
                pass
            except PreconditionFailed:
                return DeletionState.CONFLICT, DeletionFailure.GENERATION_CONFLICT
            except Exception:
                return DeletionState.RETRYABLE, DeletionFailure.DELETE_UNCONFIRMED
            return DeletionState.COMPLETED, None
        except PreconditionFailed:
            return DeletionState.CONFLICT, DeletionFailure.GENERATION_CONFLICT
        except Exception:
            return DeletionState.RETRYABLE, DeletionFailure.STORAGE_UNAVAILABLE

    def _finish(self, item_id, attempt, state, failure):
        link_ref = self._db.collection(MANAGED_INDEX).document(item_id)

        def finish(transaction):
            snapshot = link_ref.get(transaction=transaction, timeout=_READ_TIMEOUT, retry=None)
            link = snapshot.to_dict()
            proof = attempt.proof
            if managed_link_identity(link, proof.uid, item_id) != (proof.manifest_key, proof.position):
                raise _conflict()
            intent = link.get("deletion")
            if not isinstance(intent, dict) or any(intent.get(k) != v for k, v in self._target(proof).items()):
                raise _conflict()
            current = DeletionState(intent["state"])
            if current in {DeletionState.COMPLETED, DeletionState.CONFLICT} or intent["attempts"] != attempt.number:
                return current
            intent.update(state=state.value, updated_at=snapshot.read_time, failure=failure.value if failure else None)
            if state is DeletionState.COMPLETED:
                intent["completed_at"] = snapshot.read_time
            transaction.update(link_ref, {"deletion": intent})
            return state

        return self._transaction(item_id, finish)

    def _run(self, uid, item_id, *, allow_new):
        if not isinstance(item_id, str) or not re.fullmatch(r"xia-media-[a-f0-9]{64}", item_id):
            raise HTTPException(400, "Identificador inválido.")
        if (not isinstance(uid, str) or not uid or uid in {".", ".."}
                or "/" in uid or "\\" in uid or any(ord(c) < 32 for c in uid)):
            raise _missing()
        attempt = self._start(uid, item_id, allow_new)
        if attempt.state in {DeletionState.COMPLETED, DeletionState.CONFLICT}:
            return attempt.state
        state, failure = self._remove_object(attempt.proof)
        try:
            return self._finish(item_id, attempt, state, failure)
        except HTTPException:
            logger.warning("Managed media deletion completion not confirmed")
            # The logical deletion is durably committed. Retry from the private intent.
            return DeletionState.RETRYABLE
