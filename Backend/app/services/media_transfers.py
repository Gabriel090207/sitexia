"""Private media progress. Callers must verify ownership and source success first.

Process one position at a time per lease. Fencing applies to Firestore writes.
External publication will require its own preconditions.
"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import timedelta
from enum import StrEnum
from threading import Lock
from weakref import WeakValueDictionary

from google.api_core.exceptions import Aborted, AlreadyExists, DeadlineExceeded, ServiceUnavailable

from app.services.firestore_transactions import isolated_transactional
from app.services.media_transfer_paths import (
    COLLECTION, MANAGED_INDEX, RESULT_FOLDERS, SCHEMA_VERSION, managed_item_id, managed_object_path,
)

MAX_POSITIONS = 64
MAX_UPLOAD_ATTEMPTS = 64
_manifest_locks = WeakValueDictionary()
_manifest_locks_guard = Lock()
_TRANSIENT = (Aborted, DeadlineExceeded, ServiceUnavailable)
_MIME_KINDS = {
    "image/jpeg": "image", "image/png": "image", "image/webp": "image",
    "image/bmp": "image", "image/avif": "image",
    "image/gif": "gif", "video/mp4": "video", "video/webm": "video",
}


class TransferError(ValueError):
    """Controlled error without identifiers or provider diagnostics."""


class ManifestUnavailable(RuntimeError):
    """A manifest transaction did not return a confirmed outcome."""


class ManifestIntentConflict(TransferError):
    """An existing manifest belongs to a different observation or intent."""


class LeaseLost(TransferError):
    pass


class LibraryConflict(TransferError):
    pass


class PositionRemoved(TransferError):
    pass


class PublicationConflict(TransferError):
    pass


class ContentConflict(TransferError):
    pass


class CaptureKind(StrEnum):
    ORIGINAL = "original"
    EXTERNAL = "external"
    RENEWED = "renewed"


class Failure(StrEnum):
    SOURCE_UNAVAILABLE = "source_unavailable"
    INVALID_MEDIA = "invalid_media"
    PUBLICATION_FAILED = "publication_failed"
    SOURCE_IDENTITY = "source_identity"
    CONTENT_MISMATCH = "content_mismatch"
    UNSUPPORTED_MEDIA = "unsupported_media"
    VALIDATION_TIMEOUT = "validation_timeout"
    TRANSFER_INFRASTRUCTURE = "transfer_infrastructure"
    ATTEMPTS_EXHAUSTED = "attempts_exhausted"


def _text(value, limit):
    return (
        isinstance(value, str) and 0 < len(value) <= limit
        and all(character.isprintable() for character in value)
    )


def _segment(value):
    return (
        _text(value, 256) and value not in {".", ".."}
        and not any(character in value for character in "/\\?#%")
    )


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)


@dataclass(frozen=True)
class TransferIdentity:
    uid: str
    kind: str
    binding_id: str
    task_id: str

    @property
    def key(self):
        if (
            not _segment(self.uid) or not isinstance(self.kind, str) or self.kind not in RESULT_FOLDERS
            or not _text(self.binding_id, 4096) or not _text(self.task_id, 4096)
        ):
            raise TransferError("invalid identity")
        payload = json.dumps([self.uid, self.kind, self.binding_id, self.task_id], separators=(",", ":"))
        return hashlib.sha256(payload.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class PositionSpec:
    """Digest of verified source identity evidence, independent of URL signatures."""

    source_digest: str
    media_type: str


@dataclass(frozen=True)
class ObservedPositionSpec:
    """Backend observation ID plus optional proof of an immutable external result."""

    observation_id: str
    media_type: str
    external_digest: str | None = None


@dataclass(frozen=True)
class CaptureProof:
    kind: CaptureKind
    observation_id: str | None = None
    external_digest: str | None = None


@dataclass(frozen=True)
class Publication:
    object_path: str
    object_generation: str
    sha256: str
    mime: str
    size_bytes: int
    library_item_id: str

    def validate(self, identity, position):
        prefix = f"users/{identity.uid}/{RESULT_FOLDERS[identity.kind]}/"
        if (
            not _text(self.object_path, 768) or not self.object_path.startswith(prefix)
            or not all(_segment(part) for part in self.object_path[len(prefix):].split("/"))
            or not isinstance(self.object_generation, str)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", self.object_generation)
            or not _digest(self.sha256) or not isinstance(self.mime, str)
            or self.mime not in _MIME_KINDS
            or position["media_type"] not in {_MIME_KINDS[self.mime], "unknown"}
            or type(self.size_bytes) is not int or not 0 < self.size_bytes < 2**63
            or not _segment(self.library_item_id)
        ):
            raise TransferError("invalid publication proof")


@dataclass(frozen=True)
class Lease:
    manifest_key: str
    executor_id: str
    acquisition: int


def _intent(identity, positions, quantity):
    if quantity is not None and (
        identity.kind != "image-generation" or type(quantity) is not int or quantity not in (1, 4, 9)
    ):
        raise TransferError("invalid verified quantity")
    if not isinstance(positions, (tuple, list)) or not 0 < len(positions) <= MAX_POSITIONS:
        raise TransferError("invalid position count")
    allowed = {
        "image-generation": ("image",), "video-generation": ("video",),
        "face-swap": ("image", "gif", "video", "unknown"),
    }[identity.kind]
    montage = quantity in (4, 9) and len(positions) == quantity + 1
    result = []
    for index, spec in enumerate(positions):
        if not isinstance(spec, (PositionSpec, ObservedPositionSpec)) or spec.media_type not in allowed:
            raise TransferError("invalid position evidence")
        if isinstance(spec, ObservedPositionSpec):
            if not _digest(spec.observation_id) or (
                spec.external_digest is not None and not _digest(spec.external_digest)
            ):
                raise TransferError("invalid observation evidence")
            evidence = {"observation_id": spec.observation_id, "source_digest": spec.external_digest}
        else:
            if not _digest(spec.source_digest):
                raise TransferError("invalid position evidence")
            evidence = {"source_digest": spec.source_digest}
        result.append({
            "position": index, **evidence, "media_type": spec.media_type,
            "role": "montage" if index == 0 and montage else "result",
        })
    return result


def _aggregate(positions):
    states = {item["state"] for item in positions} - {"REMOVED"}
    if not states:
        return "REMOVED"
    if "READY" in states:
        return "READY" if states == {"READY"} else "PARTIAL"
    if "PROCESSING" in states:
        return "PROCESSING"
    if states & {"PENDING", "RETRYABLE"}:
        return "QUEUED"
    return "UNAVAILABLE"


def _duration(value, *, allow_zero=False):
    if not isinstance(value, timedelta) or value < timedelta(0) or value > timedelta(days=30):
        raise TransferError("invalid duration")
    if not value and not allow_zero:
        raise TransferError("invalid duration")


def _eligible(item, now):
    return item["state"] in {"PENDING", "RETRYABLE"} and item["available_at"] <= now


def _interrupt(positions, now):
    for item in positions:
        if item["state"] == "PROCESSING":
            item.update(state="RETRYABLE", failure="lease_interrupted", available_at=now)


def mark_position_removed(transaction, ref, manifest, index, now):
    """Write a tombstone and its aggregate within the caller's transaction."""
    manifest["positions"][index].update(state="REMOVED", removed_at=now)
    transaction.update(ref, {
        "positions": manifest["positions"], "state": _aggregate(manifest["positions"]), "updated_at": now,
    })


class MediaTransferStore:
    def __init__(self, db):
        self._db = db

    @classmethod
    def from_runtime(cls):
        from app.services.firebase import db
        return cls(db)

    def _reference(self, identity):
        return self._db.collection(COLLECTION).document(identity.key)

    @staticmethod
    def _read(snapshot, identity):
        data = snapshot.to_dict()
        if data is not None and (
            data.get("schema_version") not in (1, SCHEMA_VERSION) or data.get("key") != identity.key
            or data.get("uid") != identity.uid or data.get("kind") != identity.kind
        ):
            raise TransferError("incompatible manifest")
        return data

    @staticmethod
    def _read_time(snapshot):
        now = snapshot.read_time
        if now is None or now.utcoffset() is None:
            raise TransferError("Firestore read time unavailable")
        return now

    def get(self, identity):
        return self._read(self._reference(identity).get(), identity)

    def read_progress(self, identity):
        snapshot = self._reference(identity).get()
        return self._read(snapshot, identity), self._read_time(snapshot)

    def _transaction(self, identity, operation):
        ref = self._reference(identity)

        @isolated_transactional
        def apply(transaction):
            snapshot = ref.get(transaction=transaction)
            # Evaluate leases at the backend's transactional read, including retries.
            now = self._read_time(snapshot)
            data = self._read(snapshot, identity)
            return operation(transaction, ref, data, now)

        return apply(self._db.transaction())

    def _serialized(self, identity, operation):
        # Local callers otherwise can acquire competing read locks before writing.
        # Firestore still provides cross-process exclusion and lease fencing.
        with _manifest_locks_guard:
            lock = _manifest_locks.get(identity.key)
            if lock is None:
                lock = _manifest_locks[identity.key] = Lock()
        if not lock.acquire(timeout=10):
            raise ManifestUnavailable("manifest transaction wait exceeded")
        try:
            return self._transaction(identity, operation)
        except _TRANSIENT:
            raise ManifestUnavailable("manifest transaction unavailable") from None
        except ValueError as error:
            # The SDK wraps the last ABORTED after exhausting commit retries.
            if isinstance(error.__cause__, Aborted):
                raise ManifestUnavailable("manifest transaction unavailable") from None
            raise
        finally:
            lock.release()

    @staticmethod
    def _save(transaction, ref, data, now):
        data.update(state=_aggregate(data["positions"]), updated_at=now)
        transaction.update(ref, {
            field: data[field] for field in ("positions", "state", "updated_at", "lease", "attempts")
        })

    def create_or_get(self, identity, positions, *, verified_quantity=None, guard=None):
        key = identity.key
        intent = _intent(identity, positions, verified_quantity)
        observations = {item.get("observation_id") for item in intent}
        if len(observations) != 1:
            raise TransferError("manifest must describe one observation")
        version = 1 if observations == {None} else SCHEMA_VERSION

        ref = self._reference(identity)

        def verify(data):
            if data["verified_quantity"] != verified_quantity or data["intent"] != intent:
                raise ManifestIntentConflict("conflicting manifest intent")
            return data

        snapshot = ref.get()
        current = self._read(snapshot, identity)
        if current is not None:
            return verify(current)
        now = self._read_time(snapshot)
        data = {
            "key": key, "uid": identity.uid, "kind": identity.kind, "schema_version": version,
            "verified_quantity": verified_quantity, "total": len(intent), "intent": intent,
            "positions": [
                {**item, "state": "PENDING", "attempts": 0, "available_at": now,
                 "failure": None, "publication": None, "upload_tracking_version": 1}
                for item in intent
            ],
            "state": "QUEUED", "attempts": 0, "lease": None,
            "created_at": now, "updated_at": now,
        }
        try:
            # Use exists=false without taking a transactional read lock on the manifest.
            if guard is None:
                ref.create(data, retry=None)
            else:
                @isolated_transactional
                def create(transaction):
                    guard(transaction)
                    transaction.create(ref, data)

                create(self._db.transaction())
        except (AlreadyExists, *_TRANSIENT):
            # Another observer may have won, or our write may have committed.
            current = self._read(ref.get(), identity)
            if current is None:
                raise
            return verify(current)
        return data

    def acquire(self, identity, executor_id, ttl):
        if not _segment(executor_id):
            raise TransferError("invalid executor")
        _duration(ttl)

        def acquire(transaction, ref, data, now):
            if data is None:
                return None
            if data["lease"] and data["lease"]["expires_at"] > now:
                return None
            _interrupt(data["positions"], now)
            eligible = any(_eligible(item, now) for item in data["positions"])
            if not eligible and data["lease"] is None:
                return None
            if eligible:
                data["attempts"] += 1
                data["lease"] = {
                    "executor_id": executor_id, "acquisition": data["attempts"],
                    "acquired_at": now, "renewed_at": now, "expires_at": now + ttl,
                }
            else:
                data["lease"] = None
            self._save(transaction, ref, data, now)
            return Lease(identity.key, executor_id, data["attempts"]) if eligible else None

        return self._serialized(identity, acquire)

    @staticmethod
    def _check_lease(identity, lease, data, now):
        current = data["lease"] if data else None
        if (
            not isinstance(lease, Lease) or lease.manifest_key != identity.key or not current
            or current["executor_id"] != lease.executor_id or current["acquisition"] != lease.acquisition
            or current["expires_at"] <= now
        ):
            raise LeaseLost("lease is no longer valid")

    def _with_lease(self, identity, lease, operation):
        def update(transaction, ref, data, now):
            self._check_lease(identity, lease, data, now)
            operation(data, now)
            self._save(transaction, ref, data, now)

        self._serialized(identity, update)

    def renew(self, identity, lease, ttl):
        _duration(ttl)

        def renew(data, now):
            current = data["lease"]
            current.update(renewed_at=now, expires_at=max(current["expires_at"], now + ttl))

        self._with_lease(identity, lease, renew)

    def release(self, identity, lease):
        def release(data, now):
            _interrupt(data["positions"], now)
            data["lease"] = None

        self._with_lease(identity, lease, release)

    @staticmethod
    def _position(data, index):
        if type(index) is not int or not 0 <= index < data["total"]:
            raise TransferError("invalid position")
        return data["positions"][index]

    def eligible_positions(self, identity, lease, limit):
        def read(transaction, ref, data, now):
            self._check_lease(identity, lease, data, now)
            return [
                (item["position"], item["source_digest"], item["media_type"],
                 item.get("publication_candidate") is not None, item["attempts"])
                for item in data["positions"] if _eligible(item, now)
            ][:limit]
        return self._serialized(identity, read)

    def start_position(self, identity, lease, index, *, max_attempts=None, resume_only=False):
        started = False

        def start(data, now):
            nonlocal started
            started = False
            item = self._position(data, index)
            if not _eligible(item, now):
                raise TransferError("position is not eligible")
            if any(other["state"] == "PROCESSING" for other in data["positions"]):
                raise TransferError("another position is already processing")
            if resume_only:
                if item.get("publication_candidate") is None:
                    raise TransferError("position has no publication candidate")
                item.update(state="PROCESSING", available_at=None, failure=None)
                started = True
                return
            if max_attempts is not None and item["attempts"] >= max_attempts:
                item.update(state="UNAVAILABLE", failure=Failure.ATTEMPTS_EXHAUSTED.value, available_at=None)
                return
            item.update(state="PROCESSING", attempts=item["attempts"] + 1, available_at=None, failure=None)
            started = True

        self._with_lease(identity, lease, start)
        if max_attempts is not None:
            return started

    def fail_position(self, identity, lease, index, failure, *, retry_after=None):
        if not isinstance(failure, Failure):
            raise TransferError("invalid failure category")
        if retry_after is not None:
            _duration(retry_after, allow_zero=True)

        def fail(data, now):
            item = self._position(data, index)
            if item["state"] != "PROCESSING":
                raise TransferError("position is not processing")
            if retry_after is None:
                item.update(state="UNAVAILABLE", failure=failure.value, available_at=None)
            else:
                item.update(state="RETRYABLE", failure=failure.value, available_at=now + retry_after)

        self._with_lease(identity, lease, fail)

    @staticmethod
    def content_identity(item):
        """Read legacy managed candidates as byte evidence only, without a schema rewrite."""
        evidence = item.get("content_evidence") or item.get("publication_candidate")
        if evidence is not None:
            return evidence["sha256"], evidence["size_bytes"]
        return None

    @staticmethod
    def capture_authorized(item, proof):
        if not isinstance(proof, CaptureProof):
            return False
        if proof.kind is CaptureKind.ORIGINAL:
            return item.get("observation_id") is not None and proof.observation_id == item["observation_id"]
        if proof.kind is CaptureKind.EXTERNAL:
            return (item.get("observation_id") is not None and item["source_digest"] is not None
                    and proof.external_digest == item["source_digest"])
        return False

    def establish_content(self, identity, lease, index, sha256, size_bytes, *, capture=None):
        if not _digest(sha256) or type(size_bytes) is not int or not 0 < size_bytes < 2**63:
            raise TransferError("invalid content evidence")

        def establish(transaction, ref, data, now):
            self._check_lease(identity, lease, data, now)
            item = self._position(data, index)
            if item["state"] == "REMOVED":
                raise PositionRemoved("position removed")
            if item["state"] != "PROCESSING":
                raise TransferError("position is not processing")
            existing = self.content_identity(item)
            if existing is not None:
                if existing != (sha256, size_bytes):
                    raise ContentConflict("content evidence conflicts")
                return
            if not self.capture_authorized(item, capture):
                raise TransferError("initial capture not authorized")
            item["content_evidence"] = {
                "algorithm": "sha256", "sha256": sha256, "size_bytes": size_bytes,
                "established_at": now, "capture": capture.kind.value,
            }
            self._save(transaction, ref, data, now)

        self._serialized(identity, establish)

    def _verify_publication_content(self, data, item, candidate):
        if data["schema_version"] == SCHEMA_VERSION and item.get("content_evidence") is None:
            raise PublicationConflict("publication requires established content")
        expected = self.content_identity(item)
        if expected is not None and expected != (candidate["sha256"], candidate["size_bytes"]):
            raise PublicationConflict("publication content conflicts")

    def complete_position(self, identity, lease, index, publication):
        if not isinstance(publication, Publication):
            raise TransferError("invalid publication proof")

        def complete(data, now):
            item = self._position(data, index)
            if data["schema_version"] == SCHEMA_VERSION or "publication_candidate" in item:
                raise TransferError("managed publication requires library confirmation")
            self._complete(identity, data, index, publication)

        self._with_lease(identity, lease, complete)

    def _complete(self, identity, data, index, publication):
        item = self._position(data, index)
        publication.validate(identity, item)
        proof = asdict(publication)
        self._verify_publication_content(data, item, proof)
        if item["state"] == "READY" and item["publication"] == proof:
            return
        if item["state"] != "PROCESSING":
            raise TransferError("position is not processing")
        if any(
            other["publication"] and other["publication"]["library_item_id"] == publication.library_item_id
            for other in data["positions"]
        ):
            raise TransferError("library item already belongs to another position")
        item.update(state="READY", publication=proof)

    def pin_publication(self, identity, lease, index, source_digest, candidate):
        """Keep the destination and verified bytes stable across lease acquisitions."""
        def pin(transaction, ref, data, now):
            self._check_lease(identity, lease, data, now)
            item = self._position(data, index)
            if item["state"] == "REMOVED":
                raise PositionRemoved("position removed")
            if item["state"] not in {"PROCESSING", "READY"} or item["source_digest"] != source_digest:
                raise TransferError("position not authorized for publication")
            if candidate is None:
                if "publication_candidate" not in item:
                    raise TransferError("position has no publication candidate")
                self._verify_publication_content(data, item, item["publication_candidate"])
                return item
            Publication(**candidate, object_generation="1").validate(identity, item)
            self._verify_publication_content(data, item, candidate)
            if item.get("publication_candidate") == candidate:
                return item
            if item["state"] == "READY" or "publication_candidate" in item:
                raise PublicationConflict("publication candidate conflicts")
            item["publication_candidate"] = candidate
            self._save(transaction, ref, data, now)
            return item

        return self._serialized(identity, pin)

    def confirm_library_publication(self, identity, lease, index, publication, fields):
        """Internal publisher only. No Storage calls inside the retryable transaction."""
        def confirm(transaction, ref, data, now):
            self._check_lease(identity, lease, data, now)
            item = self._position(data, index)
            if item["state"] == "REMOVED":
                raise PositionRemoved("position removed")
            candidate = asdict(publication)
            del candidate["object_generation"]
            if item.get("publication_candidate") != candidate:
                raise PublicationConflict("publication candidate conflicts")
            item_id = managed_item_id(identity.key, index)
            extension = publication.object_path.rsplit(".", 1)[-1]
            if (publication.library_item_id != item_id or not re.fullmatch(r"[a-z0-9]{1,10}", extension)
                    or publication.object_path != managed_object_path(identity.uid, identity.kind, item_id, extension)):
                raise PublicationConflict("publication location conflicts")
            already_ready = item["state"] == "READY"
            self._complete(identity, data, index, publication)
            library = self._library_item(identity, item_id)
            existing = library.get(transaction=transaction).to_dict()
            link = self._db.collection(MANAGED_INDEX).document(item_id)
            expected_link = {"uid": identity.uid, "manifest_key": identity.key, "position": index}
            existing_link = link.get(transaction=transaction).to_dict()
            if existing_link is not None and existing_link != expected_link:
                raise LibraryConflict("conflicting managed association")
            if existing is None:
                if already_ready:
                    raise LibraryConflict("completed library item missing")
                transaction.create(library, {**fields, "createdAt": now})
            elif (existing.get("createdAt") is None
                  or not hasattr(existing["createdAt"], "tzinfo")
                  or {key: value for key, value in existing.items() if key != "createdAt"} != fields):
                raise LibraryConflict("conflicting library item")
            if existing_link is None:
                transaction.create(link, expected_link)
            if not already_ready:
                self._save(transaction, ref, data, now)

        self._serialized(identity, confirm)

    def _library_item(self, identity, item_id):
        return self._db.collection("users").document(identity.uid).collection("swaps").document(item_id)

    def check_upload_allowed(self, identity, lease, index, candidate, *, upload_id=None, bucket=None):
        """Fence the upload and, for publishers, record its provenance before dispatch."""
        if upload_id is not None and (
            not isinstance(upload_id, str) or not re.fullmatch(r"[a-f0-9]{32}", upload_id)
            or not _segment(bucket)
        ):
            raise TransferError("invalid upload provenance")

        def check(transaction, ref, data, now):
            self._check_lease(identity, lease, data, now)
            item = self._position(data, index)
            if item["state"] == "REMOVED":
                raise PositionRemoved("position removed")
            if item["state"] == "READY":
                raise PublicationConflict("completed object missing")
            if item["state"] != "PROCESSING" or item.get("publication_candidate") != candidate:
                raise TransferError("position not authorized for upload")
            if self._library_item(identity, candidate["library_item_id"]).get(transaction=transaction).exists:
                raise LibraryConflict("library item exists without its object")
            if upload_id is not None:
                attempts = item.setdefault("upload_attempts", {})
                if upload_id in attempts or len(attempts) >= MAX_UPLOAD_ATTEMPTS:
                    raise PublicationConflict("upload provenance limit or conflict")
                attempts[upload_id] = {
                    "version": 1, "bucket": bucket, "acquisition": lease.acquisition,
                    "started_at": now, "state": "DISPATCHED",
                }
                self._save(transaction, ref, data, now)

        self._serialized(identity, check)

    def note_upload_response(self, identity, lease, index, upload_id, *, confirmed):
        def note(data, now):
            item = self._position(data, index)
            attempt = item.get("upload_attempts", {}).get(upload_id)
            if (item["state"] != "PROCESSING" or attempt is None
                    or attempt["acquisition"] != lease.acquisition):
                raise TransferError("upload response not authorized")
            attempt.update(state="RETURNED" if confirmed else "UNCONFIRMED", responded_at=now)

        self._with_lease(identity, lease, note)

    def record_removal(self, identity, index, publication):
        """For a future authorized deletion path, never for lease holders or absence detection."""
        def remove(transaction, ref, data, now):
            if data is None:
                raise TransferError("manifest missing")
            item = self._position(data, index)
            if (
                not isinstance(publication, Publication) or item["state"] not in {"READY", "REMOVED"}
                or item["publication"] != asdict(publication)
            ):
                raise TransferError("removal does not match publication")
            if item["state"] == "READY":
                mark_position_removed(transaction, ref, data, index, now)

        self._serialized(identity, remove)
