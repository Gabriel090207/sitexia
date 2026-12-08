import base64
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from threading import Lock
from unittest.mock import Mock

import google_crc32c
from google.api_core.exceptions import NotFound, PreconditionFailed

from app.services.image_validation import ValidatedImage
from app.services.media_download import DownloadedMedia
from app.services.media_publication import (
    PrivateMediaPublisher, PublicationCode, PublicationError, _destination, _library_fields, prepare_image,
)
from app.services.media_transfers import Lease, TransferIdentity

SOURCE = "a" * 64
IDENTITY = TransferIdentity("owner", "image-generation", "binding", "external/task")
DATA = b"example-image-bytes"


class SimulatedBucket:
    name = "fixture.invalid"

    def __init__(self):
        self.objects = {}
        self.requests = []
        self.reads = []
        self.lock = Lock()
        self.before_upload = lambda: None
        self.after_upload = lambda: None

    def blob(self, path, chunk_size):
        return SimulatedBlob(self, path, chunk_size)


class SimulatedBlob:
    def __init__(self, bucket, path, chunk_size):
        self.bucket, self.path, self.chunk_size = bucket, path, chunk_size

    def reload(self, **kwargs):
        try:
            data, mime, metadata, generation = self.bucket.objects[self.path]
        except KeyError:
            raise NotFound("fixture")
        self.generation = generation
        self.metageneration = 1
        self.metadata, self.content_type, self.size = metadata, mime, len(data)
        self.content_encoding = None
        self.crc32c = base64.b64encode(google_crc32c.value(data).to_bytes(4, "big")).decode()

    def upload_from_file(self, stream, **kwargs):
        self.bucket.requests.append(kwargs)
        self.bucket.before_upload()
        if kwargs["rewind"]:
            stream.seek(0)
        buffer = io.BytesIO()
        while chunk := stream.read(self.chunk_size):
            buffer.write(chunk)
        with self.bucket.lock:
            if self.path in self.bucket.objects and kwargs["if_generation_match"] == 0:
                raise PreconditionFailed("fixture")
            self.bucket.objects[self.path] = (buffer.getvalue(), kwargs["content_type"], self.metadata, 1)
        self.bucket.after_upload()

    def open(self, mode, **kwargs):
        self.bucket.reads.append(kwargs)
        return io.BytesIO(self.bucket.objects[self.path][0])


async def valid(media):
    return ValidatedImage("PNG", "image/png", "png", media.size_bytes, 1, 1, 1, 1)


def downloaded(directory, data=DATA):
    path = Path(directory) / "fixture"
    path.write_bytes(data)
    return DownloadedMedia(path, len(data), hashlib.sha256(data).hexdigest(), "image/ignored")


class PublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_upload_streams_verified_snapshot_and_reuses_object(self):
        bucket, store = SimulatedBucket(), Mock()
        store.pin_publication.return_value = {"state": "PROCESSING"}
        publisher = PrivateMediaPublisher(bucket, store)
        lease = Lease(IDENTITY.key, "worker", 1)
        with tempfile.TemporaryDirectory() as directory:
            media = downloaded(directory, DATA * 100_000)
            async with prepare_image(media, valid) as prepared:
                media.path.write_bytes(b"replacement")
                proof = publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE)
                self.assertEqual(publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE), proof)
        data, mime, metadata, generation = bucket.objects[proof.object_path]
        self.assertEqual(data, DATA * 100_000)
        self.assertEqual(proof.sha256, media.sha256)
        self.assertEqual(mime, "image/png")
        self.assertEqual(len(bucket.requests), 1)
        self.assertIsNone(bucket.requests[0]["size"])
        self.assertEqual(bucket.requests[0]["if_generation_match"], 0)
        self.assertNotIn("predefined_acl", bucket.requests[0])
        self.assertEqual(set(metadata), {"xia-publication", "xia-position", "xia-upload-attempt"})
        self.assertEqual(store.check_upload_allowed.call_args.kwargs,
                         {"upload_id": metadata["xia-upload-attempt"], "bucket": bucket.name})
        self.assertEqual(bucket.reads[0]["if_generation_match"], generation)
        self.assertTrue(bucket.reads[0]["raw_download"])

    async def test_changed_source_validation_and_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            media = downloaded(directory)
            media.path.write_bytes(b"x" * media.size_bytes)
            with self.assertRaisesRegex(PublicationError, "^integrity_mismatch$"):
                async with prepare_image(media, valid):
                    self.fail("unverified bytes")
            media.path.unlink()
            with self.assertRaisesRegex(PublicationError, "^file_unavailable$"):
                async with prepare_image(media, valid):
                    self.fail("missing bytes")

    async def test_create_precondition_reuses_concurrent_winner(self):
        bucket, store = SimulatedBucket(), Mock()
        store.pin_publication.return_value = {"state": "PROCESSING"}
        publisher = PrivateMediaPublisher(bucket, store)
        path, item_id = _destination(IDENTITY, 0, "png")

        def concurrent_create():
            bucket.objects[path] = (DATA, "image/png", {"xia-publication": item_id, "xia-position": "0"}, 25)

        bucket.before_upload = concurrent_create
        with tempfile.TemporaryDirectory() as directory:
            async with prepare_image(downloaded(directory), valid) as prepared:
                proof = publisher.publish(IDENTITY, Lease(IDENTITY.key, "worker", 1), 0, prepared,
                                          source_digest=SOURCE)
        self.assertEqual(proof.object_generation, "25")
        self.assertEqual(bucket.objects[path][-1], 25)

    async def test_inconclusive_upload_and_conflicts(self):
        bucket, store = SimulatedBucket(), Mock()
        store.pin_publication.return_value = {"state": "PROCESSING"}
        publisher = PrivateMediaPublisher(bucket, store)
        lease = Lease(IDENTITY.key, "worker", 1)
        with tempfile.TemporaryDirectory() as directory:
            async with prepare_image(downloaded(directory), valid) as prepared:
                def fault():
                    raise RuntimeError("sensitive fixture exception")
                bucket.before_upload = fault
                with self.assertRaisesRegex(PublicationError, "^publication_inconclusive$"):
                    publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE)
                store.confirm_library_publication.assert_not_called()
                bucket.before_upload = lambda: None
                bucket.after_upload = fault
                proof = publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE)
                _, mime, meta, generation = bucket.objects[proof.object_path]
                bucket.objects[proof.object_path] = (b"x" * len(DATA), mime, meta, generation)
                with self.assertRaisesRegex(PublicationError, "^object_conflict$"):
                    publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE)
                self.assertEqual(len(bucket.requests), 2)
                # Match CRC metadata artificially. The independently read SHA must still fail.
                original_blob = bucket.blob
                def forged_crc(*args, **kwargs):
                    blob = original_blob(*args, **kwargs)
                    reload = blob.reload
                    def load(**options):
                        reload(**options)
                        blob.crc32c = prepared.crc32c
                    blob.reload = load
                    return blob
                bucket.blob = forged_crc
                with self.assertRaisesRegex(PublicationError, "^object_conflict$"):
                    publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE)
                bucket.objects[proof.object_path] = (DATA, mime, {**meta, "firebaseStorageDownloadTokens": "fixture"}, generation)
                with self.assertRaisesRegex(PublicationError, "^metadata_conflict$"):
                    publisher.publish(IDENTITY, lease, 0, prepared, source_digest=SOURCE)

    def test_deterministic_isolation_and_video_schema(self):
        base = _destination(IDENTITY, 0, "png")
        self.assertEqual(base, _destination(IDENTITY, 0, "png"))
        for identity, index in (
            (IDENTITY, 1), (TransferIdentity("other", IDENTITY.kind, "binding", IDENTITY.task_id), 0),
            (TransferIdentity("owner", IDENTITY.kind, "binding", "another/task"), 0),
            (TransferIdentity("owner", "face-swap", "binding", IDENTITY.task_id), 0),
        ):
            self.assertNotEqual(base[0], _destination(identity, index, "png")[0])
            self.assertNotEqual(base[1], _destination(identity, index, "png")[1])
        video = TransferIdentity("owner", "video-generation", "binding", IDENTITY.task_id)
        self.assertEqual(_library_fields(video, "reference", "video"), {
            "videoUrl": "reference", "taskId": IDENTITY.task_id, "type": "video-generation",
        })
