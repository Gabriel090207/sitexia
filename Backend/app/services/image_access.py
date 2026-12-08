"""Private, generation-bound access grants for official managed images."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
import logging
import re
from threading import BoundedSemaphore
from urllib.parse import parse_qs, unquote, urlsplit

from fastapi import HTTPException
from google.api_core.exceptions import NotFound, PreconditionFailed

from app.services.firestore_transactions import isolated_transactional
from app.services.image_validation import image_extension
from app.services.media_transfer_paths import COLLECTION, MANAGED_INDEX
from app.services.storage_results import (
    ManagedLibraryObject, managed_link_identity, verified_managed_publication, verify_managed_library_record,
)

logger = logging.getLogger(__name__)
ACCESS_SECONDS = 300
MAX_BATCH_ITEMS = 10
_TIMEOUT = 10
_XML_HOST = "storage.googleapis.com"
_SIGNING_SLOTS = BoundedSemaphore(4)
_OFFICIAL_ID = re.compile(r"xia-media-[0-9a-f]{64}")
_CACHE_DIRECTIVES = {"private", "no-store", "no-cache", "max-age=0", "s-maxage=0", "must-revalidate", "no-transform"}
_UNAVAILABLE_POSITIONS = {"PENDING", "PROCESSING", "RETRYABLE", "UNAVAILABLE", "REMOVED"}


class ImageAccessCode(StrEnum):
    INVALID_ITEM_ID = "image_access_invalid_item_id"
    INVALID_BATCH = "image_access_invalid_batch"
    NOT_FOUND = "image_access_not_found"
    INCONSISTENT = "image_access_inconsistent"
    UNAVAILABLE = "image_access_unavailable"


_ERROR_STATUS = {
    ImageAccessCode.INVALID_ITEM_ID: 400,
    ImageAccessCode.INVALID_BATCH: 400,
    ImageAccessCode.NOT_FOUND: 404,
    ImageAccessCode.INCONSISTENT: 409,
    ImageAccessCode.UNAVAILABLE: 503,
}


class ImageAccessError(Exception):
    def __init__(self, code: ImageAccessCode):
        self.code = code
        self.status_code = _ERROR_STATUS[code]
        super().__init__(code.value)


@dataclass(frozen=True)
class ImageAccess:
    item_id: str
    url: str = field(repr=False)
    expires_at: datetime
    mime_type: str


@dataclass(frozen=True)
class ImageAccessFailure:
    item_id: str
    status_code: int
    code: ImageAccessCode


def _failure(item_id: str, code: ImageAccessCode) -> ImageAccessFailure:
    return ImageAccessFailure(item_id, _ERROR_STATUS[code], code)


def _safe_identifier(value: str) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable()
            and not any(character.isspace() or character in "/\\?#%" for character in value)
            and value not in {".", ".."})


def _check_identifier(item_id: str) -> ImageAccessCode | None:
    if not _safe_identifier(item_id) or (item_id.startswith("xia-media-") and not _OFFICIAL_ID.fullmatch(item_id)):
        return ImageAccessCode.INVALID_ITEM_ID
    if not _OFFICIAL_ID.fullmatch(item_id):
        return ImageAccessCode.NOT_FOUND
    return None


def _check_link(uid, item_id, item, link):
    if item is None or (isinstance(link, dict) and link.get("uid") not in (None, uid)):
        raise ImageAccessError(ImageAccessCode.NOT_FOUND)
    try:
        key, position = managed_link_identity(link, uid, item_id)
    except HTTPException:
        raise ImageAccessError(ImageAccessCode.INCONSISTENT) from None
    if link.get("deletion") is not None:
        raise ImageAccessError(ImageAccessCode.NOT_FOUND)
    return key, position


def _proof(uid, item_id, item, manifest, key, position, bucket_name):
    try:
        if (
            not isinstance(manifest, dict) or manifest.get("kind") != "image-generation"
            or type(manifest.get("schema_version")) is not int
            or type(manifest.get("total")) is not int or not 0 <= position < manifest["total"]
        ):
            raise ImageAccessError(ImageAccessCode.INCONSISTENT)
        recorded = manifest["positions"][position]
        if (manifest.get("key") != key or manifest.get("uid") != uid
                or type(recorded.get("position")) is not int or recorded["position"] != position):
            raise ImageAccessError(ImageAccessCode.INCONSISTENT)
        if recorded.get("state") in _UNAVAILABLE_POSITIONS:
            raise ImageAccessError(ImageAccessCode.NOT_FOUND)
        if recorded.get("media_type") != "image" or not isinstance(item, dict) or not item.get("imageUrl"):
            raise ImageAccessError(ImageAccessCode.INCONSISTENT)
        proof = verified_managed_publication(manifest, uid, key, position, item_id)
        extension = image_extension(proof.mime)
        if extension is None or not proof.object_path.endswith(f".{extension}"):
            raise ImageAccessError(ImageAccessCode.INCONSISTENT)
        verify_managed_library_record(item, bucket_name, manifest["kind"], proof)
        return proof
    except (HTTPException, AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise ImageAccessError(ImageAccessCode.INCONSISTENT) from None


def _read_proofs(db, bucket_name: str, uid: str, item_ids: list[str]) -> dict[str, ManagedLibraryObject | ImageAccessFailure]:
    @isolated_transactional
    def read(transaction):
        library = db.collection("users").document(uid).collection("swaps")
        index = db.collection(MANAGED_INDEX)
        manifests = db.collection(COLLECTION)
        references = {item_id: (library.document(item_id), index.document(item_id)) for item_id in item_ids}
        docs = {
            snapshot.reference.path: snapshot.to_dict()
            for snapshot in db.get_all(
                [ref for refs in references.values() for ref in refs], transaction=transaction, timeout=_TIMEOUT, retry=None,
            )
        }
        bindings = {}
        results = {}
        for item_id, (item_ref, link_ref) in references.items():
            item = docs.get(item_ref.path)
            try:
                key, position = _check_link(uid, item_id, item, docs.get(link_ref.path))
            except ImageAccessError as error:
                results[item_id] = _failure(item_id, error.code)
            else:
                bindings[item_id] = (item, key, position)

        manifest_docs = {}
        if bindings:
            unique_keys = dict.fromkeys(key for _, key, _ in bindings.values())
            manifest_docs = {
                snapshot.id: snapshot.to_dict()
                for snapshot in db.get_all(
                    [manifests.document(key) for key in unique_keys], transaction=transaction, timeout=_TIMEOUT, retry=None,
                )
            }

        for item_id, (item, key, position) in bindings.items():
            try:
                results[item_id] = _proof(uid, item_id, item, manifest_docs.get(key), key, position, bucket_name)
            except ImageAccessError as error:
                results[item_id] = _failure(item_id, error.code)
        return results

    try:
        return read(db.transaction(read_only=True, max_attempts=1))
    except Exception as error:
        logger.warning("Managed image lookup failed errorType=%s", type(error).__name__)
        return {item_id: _failure(item_id, ImageAccessCode.UNAVAILABLE) for item_id in item_ids}


def _live_blob(bucket, proof: ManagedLibraryObject):
    try:
        # A fresh unversioned handle checks the live object, not an older retained version.
        blob = bucket.blob(proof.object_path)
        blob.reload(if_generation_match=int(proof.object_generation), timeout=_TIMEOUT, retry=None)
    except NotFound:
        raise ImageAccessError(ImageAccessCode.NOT_FOUND) from None
    except PreconditionFailed:
        raise ImageAccessError(ImageAccessCode.INCONSISTENT) from None
    except Exception as error:
        logger.warning("Managed image metadata lookup failed errorType=%s", type(error).__name__)
        raise ImageAccessError(ImageAccessCode.UNAVAILABLE) from None
    try:
        proof.verify_blob(blob)
        cache = blob.cache_control
        directives = {directive.strip().lower() for directive in cache.split(",")} if isinstance(cache, str) else set()
        metadata = blob.metadata
        if (
            "no-store" not in directives or not directives <= _CACHE_DIRECTIVES
            or (metadata is not None and (
                not isinstance(metadata, dict) or metadata.get("firebaseStorageDownloadTokens")
            ))
        ):
            raise ImageAccessError(ImageAccessCode.INCONSISTENT)
    except (HTTPException, AttributeError, TypeError, ValueError):
        raise ImageAccessError(ImageAccessCode.INCONSISTENT) from None
    return blob


@contextmanager
def _gcs_slot():
    if not _SIGNING_SLOTS.acquire(blocking=False):
        raise ImageAccessError(ImageAccessCode.UNAVAILABLE)
    try:
        yield
    finally:
        _SIGNING_SLOTS.release()


def _signed_expiry(url: str, bucket_name: str, proof: ManagedLibraryObject) -> datetime:
    parts = urlsplit(url)
    query = parse_qs(parts.query, keep_blank_values=True)
    if (
        parts.scheme != "https" or parts.netloc != _XML_HOST or parts.fragment
        or unquote(parts.path, errors="strict") != f"/{bucket_name}/{proof.object_path}"
        or query.get("generation") != [proof.object_generation]
        or query.get("response-content-type") != [proof.mime]
        or query.get("response-content-disposition") != ["inline"]
        or query.get("X-Goog-Algorithm") != ["GOOG4-RSA-SHA256"]
        or query.get("X-Goog-Expires") != [str(ACCESS_SECONDS)]
    ):
        raise ValueError("invalid signing response")
    signature, = query["X-Goog-Signature"]
    if not signature:
        raise ValueError("invalid signing response")
    issued, = query["X-Goog-Date"]
    return datetime.strptime(issued, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC) + timedelta(seconds=ACCESS_SECONDS)


def _create_grant(bucket, item_id: str, proof: ManagedLibraryObject) -> ImageAccess:
    with _gcs_slot():
        blob = _live_blob(bucket, proof)
        try:
            url = blob.generate_signed_url(
                version="v4", expiration=ACCESS_SECONDS, method="GET", generation=proof.object_generation,
                response_type=proof.mime, response_disposition="inline", scheme="https",
                api_access_endpoint=f"https://{_XML_HOST}",
            )
            expires = _signed_expiry(url, bucket.name, proof)
        except Exception as error:
            logger.warning("Managed image signing failed errorType=%s", type(error).__name__)
            raise ImageAccessError(ImageAccessCode.UNAVAILABLE) from None
        return ImageAccess(item_id, url, expires, proof.mime)


def _runtime(db, bucket):
    try:
        if db is None or bucket is None:
            from app.services import firebase
            db = firebase.db if db is None else db
            bucket = firebase.bucket if bucket is None else bucket
        bucket_name = bucket.name
        if not isinstance(bucket_name, str) or not bucket_name:
            raise ValueError("invalid private bucket")
        return db, bucket, bucket_name
    except Exception as error:
        logger.warning("Managed image access initialization failed errorType=%s", type(error).__name__)
        raise ImageAccessError(ImageAccessCode.UNAVAILABLE) from None


def create_image_access_batch(
    uid: str, item_ids: list[str], *, db=None, bucket=None,
) -> list[ImageAccess | ImageAccessFailure]:
    """Authorize independently in order, sharing bounded Firestore reads of official records."""
    if not _safe_identifier(uid):
        raise ImageAccessError(ImageAccessCode.INVALID_ITEM_ID)
    if (not isinstance(item_ids, list) or not 1 <= len(item_ids) <= MAX_BATCH_ITEMS
            or not all(isinstance(item_id, str) for item_id in item_ids)):
        raise ImageAccessError(ImageAccessCode.INVALID_BATCH)

    candidates = []
    results = {}
    for item_id in dict.fromkeys(item_ids):
        code = _check_identifier(item_id)
        if code is ImageAccessCode.INVALID_ITEM_ID:
            raise ImageAccessError(code)
        if code is None:
            candidates.append(item_id)
        else:
            results[item_id] = _failure(item_id, code)

    if candidates:
        db, bucket, bucket_name = _runtime(db, bucket)
        proofs = _read_proofs(db, bucket_name, uid, candidates)
        grants = {}
        for item_id, proof in proofs.items():
            if isinstance(proof, ImageAccessFailure):
                results[item_id] = proof
                continue
            try:
                grants[item_id] = _create_grant(bucket, item_id, proof)
            except ImageAccessError as error:
                results[item_id] = _failure(item_id, error.code)

        # Check all live generations after signing, including early items in a batch.
        for item_id in tuple(grants):
            try:
                with _gcs_slot():
                    _live_blob(bucket, proofs[item_id])
            except ImageAccessError as error:
                results[item_id] = _failure(item_id, error.code)
                del grants[item_id]

        if grants:
            # Never put GCS calls or signing in a retryable Firestore transaction.
            checked = _read_proofs(db, bucket_name, uid, list(grants))
            now = datetime.now(UTC)
            for item_id, grant in grants.items():
                proof = checked[item_id]
                if isinstance(proof, ImageAccessFailure):
                    results[item_id] = proof
                elif proof != proofs[item_id]:
                    results[item_id] = _failure(item_id, ImageAccessCode.INCONSISTENT)
                elif grant.expires_at <= now:
                    results[item_id] = _failure(item_id, ImageAccessCode.UNAVAILABLE)
                else:
                    results[item_id] = grant

    return [results[item_id] for item_id in item_ids]


def create_image_access(uid: str, item_id: str, *, db=None, bucket=None) -> ImageAccess:
    code = _check_identifier(item_id)
    if code is not None:
        raise ImageAccessError(code)
    result = create_image_access_batch(uid, [item_id], db=db, bucket=bucket)[0]
    if isinstance(result, ImageAccessFailure):
        raise ImageAccessError(result.code)
    return result
