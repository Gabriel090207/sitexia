"""Explicit, per-item recovery of late uploads after a managed deletion."""
from dataclasses import dataclass
from enum import StrEnum
from datetime import datetime
import re

from fastapi import HTTPException
from google.api_core.exceptions import NotFound, PreconditionFailed

from app.services.media_deletion import removal_transaction
from app.services.media_publication import (
    UPLOAD_METADATA, VERIFY_CHUNK_BYTES, PublicationCode, PublicationError, verify_published_object,
)
from app.services.media_transfer_paths import COLLECTION, MANAGED_INDEX
from app.services.storage_results import ManagedLibraryObject, managed_link_identity, verified_managed_publication

_TIMEOUT = 15


class OrphanState(StrEnum):
    CHECK_PENDING = "CHECK_PENDING"
    ABSENT = "ABSENT"
    DELETE_PENDING = "DELETE_PENDING"
    CLEANED = "CLEANED"
    RETRYABLE = "RETRYABLE"
    CONFLICT = "CONFLICT"


@dataclass(frozen=True)
class _Check:
    proof: ManagedLibraryObject
    attempts: dict
    number: int
    pending: dict | None
    removed_at: datetime


def _invalid():
    return HTTPException(409, "Não foi possível confirmar a identidade do objeto.")


class ManagedMediaOrphanCleanup:
    def __init__(self, db, bucket):
        self._db, self._bucket = db, bucket

    def _read(self, transaction, uid, item_id):
        index = self._db.collection(MANAGED_INDEX).document(item_id)
        snapshot = index.get(transaction=transaction, timeout=10, retry=None)
        link = snapshot.to_dict()
        if not isinstance(link, dict) or link.get("uid") != uid:
            raise HTTPException(404, "Resultado não encontrado.")
        key, position = managed_link_identity(link, uid, item_id)
        manifest = self._db.collection(COLLECTION).document(key).get(
            transaction=transaction, timeout=10, retry=None,
        ).to_dict()
        proof = verified_managed_publication(manifest, uid, key, position, item_id, removed=True)
        deletion = link.get("deletion")
        library = self._db.collection("users").document(uid).collection("swaps").document(item_id)
        if (
            not isinstance(deletion, dict) or deletion.get("state") != "COMPLETED"
            or deletion.get("object_path") != proof.object_path
            or deletion.get("object_generation") != proof.object_generation
            or deletion.get("bucket") != self._bucket.name or snapshot.read_time is None
            or library.get(transaction=transaction, timeout=10, retry=None).exists
        ):
            raise _invalid()
        attempts = manifest["positions"][position].get("upload_attempts", {})
        if not isinstance(attempts, dict):
            raise _invalid()
        removed_at = manifest["positions"][position].get("removed_at")
        if not isinstance(removed_at, datetime) or removed_at.utcoffset() is None:
            raise _invalid()
        legacy = manifest["positions"][position].get("upload_tracking_version") != 1
        return index, proof, attempts, link.get("orphan_cleanup", {}), snapshot.read_time, removed_at, legacy

    def _begin(self, uid, item_id):
        def begin(transaction):
            index, proof, attempts, previous, now, removed_at, legacy = self._read(transaction, uid, item_id)
            number = previous.get("checks", 0) + 1
            pending = previous.get("target") if previous.get("state") == OrphanState.DELETE_PENDING else None
            index_state = {
                "version": 1, "checks": number, "updated_at": now, "failure": None,
                "state": (OrphanState.DELETE_PENDING if pending else OrphanState.CHECK_PENDING).value,
                "target": pending, "uploads_unconfirmed": self._unconfirmed(attempts), "legacy_uploads_possible": legacy,
            }
            transaction.update(index, {"orphan_cleanup": index_state})
            return _Check(proof, attempts, number, pending, removed_at)

        return removal_transaction(self._db, item_id, begin)

    @staticmethod
    def _unconfirmed(attempts):
        return sum(attempt.get("state") != "RETURNED" for attempt in attempts.values())

    def _record(self, check, state, *, target=None, failure=None):
        proof = check.proof

        def record(transaction):
            index, current, attempts, previous, now, removed_at, legacy = self._read(transaction, proof.uid, proof.library_item_id)
            if current != proof or removed_at != check.removed_at:
                raise _invalid()
            if previous.get("checks") != check.number:
                return None
            if state == OrphanState.DELETE_PENDING and not self._authorized_attempt(
                attempts, target["upload_id"], removed_at,
            ):
                raise _invalid()
            transaction.update(index, {"orphan_cleanup": {
                "version": 1, "checks": check.number, "state": state.value, "target": target,
                "updated_at": now, "uploads_unconfirmed": self._unconfirmed(attempts),
                "legacy_uploads_possible": legacy, "failure": failure,
            }})
            return state

        return removal_transaction(self._db, proof.library_item_id, record)

    def _authorized_attempt(self, attempts, upload_id, removed_at):
        if not isinstance(upload_id, str) or not re.fullmatch(r"[a-f0-9]{32}", upload_id):
            return False
        attempt = attempts.get(upload_id)
        return (isinstance(attempt, dict) and attempt.get("version") == 1
                and attempt.get("bucket") == self._bucket.name
                and type(attempt.get("acquisition")) is int and attempt["acquisition"] > 0
                and isinstance(attempt.get("started_at"), datetime)
                and attempt["started_at"].utcoffset() is not None
                and attempt["started_at"] <= removed_at
                and attempt.get("state") in {"DISPATCHED", "RETURNED", "UNCONFIRMED"})

    def _result(self, check, state, *, target=None, failure=None):
        try:
            return self._record(check, state, target=target, failure=failure) or OrphanState.CHECK_PENDING
        except HTTPException as error:
            if error.status_code != 503:
                raise
            # An earlier DELETE_PENDING write remains available for recovery.
            return OrphanState.RETRYABLE

    def recover(self, uid: str, item_id: str) -> OrphanState:
        """Inspect one official tombstone, with at most one generation-specific DELETE."""
        if (not isinstance(uid, str) or not uid or "/" in uid or "\\" in uid or uid in {".", ".."}
                or any(ord(char) < 32 for char in uid)
                or not isinstance(item_id, str) or not re.fullmatch(r"xia-media-[a-f0-9]{64}", item_id)):
            raise HTTPException(400, "Identificador inválido.")
        check = self._begin(uid, item_id)
        proof, pending = check.proof, check.pending
        try:
            blob = self._bucket.blob(
                proof.object_path, generation=int(pending["generation"]) if pending else None,
                chunk_size=VERIFY_CHUNK_BYTES,
            )
            blob.reload(timeout=_TIMEOUT, retry=None)
        except NotFound:
            return self._result(check, OrphanState.CLEANED if pending else OrphanState.ABSENT, target=pending)
        except Exception:
            return self._result(check, OrphanState.DELETE_PENDING if pending else OrphanState.RETRYABLE,
                                target=pending, failure="metadata_unavailable")

        actual = blob.metadata
        token = actual.get(UPLOAD_METADATA) if isinstance(actual, dict) else None
        if (not self._authorized_attempt(check.attempts, token, check.removed_at)
                or str(blob.generation) == proof.object_generation):
            return self._result(check, OrphanState.CONFLICT, failure="provenance_not_established")

        created_at = blob.time_created
        if (not isinstance(created_at, datetime) or created_at.utcoffset() is None
                or created_at < max(check.removed_at, check.attempts[token]["started_at"])):
            return self._result(check, OrphanState.CONFLICT, failure="creation_time_conflict")

        meta = blob.metageneration
        try:
            generation = verify_published_object(
                blob, {"mime": proof.mime, "size_bytes": proof.size_bytes, "sha256": proof.sha256},
                {"xia-publication": item_id, "xia-position": str(proof.position), UPLOAD_METADATA: token},
            )
        except PublicationError as error:
            if error.code == PublicationCode.INFRASTRUCTURE:
                return self._result(check, OrphanState.DELETE_PENDING if pending else OrphanState.RETRYABLE,
                                    target=pending, failure="verification_unavailable")
            return self._result(check, OrphanState.CONFLICT, failure="object_evidence_conflict")

        target = {"generation": generation, "metageneration": meta, "upload_id": token}
        if pending and target != pending:
            return self._result(check, OrphanState.CONFLICT, failure="target_changed")
        # Revalidate the tombstone, absence of the official library document and the attempt.
        # Persist the exact target before issuing a potentially inconclusive DELETE.
        planned = self._result(check, OrphanState.DELETE_PENDING, target=target)
        if planned is not OrphanState.DELETE_PENDING:
            return planned
        try:
            self._bucket.blob(proof.object_path, generation=int(generation)).delete(
                if_generation_match=int(generation), if_metageneration_match=meta,
                timeout=_TIMEOUT, retry=None,
            )
        except NotFound:
            pass
        except PreconditionFailed:
            return self._result(check, OrphanState.CONFLICT, target=target, failure="precondition_failed")
        except Exception:
            return self._result(check, OrphanState.DELETE_PENDING, target=target, failure="delete_unconfirmed")
        return self._result(check, OrphanState.CLEANED, target=target)
