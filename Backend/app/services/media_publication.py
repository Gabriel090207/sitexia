"""Internal image publication. Only a trusted executor may validate and publish."""
import base64
import hashlib
import os
import logging
import re
import stat
from contextlib import ExitStack, asynccontextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Awaitable, BinaryIO, Callable
from urllib.parse import quote
from uuid import uuid4

import google_crc32c
from google.api_core.exceptions import BadRequest, Forbidden, NotFound, PreconditionFailed
from google.cloud.storage import Bucket

from app.services.image_validation import ValidatedImage
from app.services.media_download import DownloadedMedia
from app.services.media_transfer_threads import drained_thread
from app.services.media_transfer_paths import managed_item_id, managed_object_path
from app.services.media_transfers import (
    Lease, LeaseLost, LibraryConflict, ManifestUnavailable, MediaTransferStore, PositionRemoved, Publication,
    PublicationConflict, TransferError, TransferIdentity,
)

logger = logging.getLogger(__name__)
UPLOAD_METADATA = "xia-upload-attempt"
VERIFY_CHUNK_BYTES = 1024 * 1024
_MAX_BYTES = 32 * 1024 * 1024
_TIMEOUT = 30
_FORMATS = {
    "JPEG": ("image/jpeg", "jpg"), "PNG": ("image/png", "png"), "WEBP": ("image/webp", "webp"),
    "GIF": ("image/gif", "gif"), "BMP": ("image/bmp", "bmp"), "AVIF": ("image/avif", "avif"),
}


class PublicationCode(StrEnum):
    LEASE_INVALID = "lease_invalid"
    POSITION_INVALID = "position_invalid"
    REMOVED = "removed"
    FILE_UNAVAILABLE = "file_unavailable"
    INTEGRITY = "integrity_mismatch"
    UPLOAD_FAILED = "upload_failed"
    INCONCLUSIVE = "publication_inconclusive"
    OBJECT_CONFLICT = "object_conflict"
    METADATA_CONFLICT = "metadata_conflict"
    LIBRARY_CONFLICT = "library_conflict"
    REGISTRATION_FAILED = "registration_failed"
    INFRASTRUCTURE = "infrastructure_unavailable"

    @property
    def retryable(self) -> bool:
        return self in {self.INCONCLUSIVE, self.REGISTRATION_FAILED, self.INFRASTRUCTURE}


class PublicationError(Exception):
    def __init__(self, code: PublicationCode):
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True)
class PreparedImage:
    """Bound to the private snapshot during prepare_image's context lifetime."""

    _stream: BinaryIO
    validation: ValidatedImage
    sha256: str
    crc32c: str


def _hash(stream: BinaryIO, expected_size: int, destination: BinaryIO | None = None) -> tuple[str, str]:
    sha256 = hashlib.sha256()
    crc = google_crc32c.Checksum()
    remaining = expected_size
    while remaining:
        chunk = stream.read(min(VERIFY_CHUNK_BYTES, remaining))
        if not chunk:
            raise PublicationError(PublicationCode.INTEGRITY)
        remaining -= len(chunk)
        sha256.update(chunk)
        crc.update(chunk)
        if destination is not None:
            destination.write(chunk)
    if stream.read(1):
        raise PublicationError(PublicationCode.INTEGRITY)
    return sha256.hexdigest(), base64.b64encode(crc.digest()).decode("ascii")


def _snapshot(media, resources):
    try:
        directory = resources.enter_context(TemporaryDirectory(prefix="xia-publication-"))
        snapshot = Path(directory) / "image"
        fd = os.open(media.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as original, snapshot.open("xb") as copy:
            info = os.fstat(original.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != media.size_bytes:
                raise PublicationError(PublicationCode.FILE_UNAVAILABLE)
            digests = _hash(original, media.size_bytes, copy)
        if digests[0] != media.sha256:
            raise PublicationError(PublicationCode.INTEGRITY)
        snapshot.chmod(0o400)
        return snapshot, resources.enter_context(snapshot.open("rb")), digests
    except OSError:
        raise PublicationError(PublicationCode.FILE_UNAVAILABLE) from None


def _seal(snapshot, stream, validation, size, digests):
    if (
        not isinstance(validation, ValidatedImage) or validation.size_bytes != size
        or _FORMATS.get(validation.format) != (validation.mime, validation.extension)
        or not os.path.samestat(snapshot.stat(), os.fstat(stream.fileno()))
        or _hash(stream, size) != digests
    ):
        raise PublicationError(PublicationCode.INTEGRITY)
    snapshot.unlink()
    stream.seek(0)


@asynccontextmanager
async def prepare_image(
    media: DownloadedMedia,
    validate: Callable[[DownloadedMedia], Awaitable[ValidatedImage]],
):
    """Validate a private snapshot and pin its read handle until publication ends."""
    if type(media.size_bytes) is not int or not 0 < media.size_bytes <= _MAX_BYTES:
        raise PublicationError(PublicationCode.INTEGRITY)
    with ExitStack() as resources:
        snapshot, stream, digests = await drained_thread(_snapshot, media, resources)
        try:
            validation = await validate(DownloadedMedia(snapshot, media.size_bytes, media.sha256, None))
            await drained_thread(_seal, snapshot, stream, validation, media.size_bytes, digests)
        except PublicationError:
            raise
        except Exception:
            raise PublicationError(PublicationCode.INTEGRITY) from None
        yield PreparedImage(stream, validation, *digests)


def _destination(identity: TransferIdentity, index: int, extension: str) -> tuple[str, str]:
    item_id = managed_item_id(identity.key, index)
    return managed_object_path(identity.uid, identity.kind, item_id, extension), item_id


def _library_fields(identity: TransferIdentity, address: str, media_type: str) -> dict[str, str]:
    if media_type == "video":
        fields = {"videoUrl": address, "taskId": identity.task_id, "type": identity.kind}
        if identity.kind == "face-swap":
            fields["mediaType"] = "video"
        return fields
    return {"imageUrl": address, "type": identity.kind}


def verify_published_object(blob, candidate: dict, metadata: dict[str, str]) -> str:
    generation = blob.generation
    if (
        type(generation) is not int or generation <= 0
        or type(blob.metageneration) is not int or blob.metageneration <= 0
        or blob.metadata != metadata or blob.content_type != candidate["mime"]
        or blob.size != candidate["size_bytes"] or blob.content_encoding
    ):
        raise PublicationError(PublicationCode.METADATA_CONFLICT)
    try:
        # Generation and metageneration preconditions apply to each range read.
        with blob.open("rb", chunk_size=VERIFY_CHUNK_BYTES, raw_download=True, if_generation_match=generation,
                       if_metageneration_match=blob.metageneration, timeout=_TIMEOUT, retry=None) as reader:
            sha256, crc32c = _hash(reader, candidate["size_bytes"])
    except (PublicationError, NotFound, PreconditionFailed):
        raise PublicationError(PublicationCode.OBJECT_CONFLICT) from None
    except Exception:
        raise PublicationError(PublicationCode.INFRASTRUCTURE) from None
    if (sha256, crc32c) != (candidate["sha256"], blob.crc32c):
        raise PublicationError(PublicationCode.OBJECT_CONFLICT)
    return str(generation)


class PrivateMediaPublisher:
    def __init__(self, bucket: Bucket, manifests: MediaTransferStore):
        self._bucket = bucket
        self._manifests = manifests

    @classmethod
    def from_runtime(cls):
        from app.services.firebase import bucket, db
        return cls(bucket, MediaTransferStore(db))

    def _load(self, path: str):
        blob = self._bucket.blob(path, chunk_size=VERIFY_CHUNK_BYTES)
        try:
            blob.reload(timeout=_TIMEOUT, retry=None)
        except NotFound:
            return None
        except Exception:
            raise PublicationError(PublicationCode.INFRASTRUCTURE) from None
        return blob

    def _verify(self, blob, candidate: dict, metadata: dict[str, str]) -> str:
        actual = blob.metadata
        if isinstance(actual, dict) and UPLOAD_METADATA in actual:
            upload_id = actual[UPLOAD_METADATA]
            if not isinstance(upload_id, str) or not re.fullmatch(r"[a-f0-9]{32}", upload_id):
                raise PublicationError(PublicationCode.METADATA_CONFLICT)
            metadata = {**metadata, UPLOAD_METADATA: upload_id}
        return verify_published_object(blob, candidate, metadata)

    def _position(self, identity, lease, index, source_digest, candidate):
        if identity.kind == "video-generation" or type(index) is not int or index < 0:
            raise PublicationError(PublicationCode.POSITION_INVALID)
        try:
            return self._manifests.pin_publication(identity, lease, index, source_digest, candidate)
        except LeaseLost:
            raise PublicationError(PublicationCode.LEASE_INVALID) from None
        except PositionRemoved:
            raise PublicationError(PublicationCode.REMOVED) from None
        except PublicationConflict:
            raise PublicationError(PublicationCode.OBJECT_CONFLICT) from None
        except TransferError:
            raise PublicationError(PublicationCode.POSITION_INVALID) from None
        except ManifestUnavailable:
            raise
        except Exception:
            raise PublicationError(PublicationCode.INFRASTRUCTURE) from None

    def _check_upload_allowed(self, identity, lease, index, candidate, upload_id):
        try:
            self._manifests.check_upload_allowed(
                identity, lease, index, candidate, upload_id=upload_id, bucket=self._bucket.name,
            )
        except LeaseLost:
            raise PublicationError(PublicationCode.LEASE_INVALID) from None
        except PositionRemoved:
            raise PublicationError(PublicationCode.REMOVED) from None
        except PublicationConflict:
            raise PublicationError(PublicationCode.OBJECT_CONFLICT) from None
        except LibraryConflict:
            raise PublicationError(PublicationCode.LIBRARY_CONFLICT) from None
        except TransferError:
            raise PublicationError(PublicationCode.POSITION_INVALID) from None
        except ManifestUnavailable:
            raise
        except Exception:
            raise PublicationError(PublicationCode.INFRASTRUCTURE) from None

    def publish(
        self, identity: TransferIdentity, lease: Lease, index: int, media: PreparedImage,
        *, source_digest: str,
    ) -> Publication:
        if not isinstance(media, PreparedImage) or media._stream.closed:
            raise PublicationError(PublicationCode.FILE_UNAVAILABLE)
        try:
            path, item_id = _destination(identity, index, media.validation.extension)
        except (TransferError, KeyError):
            raise PublicationError(PublicationCode.POSITION_INVALID) from None
        candidate = {
            "object_path": path, "library_item_id": item_id, "sha256": media.sha256,
            "mime": media.validation.mime, "size_bytes": media.validation.size_bytes,
        }
        position = self._position(identity, lease, index, source_digest, candidate)
        metadata = {"xia-publication": item_id, "xia-position": str(index)}
        blob = self._load(path)
        if blob is None:
            if position["state"] == "READY":
                raise PublicationError(PublicationCode.OBJECT_CONFLICT)
            upload_id = uuid4().hex
            self._check_upload_allowed(identity, lease, index, candidate, upload_id)
            blob = self._bucket.blob(path, chunk_size=VERIFY_CHUNK_BYTES)
            blob.metadata = {**metadata, UPLOAD_METADATA: upload_id}
            if identity.kind == "image-generation":
                blob.cache_control = "private, no-store, no-transform"
            confirmed = False
            try:
                blob.upload_from_file(
                    # None selects the resumable, chunked path even for small files.
                    media._stream, rewind=True, size=None,
                    content_type=media.validation.mime, if_generation_match=0,
                    # SDK checksum mode can delete on mismatch without our fencing.
                    # Verify actual GCS CRC32C and the generation-pinned bytes below.
                    checksum=None, timeout=_TIMEOUT, retry=None,
                )
                confirmed = True
            except (BadRequest, Forbidden):
                raise PublicationError(PublicationCode.UPLOAD_FAILED) from None
            except Exception:
                # Includes create precondition failure and an ambiguous response.
                pass
            finally:
                try:
                    self._manifests.note_upload_response(identity, lease, index, upload_id, confirmed=confirmed)
                except Exception:
                    logger.info("Media upload response not recorded")
            blob = self._load(path)
            if blob is None:
                raise PublicationError(PublicationCode.INCONCLUSIVE)
        if blob.crc32c != media.crc32c:
            raise PublicationError(PublicationCode.OBJECT_CONFLICT)
        return self._confirm(identity, lease, index, position, candidate, blob, metadata)

    def resume(
        self, identity: TransferIdentity, lease: Lease, index: int, *, source_digest: str,
    ) -> Publication:
        """Recover a completed upload from verified intent, without a local copy."""
        position = self._position(identity, lease, index, source_digest, None)
        candidate = position["publication_candidate"]
        blob = self._load(candidate["object_path"])
        if blob is None:
            code = PublicationCode.OBJECT_CONFLICT if position["state"] == "READY" else PublicationCode.INCONCLUSIVE
            raise PublicationError(code)
        metadata = {"xia-publication": candidate["library_item_id"], "xia-position": str(index)}
        return self._confirm(identity, lease, index, position, candidate, blob, metadata)

    def _confirm(self, identity, lease, index, position, candidate, blob, metadata):
        generation = self._verify(blob, candidate, metadata)
        proof = Publication(**candidate, object_generation=generation)
        if position["state"] == "READY" and position["publication"] != asdict(proof):
            raise PublicationError(PublicationCode.OBJECT_CONFLICT)

        address = (f"https://firebasestorage.googleapis.com/v0/b/{quote(self._bucket.name, safe='')}"
                   f"/o/{quote(proof.object_path, safe='')}")
        try:
            self._manifests.confirm_library_publication(
                identity, lease, index, proof, _library_fields(identity, address, "image"),
            )
        except LeaseLost:
            raise PublicationError(PublicationCode.LEASE_INVALID) from None
        except PositionRemoved:
            raise PublicationError(PublicationCode.REMOVED) from None
        except PublicationConflict:
            raise PublicationError(PublicationCode.OBJECT_CONFLICT) from None
        except LibraryConflict:
            raise PublicationError(PublicationCode.LIBRARY_CONFLICT) from None
        except TransferError:
            raise PublicationError(PublicationCode.POSITION_INVALID) from None
        except ManifestUnavailable:
            raise
        except Exception:
            raise PublicationError(PublicationCode.REGISTRATION_FAILED) from None
        return proof
