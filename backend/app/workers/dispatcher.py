"""Bounded dispatch of queued conversion jobs.

A job row is the queue entry. The request that created it tries to claim it
right away, so the common case is unchanged: the conversion starts as soon as
the response is sent. When ``max_concurrent_conversions`` jobs are already
running, the claim is refused and the job stays ``queued``; the dispatcher loop
that runs in every API process picks it up as soon as a slot frees up.

Capacity is counted from the database instead of memory, so the limit holds
across processes and restarts, not only inside one worker. Two processes that
claim in the same instant can briefly start one extra job each; the limit is a
resource guard, not a hard semaphore.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
import logging
import time

from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.conversion import ConversionJob
from app.models.user import utcnow
from app.workers.runner import _BATCH_TIMEOUT_CEILING_SECONDS, run_conversion_job

logger = logging.getLogger("docuconvert.dispatcher")

# How often a sleeping dispatcher re-reads the queue on its own. A signal from
# any process shortens that wait to WAKE_SECONDS.
POLL_SECONDS = 3.0
WAKE_SECONDS = 0.5
# Marker file in the shared storage dir: its modification time is the signal
# every process polls cheaply, so a job created in one worker is picked up by
# the others without them querying the database on every tick.
_SIGNAL_NAME = ".dispatch-signal"
# The running loop and its event, so a background thread can wake the loop
# immediately instead of waiting for the next tick.
_local_wakeup: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None
# Threads used when the limit is disabled (0), so the loop still has something
# to run jobs with instead of falling back to the event loop thread.
_UNLIMITED_POOL_SIZE = 4


def _conversion_limit() -> int:
    """Maximum conversions in flight across all processes; 0 disables the limit."""
    return max(0, settings.max_concurrent_conversions)


def _stale_after_seconds() -> int:
    """How long a ``processing`` row may keep counting against the limit.

    The runner gives every conversion a hard timeout (one per file, capped at
    the batch ceiling), so a row older than that cannot still be executing: the
    process that owned it is gone and its slot must not block the queue forever.
    """
    return max(settings.conversion_timeout_seconds, _BATCH_TIMEOUT_CEILING_SECONDS)


def claim(job_id: str) -> bool:
    """Move one queued job to ``processing`` if there is room to run it."""
    limit = _conversion_limit()
    with SessionLocal() as db:
        if limit:
            running = db.scalar(
                select(func.count(ConversionJob.id)).where(
                    ConversionJob.status == "processing",
                    ConversionJob.started_at.is_not(None),
                    ConversionJob.started_at
                    >= utcnow() - timedelta(seconds=_stale_after_seconds()),
                )
            ) or 0
            if running >= limit:
                return False
        # Re-checking the state in the UPDATE keeps the claim atomic: only one
        # process can move this row out of ``queued``.
        updated = db.execute(
            update(ConversionJob)
            .where(ConversionJob.id == job_id, ConversionJob.status == "queued")
            .values(status="processing", stage="converting", started_at=utcnow())
        )
        db.commit()
        return updated.rowcount == 1


def _signal_path():
    return settings.storage_dir / _SIGNAL_NAME


def _signal_stamp() -> int:
    try:
        return _signal_path().stat().st_mtime_ns
    except OSError:
        return 0


def signal_dispatch() -> None:
    """Tell every dispatcher that the queue or the spare capacity changed.

    The marker lives in the shared storage dir, so processes on the same host
    see it within a wake tick; the local loop is woken through its event. Best
    effort: a filesystem that refuses the touch only costs latency, because the
    plain poll still runs.
    """
    try:
        _signal_path().touch()
    except OSError:
        pass
    wakeup = _local_wakeup
    if wakeup is not None:
        loop, event = wakeup
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # loop already closed
            pass


def run_queued_job(job_id: str) -> None:
    """Run the job now when a slot is free, otherwise leave it to the dispatcher."""
    if not claim(job_id):
        # Capacity is taken: tell the dispatchers there is work waiting.
        signal_dispatch()
        return
    try:
        run_conversion_job(job_id)
    finally:
        # A slot just freed up; other processes may have queued work.
        signal_dispatch()


def _queued_job_ids(limit: int) -> list[str]:
    with SessionLocal() as db:
        statement = (
            select(ConversionJob.id)
            .where(ConversionJob.status == "queued")
            .order_by(ConversionJob.created_at)
            .limit(limit)
        )
        return list(db.scalars(statement).all())


def dispatch_once(executor: ThreadPoolExecutor, limit: int | None = None) -> list[tuple[str, Future]]:
    """Claim and submit every queued job that fits; returns (job_id, future).

    The queue is ordered by creation time, so a job refused earlier is served
    before a newer one instead of being starved.
    """
    room = _conversion_limit() if limit is None else limit
    room = room or _UNLIMITED_POOL_SIZE
    started: list[tuple[str, Future]] = []
    for job_id in _queued_job_ids(room):
        if not claim(job_id):
            break
        started.append((job_id, executor.submit(run_conversion_job, job_id)))
    return started


async def dispatch_loop() -> None:
    """Keep running queued jobs, at most the configured number at a time."""
    global _local_wakeup
    size = _conversion_limit() or _UNLIMITED_POOL_SIZE
    executor = ThreadPoolExecutor(max_workers=size, thread_name_prefix="dispatch")
    futures: dict[Future, str] = {}
    event = asyncio.Event()
    _local_wakeup = (asyncio.get_running_loop(), event)
    seen = _signal_stamp()
    next_poll = 0.0
    try:
        while True:
            finished = False
            for future in [item for item in futures if item.done()]:
                job_id = futures.pop(future)
                finished = True
                error = future.exception()
                if error is not None:
                    logger.error("Dispatched job %s crashed", job_id, exc_info=error)
            stamp = _signal_stamp()
            # Query the database only when something changed (a job was created
            # or a slot freed, signalled by any process) or the idle poll is due.
            if finished or stamp != seen or time.monotonic() >= next_poll:
                seen = stamp
                next_poll = time.monotonic() + POLL_SECONDS
                if len(futures) < size:
                    for job_id, future in dispatch_once(executor, size - len(futures)):
                        futures[future] = job_id
                        # Let the other processes know a slot was taken.
                        signal_dispatch()
                    seen = _signal_stamp()
            try:
                await asyncio.wait_for(event.wait(), timeout=WAKE_SECONDS)
            except asyncio.TimeoutError:
                pass
            event.clear()
    finally:
        _local_wakeup = None
        executor.shutdown(wait=False, cancel_futures=True)
