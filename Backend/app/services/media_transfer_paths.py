"""Stable names shared by the managed-media writer and readers."""
import hashlib

COLLECTION = "media_transfers"
MANAGED_INDEX = "managed_media_items"
SCHEMA_VERSION = 2
RESULT_FOLDERS = {"face-swap": "swaps", "image-generation": "images", "video-generation": "videos"}


def managed_item_id(manifest_key: str, index: int) -> str:
    digest = hashlib.sha256(f"xia-library-v1:{manifest_key}:{index}".encode("ascii")).hexdigest()
    return f"xia-media-{digest}"


def managed_object_path(uid: str, kind: str, item_id: str, extension: str) -> str:
    return f"users/{uid}/{RESULT_FOLDERS[kind]}/managed/{item_id}.{extension}"
