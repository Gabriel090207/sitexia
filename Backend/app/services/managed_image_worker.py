"""Bounded internal cycle for managed image work. Called explicitly by a supervisor."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from time import monotonic
from uuid import uuid4

from app.services import generation_credits
from app.services.image_validation import ImageValidationPolicy
from app.services.image_validation_executor import ImageExecutionPolicy
from app.services.image_work_queue import ImageWorkQueue, WorkCandidate, WorkLeaseLost, WorkQueueUnavailable
from app.services.managed_image_transfer import ManagedImageTransfers, ObservationError
from app.services.media_download import MediaDownloadLimits, MediaOriginPolicy
from app.services.media_publication import PrivateMediaPublisher
from app.services.media_transfer_executor import ExecutorLimits, MediaTransferExecutor, RetryPolicy, RunResult, RunStatus
from app.services.media_transfer_threads import drained_thread
from app.services.media_transfers import MediaTransferStore

_MAX_FAILURES = 8
_DISPATCH_BACKOFF = RetryPolicy(attempts=_MAX_FAILURES, initial_seconds=10, max_seconds=300)
_POLL_DELAY = timedelta(seconds=20)


@dataclass(frozen=True)
class WorkRun:
    work_id: str
    outcome: str
    transfer: RunResult | None = None


@dataclass(frozen=True)
class CycleResult:
    results: tuple[WorkRun, ...] = ()
    next_cursor: WorkCandidate | None = None
    status: str = "finished"


@dataclass(frozen=True)
class _Schedule:
    outcome: str
    delay: timedelta | None = None
    not_before: datetime | None = None
    failures: int = 0
    transfer: RunResult | None = None


@dataclass(frozen=True)
class _Progress:
    outcome: str
    next_at: datetime | None
    read_at: datetime
    pending: int


def _project(manifest, now):
    positions = manifest["positions"]
    lease = manifest["lease"]
    expiry = lease["expires_at"] if lease else now
    pending = [item for item in positions if item["state"] in {"PENDING", "RETRYABLE", "PROCESSING"}]
    times = [now if item["state"] == "PROCESSING" else item["available_at"] for item in pending]
    next_at = max(expiry, min(times)) if times else None
    state = manifest["state"]
    outcome = "awaiting_transfer" if state == "QUEUED" else state.lower()
    return _Progress(outcome, next_at, now, sum(item["state"] == "PENDING" for item in pending))


async def _unused_resolver(identity, index):
    return None


class ManagedImageWorker:
    """Keep one instance per process/event loop to enforce local resource limits."""

    def __init__(
        self, *, bucket, download_limits: MediaDownloadLimits, validation: ImageValidationPolicy,
        isolation: ImageExecutionPolicy, limits: ExecutorLimits, origin_policy: MediaOriginPolicy = MediaOriginPolicy(),
        retry: RetryPolicy = RetryPolicy(), executor_id: str | None = None,
        work_lease_seconds: float = 60, work_renew_seconds: float = 15,
    ):
        if not 0 < work_renew_seconds < work_lease_seconds / 2 or not 0 < work_lease_seconds <= 86400:
            raise ValueError("invalid work lease timing")
        if executor_id is not None and (not isinstance(executor_id, str) or not executor_id.isascii()
                                        or not 0 < len(executor_id) <= 128
                                        or any(not (c.isalnum() or c in "-_") for c in executor_id)):
            raise ValueError("invalid work executor")
        db = generation_credits.db
        self._queue = ImageWorkQueue(db)
        self._observer = ManagedImageTransfers(origin_policy)
        self._store = MediaTransferStore(db)
        self._executor = MediaTransferExecutor(
            self._store, PrivateMediaPublisher(bucket, self._store), _unused_resolver, origin_policy=origin_policy,
            download_limits=download_limits, validation=validation, isolation=isolation, limits=limits, retry=retry,
        )
        # Each job processes one position at a time. Reserve one slot in every
        # downstream stage before asking the provider for an original observation.
        self._capacity = min(limits.jobs, limits.positions, limits.downloads, limits.validators,
                             limits.publications, limits.temporary_bytes // (2 * download_limits.byte_limit))
        self._admission = asyncio.Semaphore(self._capacity)
        self._configured = bool(origin_policy.allowed_hosts and origin_policy.allowed_ports)
        self._executor_id = executor_id or "image-work-" + uuid4().hex
        self._lease_ttl = timedelta(seconds=work_lease_seconds)
        self._renew_seconds = work_renew_seconds

    async def run_once(
        self, *, limit: int = 20, concurrency: int = 2, start_seconds: float = 30,
        after: WorkCandidate | None = None, stop: asyncio.Event | None = None,
    ) -> CycleResult:
        """Read a page, admit bounded work and drain admitted work on shutdown."""
        if (type(limit) is not int or not 1 <= limit <= 100
                or type(concurrency) is not int or not 1 <= concurrency <= 100
                or type(start_seconds) not in (int, float) or not isfinite(start_seconds)
                or not 0 < start_seconds <= 3600):
            raise ValueError("invalid image work cycle limits")
        if not self._configured:
            # No deployments have an inferred allowlist. Preserve all scheduled
            # work, including publication evidence, until trusted configuration.
            return CycleResult(next_cursor=after, status="origins_unconfigured")
        if stop is not None and stop.is_set():
            return CycleResult(next_cursor=after, status="paused")
        deadline = monotonic() + start_seconds
        try:
            candidates = await drained_thread(self._queue.discover, limit, after=after)
        except WorkQueueUnavailable:
            return CycleResult(next_cursor=after, status="discovery_unavailable")

        entries = iter(enumerate(candidates))
        considered = {}

        async def lane():
            while monotonic() < deadline and (stop is None or not stop.is_set()):
                try:
                    async with asyncio.timeout(max(0, deadline - monotonic())):
                        await self._admission.acquire()
                except TimeoutError:
                    return
                try:
                    if monotonic() >= deadline or (stop is not None and stop.is_set()):
                        return
                    entry = next(entries, None)
                    if entry is None:
                        return
                    index, candidate = entry
                    considered[index] = await self._run(candidate)
                finally:
                    self._admission.release()

        async with asyncio.TaskGroup() as group:
            for _ in range(min(concurrency, self._capacity, len(candidates))):
                group.create_task(lane())
        results = tuple(considered[i] for i in sorted(considered))
        paused = len(results) < len(candidates)
        cursor = (candidates[len(results) - 1] if results else after) if paused or len(candidates) == limit else None
        return CycleResult(results, cursor, "paused" if paused else "finished")

    async def _run(self, candidate):
        work_id = candidate.work_id
        try:
            lease = await drained_thread(self._queue.acquire, candidate, self._executor_id, self._lease_ttl)
        except WorkQueueUnavailable:
            return WorkRun(work_id, "acquisition_unconfirmed")
        if lease is None:
            return WorkRun(work_id, "not_acquired")

        work = asyncio.create_task(self._process(lease))
        lost = asyncio.Event()

        async def renew():
            while True:
                await asyncio.sleep(self._renew_seconds)
                try:
                    await drained_thread(self._queue.renew, lease, self._lease_ttl)
                except (WorkLeaseLost, WorkQueueUnavailable):
                    lost.set()
                    work.cancel()
                    return

        heartbeat = asyncio.create_task(renew())
        try:
            schedule = await work
        except WorkLeaseLost:
            return WorkRun(work_id, "lease_lost")
        except asyncio.CancelledError:
            if lost.is_set() and not asyncio.current_task().cancelling():
                return WorkRun(work_id, "lease_lost")
            raise
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

        if lost.is_set():
            return WorkRun(work_id, "lease_lost")
        try:
            await drained_thread(
                self._queue.finish, lease, delay=schedule.delay, outcome=schedule.outcome,
                failures=schedule.failures, not_before=schedule.not_before,
            )
        except WorkLeaseLost:
            return WorkRun(work_id, "lease_lost", schedule.transfer)
        except WorkQueueUnavailable:
            return WorkRun(work_id, "progress_unconfirmed", schedule.transfer)
        return WorkRun(work_id, schedule.outcome, schedule.transfer)

    @staticmethod
    def _defer(lease, outcome, *, not_before=None, transfer=None):
        failures = min(_MAX_FAILURES, lease.failures + 1)
        if failures == _MAX_FAILURES:
            return _Schedule(f"paused_{outcome}", failures=failures, transfer=transfer)
        return _Schedule(outcome, _DISPATCH_BACKOFF.delay(failures), not_before, failures, transfer)

    async def _process(self, lease):
        try:
            observation = await self._observer.observe(lease.uid, lease.work_id, work_lease=lease)
            if observation.status in {"PENDING", "RUNNING"}:
                return _Schedule(observation.status.lower(), _POLL_DELAY)
            if observation.status == "UNKNOWN":
                return self._defer(lease, "unknown")
            if observation.status == "FAILED":
                return _Schedule("generation_failed")
            return await self._transfer(observation, lease)
        except WorkLeaseLost:
            raise
        except ObservationError as error:
            if error.retryable:
                return self._defer(lease, error.code.value)
            return _Schedule(error.code.value)
        except Exception:
            return self._defer(lease, "infrastructure")

    async def _progress(self, identity):
        manifest, now = await drained_thread(self._store.read_progress, identity)
        if manifest is None:
            raise WorkQueueUnavailable("image transfer manifest missing")
        return _project(manifest, now)

    async def _transfer(self, observation, lease):
        identity = observation.identity
        progress = await self._progress(identity)
        resolver = self._observer.resolver(observation)
        total = None
        while progress.next_at is not None and progress.next_at <= progress.read_at:
            await drained_thread(self._queue.assert_current, lease)
            result = await self._executor.run(identity, self._executor_id, resolver=resolver)
            total = result if total is None else RunResult(
                result.status, total.published + result.published,
                total.recovered + result.recovered, total.failed + result.failed,
            )
            updated = await self._progress(identity)
            if updated.next_at is None:
                return _Schedule(updated.outcome, transfer=total)
            if result.status is RunStatus.NOT_ACQUIRED:
                return _Schedule(updated.outcome, _POLL_DELAY, updated.next_at, transfer=total)
            if result.status is not RunStatus.FINISHED:
                return self._defer(lease, result.status.value, not_before=updated.next_at, transfer=total)
            # Consume the same original across bounded executor batches while
            # pending work advances. An expired context never becomes original again.
            if (not observation.has_live_original or updated.pending >= progress.pending):
                return _Schedule(updated.outcome, timedelta(0), updated.next_at, transfer=total)
            progress = updated
        if progress.next_at is None:
            return _Schedule(progress.outcome, transfer=total)
        return _Schedule(progress.outcome, timedelta(0), progress.next_at, transfer=total)
