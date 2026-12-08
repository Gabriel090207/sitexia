"""Durable dispatch of managed image work. Media transfer leases are independent."""

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import re
from uuid import uuid4

from firebase_admin import firestore
from google.api_core.exceptions import Aborted, FailedPrecondition, NotFound
from google.cloud.firestore_v1.base_query import FieldFilter

from app.services.image_generation_work import COLLECTION, ImageWorkPhase, TransferMode

_MIN_SCHEDULE = datetime(1970, 1, 1, tzinfo=UTC)
_MAX_SCHEDULE = datetime.max.replace(tzinfo=UTC)
_MAX_DURATION = timedelta(days=1)
_MAX_DISPATCH_COUNT = 2**63 - 1


class WorkLeaseLost(Exception):
    """The work is no longer held by this acquisition."""


class WorkQueueUnavailable(Exception):
    """A queue operation did not have a confirmed result."""


@dataclass(frozen=True)
class WorkCandidate:
    uid: str | None
    work_id: str
    next_check_at: datetime


@dataclass(frozen=True)
class WorkLease:
    uid: str
    work_id: str
    executor_id: str
    acquisition: int
    nonce: str
    failures: int


def _identifier(value):
    return (isinstance(value, str) and bool(value.strip()) and "/" not in value
            and value not in (".", ".."))


def _timestamp(value):
    return isinstance(value, datetime) and value.utcoffset() is not None


def _read_time(snapshot):
    now = snapshot.read_time
    if not _timestamp(now):
        raise WorkQueueUnavailable("work queue time unavailable")
    return now


def _duration(value, *, allow_zero=False):
    if not isinstance(value, timedelta) or value > _MAX_DURATION or (
        value < timedelta(0) if allow_zero else value <= timedelta(0)
    ):
        raise ValueError("invalid work queue duration")


def _work_matches(work, uid, work_id):
    return (
        isinstance(work, dict) and _identifier(uid)
        and work.get("userId") == uid and work.get("workId") == work_id
        and work.get("generationId") == work_id and work.get("type") == "image-generation"
        and work.get("transferMode") == TransferMode.MANAGED.value
    )


def _valid_lease(value, now):
    return isinstance(value, dict) and _timestamp(value.get("expiresAt")) and value["expiresAt"] > now


def require_work_lease(snapshot, lease: WorkLease):
    """Validate against the same read used by a transaction that advances work."""
    work = snapshot.to_dict()
    current = work.get("dispatchLease") if isinstance(work, dict) else None
    now = _read_time(snapshot)
    if (
        snapshot.id != lease.work_id or not _work_matches(work, lease.uid, lease.work_id)
        or not _valid_lease(current, now)
        or type(work.get("dispatchAcquisition")) is not int or work["dispatchAcquisition"] != lease.acquisition
        or current.get("executorId") != lease.executor_id or current.get("nonce") != lease.nonce
    ):
        raise WorkLeaseLost("image work lease lost")
    return work, now


class ImageWorkQueue:
    def __init__(self, db):
        self._db = db

    def _ref(self, work_id):
        return self._db.collection(COLLECTION).document(work_id)

    def discover(self, limit: int, *, after: WorkCandidate | None = None) -> tuple[WorkCandidate, ...]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid work page limit")
        query = (
            self._db.collection(COLLECTION)
            .where(filter=FieldFilter("nextCheckAt", ">=", _MIN_SCHEDULE))
            .where(filter=FieldFilter("nextCheckAt", "<=", _MAX_SCHEDULE))
            .order_by("nextCheckAt").order_by("__name__")
            .select(["nextCheckAt", "userId"])
        )
        if after is not None:
            query = query.start_after({"nextCheckAt": after.next_check_at, "__name__": self._ref(after.work_id)})
        candidates = []
        try:
            with closing(query.limit(limit).stream()) as snapshots:
                for snapshot in snapshots:
                    data = snapshot.to_dict()
                    eligible_at = data.get("nextCheckAt")
                    if not _timestamp(eligible_at):
                        continue
                    if eligible_at > _read_time(snapshot):
                        break
                    uid = data.get("userId")
                    candidates.append(WorkCandidate(uid if _identifier(uid) else None, snapshot.id, eligible_at))
        except Exception:
            raise WorkQueueUnavailable("image work discovery unavailable") from None
        return tuple(candidates)

    def acquire(self, candidate: WorkCandidate, executor_id: str, ttl: timedelta) -> WorkLease | None:
        if not _identifier(candidate.work_id) or not _identifier(executor_id) or len(executor_id) > 128:
            raise ValueError("invalid image work acquisition")
        _duration(ttl)
        ref = self._ref(candidate.work_id)
        nonce = uuid4().hex

        def claim(snapshot):
            now = _read_time(snapshot)
            work = snapshot.to_dict()
            due = work.get("nextCheckAt") if work else None
            if not _timestamp(due) or due > now or _valid_lease(work.get("dispatchLease"), now):
                return None
            actual_uid = work.get("userId")
            if not _work_matches(work, actual_uid, candidate.work_id) or (
                work.get("phase") == ImageWorkPhase.GENERATION_FAILED.value
            ):
                # Remove stale terminal schedules so the next due rows remain reachable.
                return {"nextCheckAt": firestore.DELETE_FIELD}, None
            if actual_uid != candidate.uid:
                return None
            previous = work.get("dispatchAcquisition", 0)
            finished = work.get("dispatchResult", {})
            failures = finished.get("failures", 0) if isinstance(finished, dict) else None
            if (type(previous) is not int or not 0 <= previous < _MAX_DISPATCH_COUNT
                    or type(failures) is not int or not 0 <= failures <= _MAX_DISPATCH_COUNT):
                return {"nextCheckAt": firestore.DELETE_FIELD}, None
            acquisition = previous + 1
            expires = now + ttl
            return {
                "dispatchAcquisition": acquisition,
                "dispatchLease": {"executorId": executor_id, "nonce": nonce, "expiresAt": expires},
                "nextCheckAt": expires,
            }, WorkLease(actual_uid, candidate.work_id, executor_id, acquisition, nonce, failures)

        def acknowledged(snapshot, lease):
            if lease is None:
                return "nextCheckAt" not in (snapshot.to_dict() or {})
            require_work_lease(snapshot, lease)
            return True

        try:
            return self._write(ref, claim, acknowledged)
        except WorkLeaseLost:
            return None

    def assert_current(self, lease: WorkLease) -> None:
        require_work_lease(self._reread(self._ref(lease.work_id)), lease)

    def renew(self, lease: WorkLease, ttl: timedelta) -> None:
        _duration(ttl)
        ref = self._ref(lease.work_id)

        def extend(snapshot):
            work, now = require_work_lease(snapshot, lease)
            current = work["dispatchLease"]
            expires = max(current["expiresAt"], now + ttl)
            return {
                "dispatchLease": {**current, "expiresAt": expires, "renewedAt": now},
                "nextCheckAt": expires,
            }, now

        def acknowledged(snapshot, renewed_at):
            work, _ = require_work_lease(snapshot, lease)
            return work["dispatchLease"].get("renewedAt") == renewed_at

        self._write(ref, extend, acknowledged)

    def finish(self, lease: WorkLease, *, delay: timedelta | None, outcome: str, failures: int,
               not_before: datetime | None = None) -> None:
        if delay is not None:
            _duration(delay, allow_zero=True)
        if not_before is not None and (delay is None or not _timestamp(not_before)):
            raise ValueError("invalid image work schedule")
        if (not isinstance(outcome, str) or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", outcome) is None
                or type(failures) is not int or not 0 <= failures <= _MAX_DISPATCH_COUNT):
            raise ValueError("invalid image work outcome")
        ref = self._ref(lease.work_id)

        def complete(snapshot):
            _, now = require_work_lease(snapshot, lease)
            due = firestore.DELETE_FIELD
            if delay is not None:
                due = now + delay
                if not_before is not None:
                    due = max(due, not_before)
            receipt = {
                "acquisition": lease.acquisition, "outcome": outcome, "failures": failures,
                "finishedAt": now,
            }
            return {
                "dispatchLease": firestore.DELETE_FIELD,
                "dispatchResult": receipt,
                "nextCheckAt": due,
            }, receipt

        def acknowledged(snapshot, receipt):
            work = snapshot.to_dict() or {}
            return work.get("dispatchResult") == receipt

        self._write(ref, complete, acknowledged)

    def _write(self, ref, prepare, acknowledged):
        # One document participates in each queue transition. The version precondition
        # avoids competing transaction read locks while fencing writes across processes.
        for _ in range(3):
            snapshot = self._reread(ref)
            prepared = prepare(snapshot)
            if prepared is None:
                return None
            updates, result = prepared
            option = self._db.write_option(last_update_time=snapshot.update_time)
            try:
                written = ref.update(updates, option=option, retry=None)
            except (Aborted, FailedPrecondition, NotFound):
                continue
            except Exception:
                try:
                    if acknowledged(self._reread(ref), result):
                        return result
                except WorkLeaseLost:
                    pass
                raise WorkQueueUnavailable("image work write unconfirmed") from None
            next_lease = updates.get("dispatchLease")
            if isinstance(next_lease, dict) and _timestamp(written.update_time) and (
                written.update_time >= next_lease["expiresAt"]
            ):
                raise WorkLeaseLost("image work lease expired during write")
            return result
        raise WorkQueueUnavailable("image work contention")

    @staticmethod
    def _reread(ref):
        try:
            return ref.get()
        except Exception:
            raise WorkQueueUnavailable("image work reread unavailable") from None
