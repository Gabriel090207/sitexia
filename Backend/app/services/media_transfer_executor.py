"""Image transfer execution. Share one instance per worker process."""
import asyncio
import logging
import random
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from time import monotonic
from typing import Protocol

from app.services.image_validation import ImageValidationError, ImageValidationPolicy
from app.services.image_validation_executor import ImageExecutionCode, ImageExecutionError, ImageExecutionPolicy, validate_image_isolated
from app.services.media_download import MediaDownloadError, MediaDownloadLimits, MediaOriginPolicy, download_media
from app.services.media_publication import PrivateMediaPublisher, PublicationCode, PublicationError, prepare_image
from app.services.media_transfer_threads import drained_thread
from app.services.media_transfers import (
    CaptureKind, CaptureProof, ContentConflict, Failure, LeaseLost, ManifestUnavailable, MediaTransferStore, TransferIdentity,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OriginEvidence:
    """One position in the observed list, with external identity only if verified."""
    position: int
    source_digest: str | None


@dataclass(frozen=True)
class ResolvedOrigin:
    url: str
    positions: tuple[OriginEvidence, ...]
    capture: CaptureProof | None = None


class OriginResolver(Protocol):
    async def __call__(self, identity: TransferIdentity, index: int) -> ResolvedOrigin | None:
        """Resolve an authorized reference and describe its evidence.

        ORIGINAL must refer to the exact in-memory observation, never a later
        query labeled with its ID. EXTERNAL attests immutable identity verified
        independently. RENEWED is only a candidate for a byte comparison.
        Return None when no path is available, or raise OriginUnavailable for
        a temporary lookup failure.
        """


class OriginUnavailable(Exception):
    pass


@dataclass(frozen=True)
class ExecutorLimits:
    jobs: int
    positions: int
    downloads: int
    validators: int
    publications: int
    temporary_bytes: int
    positions_per_run: int
    run_seconds: float
    lease_seconds: float
    renew_seconds: float

    def __post_init__(self):
        counts = (self.jobs, self.positions, self.downloads, self.validators, self.publications,
                  self.temporary_bytes, self.positions_per_run)
        if any(type(value) is not int or value < 1 for value in counts):
            raise ValueError("invalid transfer limits")
        if not 0.001 <= self.renew_seconds < self.lease_seconds / 2 or not 0 < self.run_seconds < float("inf"):
            raise ValueError("invalid transfer deadlines")
        if self.lease_seconds > 86400:
            raise ValueError("invalid lease duration")


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    initial_seconds: float = 5
    max_seconds: float = 120
    jitter: float = 0.25

    def __post_init__(self):
        if type(self.attempts) is not int or not 1 <= self.attempts <= 64:
            raise ValueError("invalid attempt limit")
        if not 0 < self.initial_seconds <= self.max_seconds <= 86400 or not 0 <= self.jitter <= 1:
            raise ValueError("invalid retry delay")

    def delay(self, attempt: int) -> timedelta:
        base = min(self.max_seconds, self.initial_seconds * 2 ** (attempt - 1))
        return timedelta(seconds=min(self.max_seconds, base * random.uniform(1 - self.jitter, 1 + self.jitter)))


class RunStatus(StrEnum):
    FINISHED = "finished"
    NOT_ACQUIRED = "not_acquired"
    LEASE_LOST = "lease_lost"
    DEADLINE = "deadline"
    INFRASTRUCTURE = "infrastructure"


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    published: int = 0
    recovered: int = 0
    failed: int = 0


class _PositionFailure(Exception):
    def __init__(self, category: Failure, retryable: bool):
        self.category = category
        self.retryable = retryable


class MediaTransferExecutor:
    def __init__(
        self, manifests: MediaTransferStore, publisher: PrivateMediaPublisher, resolver: OriginResolver, *,
        origin_policy: MediaOriginPolicy, download_limits: MediaDownloadLimits,
        validation: ImageValidationPolicy, isolation: ImageExecutionPolicy,
        limits: ExecutorLimits, retry: RetryPolicy = RetryPolicy(),
    ):
        self._store, self._publisher, self._resolver = manifests, publisher, resolver
        self._origin_policy, self._download_limits = origin_policy, download_limits
        self._validation, self._isolation = validation, isolation
        self._limits, self._retry = limits, retry
        # Reserve both the downloaded file and the private validation/upload snapshot.
        disk_slots = limits.temporary_bytes // (2 * download_limits.byte_limit)
        if disk_slots < 1:
            raise ValueError("temporary space cannot hold a transfer")
        self._jobs = asyncio.Semaphore(limits.jobs)
        self._positions = asyncio.Semaphore(min(limits.positions, disk_slots))
        self._downloads = asyncio.Semaphore(limits.downloads)
        self._validators = asyncio.Semaphore(limits.validators)
        self._publications = asyncio.Semaphore(limits.publications)
        self._ttl = timedelta(seconds=limits.lease_seconds)

    async def run(
        self, identity: TransferIdentity, executor_id: str, *, resolver: OriginResolver | None = None,
    ) -> RunResult:
        lease = None
        counts = [0, 0, 0]
        heartbeat = None
        lost = asyncio.Event()

        def acquire():
            nonlocal lease
            lease = self._store.acquire(identity, executor_id, self._ttl)
            return lease

        async def renew(work):
            while True:
                await asyncio.sleep(self._limits.renew_seconds)
                try:
                    await drained_thread(self._store.renew, identity, lease, self._ttl)
                except Exception:
                    lost.set()
                    work.cancel()
                    return

        async with self._jobs:
            try:
                async with asyncio.timeout(self._limits.run_seconds):
                    if not await drained_thread(acquire):
                        return RunResult(RunStatus.NOT_ACQUIRED)
                    logger.info("Media transfer acquired")
                    work = asyncio.create_task(self._process(identity, lease, counts, self._resolver if resolver is None else resolver))
                    heartbeat = asyncio.create_task(renew(work))
                    await work
                return RunResult(RunStatus.FINISHED, *counts)
            except LeaseLost:
                lost.set()
                return RunResult(RunStatus.LEASE_LOST, *counts)
            except asyncio.CancelledError:
                if not lost.is_set() or asyncio.current_task().cancelling():
                    raise
                return RunResult(RunStatus.LEASE_LOST, *counts)
            except TimeoutError:
                return RunResult(RunStatus.DEADLINE, *counts)
            except Exception:
                logger.warning("Media transfer infrastructure failure")
                return RunResult(RunStatus.INFRASTRUCTURE, *counts)
            finally:
                try:
                    if heartbeat is not None:
                        heartbeat.cancel()
                        # gather distinguishes cancellation of the heartbeat from cancellation of this run.
                        await asyncio.gather(heartbeat, return_exceptions=True)
                finally:
                    if lease is not None and not lost.is_set():
                        try:
                            await drained_thread(self._store.release, identity, lease)
                        except Exception:
                            logger.warning("Media transfer lease release not confirmed")
                    if lost.is_set():
                        logger.warning("Media transfer lease lost")

    async def _process(self, identity, lease, counts, resolver):
        positions = await drained_thread(
            self._store.eligible_positions, identity, lease, self._limits.positions_per_run,
        )
        for index, digest, media_type, resumable, attempts in positions:
            async with self._positions:
                # An already uploaded object can still be confirmed at the processing limit.
                # This path cannot download, validate or upload again.
                resume_only = resumable and attempts >= self._retry.attempts
                if not await drained_thread(
                    self._store.start_position, identity, lease, index, max_attempts=self._retry.attempts, resume_only=resume_only,
                ):
                    counts[2] += 1
                    continue
                try:
                    recovered = await self._position(identity, lease, index, digest, media_type, resumable, resolver, resume_only=resume_only)
                except ManifestUnavailable:
                    # A failed response may hide a committed confirmation. Count
                    # only after observing READY, otherwise leave evidence for recovery.
                    current = await drained_thread(self._store.get, identity)
                    if current and current["positions"][index]["state"] == "READY":
                        counts[int(resumable)] += 1
                        continue
                    raise
                except _PositionFailure as failure:
                    # An inconclusive Firestore response may have committed the item.
                    if failure.category == Failure.PUBLICATION_FAILED and failure.retryable:
                        current = await drained_thread(self._store.get, identity)
                        if current["positions"][index]["state"] == "READY":
                            counts[1] += 1
                            continue
                    attempt = attempts if resume_only else attempts + 1
                    delay = self._retry.delay(attempt) if failure.retryable and attempt < self._retry.attempts else None
                    await drained_thread(
                        self._store.fail_position, identity, lease, index, failure.category, retry_after=delay,
                    )
                    logger.info("Media position failed category=%s attempt=%d", failure.category.value, attempt)
                    counts[2] += 1
                else:
                    counts[int(recovered)] += 1
                    logger.info("Media position completed recovered=%s attempt=%d", recovered,
                                attempts if resume_only else attempts + 1)

    async def _position(self, identity, lease, index, digest, media_type, resumable, resolver, *, resume_only=False) -> bool:
        if identity.kind == "video-generation" or media_type == "video":
            raise _PositionFailure(Failure.UNSUPPORTED_MEDIA, False)
        try:
            if resumable:
                try:
                    async with self._publications:
                        start = monotonic()
                        await drained_thread(self._publisher.resume, identity, lease, index, source_digest=digest)
                        logger.info("Media publication recovered seconds=%.3f", monotonic() - start)
                    return True
                except PublicationError as error:
                    if resume_only or error.code != PublicationCode.INCONCLUSIVE:
                        raise

            manifest = await drained_thread(self._store.get, identity)
            item = manifest["positions"][index]
            known_content = self._store.content_identity(item)
            expected = tuple(OriginEvidence(item["position"], item["source_digest"]) for item in manifest["intent"])
            try:
                origin = await resolver(identity, index)
            except OriginUnavailable:
                raise _PositionFailure(Failure.SOURCE_UNAVAILABLE, True) from None
            except Exception:
                raise _PositionFailure(Failure.TRANSFER_INFRASTRUCTURE, True) from None
            if not isinstance(origin, ResolvedOrigin) or origin.positions != expected or not isinstance(origin.url, str):
                raise _PositionFailure(Failure.SOURCE_IDENTITY, False)
            if not self._store.capture_authorized(item, origin.capture):
                legacy_candidate = manifest["schema_version"] == 1 and origin.capture is None
                renewed = isinstance(origin.capture, CaptureProof) and origin.capture.kind is CaptureKind.RENEWED
                if known_content is None or not (legacy_candidate or renewed):
                    raise _PositionFailure(Failure.SOURCE_IDENTITY, False)

            async with AsyncExitStack() as stack:
                async with self._downloads:
                    start = monotonic()
                    media = await stack.enter_async_context(download_media(
                        origin.url, policy=self._origin_policy, limits=self._download_limits,
                    ))
                    logger.info("Media downloaded bytes=%d seconds=%.3f", media.size_bytes, monotonic() - start)
                await drained_thread(
                    self._store.establish_content, identity, lease, index, media.sha256, media.size_bytes,
                    capture=origin.capture,
                )
                validation_error = None

                async def validate(snapshot):
                    nonlocal validation_error
                    try:
                        async with self._validators:
                            start = monotonic()
                            result = await validate_image_isolated(
                                snapshot, validation=self._validation, execution=self._isolation,
                            )
                            logger.info("Media validation completed seconds=%.3f", monotonic() - start)
                            return result
                    except (ImageValidationError, ImageExecutionError) as error:
                        validation_error = error
                        raise

                try:
                    async with prepare_image(media, validate) as prepared:
                        async with self._publications:
                            start = monotonic()
                            await drained_thread(
                                self._publisher.publish, identity, lease, index, prepared, source_digest=digest,
                            )
                            logger.info("Media publication completed seconds=%.3f", monotonic() - start)
                except PublicationError:
                    if validation_error is not None:
                        raise validation_error from None
                    raise
            return False
        except ContentConflict:
            raise _PositionFailure(Failure.CONTENT_MISMATCH, False) from None
        except MediaDownloadError as error:
            raise _PositionFailure(Failure.SOURCE_UNAVAILABLE, error.retryable) from None
        except ImageValidationError:
            raise _PositionFailure(Failure.INVALID_MEDIA, False) from None
        except ImageExecutionError as error:
            timeout = error.code == ImageExecutionCode.TIMEOUT
            exhausted = error.code in {ImageExecutionCode.RESOURCE_LIMIT_EXCEEDED, ImageExecutionCode.OUTPUT_LIMIT_EXCEEDED}
            category = Failure.VALIDATION_TIMEOUT if timeout else Failure.TRANSFER_INFRASTRUCTURE
            raise _PositionFailure(category, not exhausted) from None
        except PublicationError as error:
            if error.code == PublicationCode.LEASE_INVALID:
                raise LeaseLost("lease invalid") from None
            category = Failure.INVALID_MEDIA if error.code == PublicationCode.INTEGRITY else Failure.PUBLICATION_FAILED
            raise _PositionFailure(category, error.code.retryable) from None
