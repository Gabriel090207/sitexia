"""Resolve library addresses and prove the identity of backend-managed results."""
from dataclasses import dataclass
import re
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException

from app.services.media_transfer_paths import (
    COLLECTION, MANAGED_INDEX, SCHEMA_VERSION, managed_item_id, managed_object_path,
)

_MANAGED_FILENAME = re.compile(r"(xia-media-[0-9a-f]{64})\.([a-z0-9]{1,10})")


def _unauthorized():
    return HTTPException(403, "Referência de arquivo não autorizada.")


def _inconsistent():
    return HTTPException(409, "Referência do resultado inconsistente.")


def authorize_result_path(file_url: str, uid: str, bucket_name: str) -> str:
    """Library URLs are client-written; enforce bucket and owner independently."""
    try:
        if (not isinstance(file_url, str) or "#" in file_url
                or any(ord(c) <= 32 or ord(c) == 127 for c in file_url)):
            raise ValueError
        parsed = urlsplit(file_url)
        prefix = f"/v0/b/{bucket_name}/o/"
        if (parsed.scheme != "https" or parsed.netloc != "firebasestorage.googleapis.com"
                or not parsed.path.startswith(prefix) or parsed.fragment):
            raise ValueError
        path = unquote(parsed.path[len(prefix):], errors="strict")
        parts = path.split("/")
        if (len(parts) < 4 or parts[:2] != ["users", uid]
                or parts[2] not in {"swaps", "images", "videos"}
                or any(part in {"", ".", ".."} for part in parts)
                or any(c in path for c in ("\\", "%"))
                or any(ord(c) < 32 or ord(c) == 127 for c in path)):
            raise ValueError
        return path
    except (ValueError, UnicodeError):
        raise _unauthorized() from None


@dataclass(frozen=True)
class ManagedLibraryObject:
    uid: str
    manifest_key: str
    position: int
    object_path: str
    object_generation: str
    sha256: str
    mime: str
    size_bytes: int
    library_item_id: str

    def verify_blob(self, blob):
        if (str(blob.generation) != self.object_generation
                or type(blob.size) is not int or blob.size != self.size_bytes
                or blob.content_type != self.mime or blob.content_encoding):
            raise _inconsistent()


def _lookup(db, collection, identifier):
    try:
        return db.collection(collection).document(identifier).get().to_dict()
    except Exception:
        raise HTTPException(503, "Não foi possível consultar o resultado.") from None


def managed_link_identity(link, uid, item_id):
    if not isinstance(link, dict) or link.get("uid") != uid:
        raise _inconsistent()
    key, index = link.get("manifest_key"), link.get("position")
    if (not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key)
            or type(index) is not int or index < 0 or managed_item_id(key, index) != item_id):
        raise _inconsistent()
    return key, index


def verified_managed_publication(manifest, uid, key, index, item_id, *, removed=False):
    """Validate the canonical proof in either a live record or a deletion tombstone."""
    try:
        if (manifest["uid"] != uid or manifest["key"] != key
                or manifest["schema_version"] not in (1, SCHEMA_VERSION)
                or not index < manifest["total"]):
            raise _inconsistent()
        position = manifest["positions"][index]
        if position["position"] != index:
            raise _inconsistent()
        if not removed and position["state"] == "REMOVED":
            raise HTTPException(404, "Resultado não encontrado.")
        if position["state"] != ("REMOVED" if removed else "READY"):
            raise _inconsistent()
        proof = ManagedLibraryObject(uid, key, index, **position["publication"])
        filename = _MANAGED_FILENAME.fullmatch(proof.object_path.rsplit("/", 1)[-1])
        candidate = position["publication_candidate"]
        content = position.get("content_evidence")
        if (filename is None or filename[1] != item_id
                or proof.object_path != managed_object_path(uid, manifest["kind"], item_id, filename[2])
                or proof.library_item_id != item_id
                or not re.fullmatch(r"[a-f0-9]{64}", proof.sha256)
                or not re.fullmatch(r"[1-9][0-9]{0,19}", proof.object_generation)
                or type(proof.size_bytes) is not int or proof.size_bytes <= 0
                or not isinstance(proof.mime, str) or not proof.mime
                or candidate != {field: value for field, value in position["publication"].items()
                                 if field != "object_generation"}
                or manifest["schema_version"] == SCHEMA_VERSION and (
                    content["algorithm"] != "sha256" or content["sha256"] != proof.sha256
                    or content["size_bytes"] != proof.size_bytes
                )):
            raise _inconsistent()
    except (AttributeError, KeyError, IndexError, TypeError):
        raise _inconsistent() from None
    return proof


def verify_managed_library_record(item, bucket_name, kind, proof):
    if not isinstance(item, dict) or item.get("type") != kind:
        raise _inconsistent()
    references = [item[field] for field in ("imageUrl", "videoUrl") if item.get(field)]
    if not references:
        raise _inconsistent()
    if any(authorize_result_path(value, proof.uid, bucket_name) != proof.object_path for value in references):
        raise HTTPException(409, "Referência do resultado ambígua.")


def resolve_managed_library_object(
    db, uid: str, item_id: str, item: dict, path: str, bucket_name: str,
) -> ManagedLibraryObject | None:
    """Resolve an already owner-validated path. Legacy reads require no extra I/O."""
    parts = path.split("/")
    reserved = item_id.startswith("xia-media-")
    if len(parts) < 4 or parts[:2] != ["users", uid] or parts[2] not in {"swaps", "images", "videos"}:
        raise _unauthorized()
    if parts[3] != "managed":
        if reserved:
            raise _inconsistent()
        return None

    filename = _MANAGED_FILENAME.fullmatch(parts[4]) if len(parts) == 5 else None
    if filename is None or filename[1] != item_id:
        raise _unauthorized()
    link = _lookup(db, MANAGED_INDEX, item_id)
    key, index = managed_link_identity(link, uid, item_id)
    manifest = _lookup(db, COLLECTION, key)
    proof = verified_managed_publication(manifest, uid, key, index, item_id)
    if proof.object_path != path:
        raise _inconsistent()
    verify_managed_library_record(item, bucket_name, manifest["kind"], proof)
    return proof
