"""Queued jobs wait for a free conversion slot instead of all running at once."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import timedelta

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.storage import INPUT_DIR, OUTPUT_DIR
from app.models.conversion import ConversionJob
from app.models.user import utcnow
from app.workers import dispatcher, runner
from tests.conftest import make_pdf, upload

TOOL = "extract-text"


def _status(job_id: str) -> str:
    with SessionLocal() as db:
        return db.get(ConversionJob, job_id).status


def _set_status(job_id: str, **fields) -> None:
    with SessionLocal() as db:
        job = db.get(ConversionJob, job_id)
        for key, value in fields.items():
            setattr(job, key, value)
        db.commit()


def _reset_queue() -> None:
    """Keep rows left queued or running by earlier tests out of the way."""
    with SessionLocal() as db:
        rows = db.scalars(
            select(ConversionJob).where(ConversionJob.status.in_(("queued", "processing")))
        ).all()
        for job in rows:
            job.status = "failed"
            job.error_message = "left over from another test"
            job.started_at = None
        db.commit()


def _busy_slot(client) -> str:
    """Convert one job, then mark it as still running to consume the slot."""
    job_id = upload(client, TOOL, [("running.pdf", make_pdf())]).json()["id"]
    assert _status(job_id) == "completed"
    _set_status(
        job_id, status="processing", stage="converting", started_at=utcnow(), completed_at=None
    )
    return job_id


def test_upload_stays_queued_while_the_slot_is_taken(client, monkeypatch):
    _reset_queue()
    monkeypatch.setattr(settings, "max_concurrent_conversions", 1)
    running = _busy_slot(client)

    queued = upload(client, TOOL, [("waiting.pdf", make_pdf())]).json()["id"]
    assert _status(queued) == "queued"
    assert dispatcher.claim(queued) is False

    _set_status(running, status="completed", completed_at=utcnow())
    dispatcher.run_queued_job(queued)
    assert _status(queued) == "completed"


def test_dispatch_starts_the_oldest_queued_job_first(client, monkeypatch):
    _reset_queue()
    monkeypatch.setattr(settings, "max_concurrent_conversions", 1)
    running = _busy_slot(client)

    first = upload(client, TOOL, [("first.pdf", make_pdf())]).json()["id"]
    second = upload(client, TOOL, [("second.pdf", make_pdf())]).json()["id"]
    assert _status(first) == _status(second) == "queued"

    _set_status(running, status="completed", completed_at=utcnow())
    with ThreadPoolExecutor(max_workers=1) as pool:
        started = dispatcher.dispatch_once(pool)
        assert [job_id for job_id, _ in started] == [first]
        for _, future in started:
            future.result(timeout=120)
    assert _status(first) == "completed"
    assert _status(second) == "queued"

    with ThreadPoolExecutor(max_workers=1) as pool:
        started = dispatcher.dispatch_once(pool)
        assert [job_id for job_id, _ in started] == [second]
        for _, future in started:
            future.result(timeout=120)
    assert _status(second) == "completed"


def test_the_dispatch_loop_runs_queued_jobs(client, monkeypatch):
    _reset_queue()
    job_id = upload(client, TOOL, [("loop.pdf", make_pdf())]).json()["id"]
    assert _status(job_id) == "completed"
    # Same job, queued again: the loop is the only thing that can run it here.
    _set_status(job_id, status="queued", started_at=None, completed_at=None)
    monkeypatch.setattr(dispatcher, "POLL_SECONDS", 0.05)

    async def run_briefly() -> bool:
        task = asyncio.create_task(dispatcher.dispatch_loop())
        try:
            for _ in range(200):
                await asyncio.sleep(0.05)
                if _status(job_id) == "completed":
                    return True
            return False
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    assert asyncio.run(run_briefly()) is True


def test_a_queued_job_reports_its_position(client, monkeypatch):
    _reset_queue()
    monkeypatch.setattr(settings, "max_concurrent_conversions", 1)
    running = _busy_slot(client)

    first = upload(client, TOOL, [("pos-1.pdf", make_pdf())]).json()["id"]
    second = upload(client, TOOL, [("pos-2.pdf", make_pdf())]).json()["id"]

    assert client.get(f"/api/v1/conversions/{first}").json()["queue_position"] == 1
    assert client.get(f"/api/v1/conversions/{second}").json()["queue_position"] == 2

    _set_status(running, status="completed", completed_at=utcnow())
    dispatcher.run_queued_job(first)
    # Once it is no longer waiting, the field disappears instead of going stale.
    assert client.get(f"/api/v1/conversions/{first}").json()["queue_position"] is None


def test_a_signal_wakes_the_dispatcher(client):
    async def check() -> bool:
        event = asyncio.Event()
        dispatcher._local_wakeup = (asyncio.get_running_loop(), event)
        try:
            dispatcher.signal_dispatch()
            await asyncio.wait_for(event.wait(), timeout=1.0)
            return True
        finally:
            dispatcher._local_wakeup = None

    assert asyncio.run(check()) is True
    # The marker is what the other processes poll for.
    assert dispatcher._signal_path().is_file()


def test_a_finished_job_cannot_be_claimed(client):
    job_id = upload(client, TOOL, [("once.pdf", make_pdf())]).json()["id"]
    assert _status(job_id) == "completed"
    assert dispatcher.claim(job_id) is False


def test_a_job_left_running_by_a_dead_worker_is_failed(client):
    _reset_queue()
    job_id = upload(client, TOOL, [("dead-worker.pdf", make_pdf())]).json()["id"]
    assert (OUTPUT_DIR / job_id).is_dir()
    # Older than this job's own timeout: no live worker can still own it.
    _set_status(
        job_id,
        status="processing",
        stage="converting",
        started_at=utcnow() - timedelta(hours=3),
        completed_at=None,
    )

    assert runner.recover_stale_jobs() >= 1

    with SessionLocal() as db:
        job = db.get(ConversionJob, job_id)
        assert job.status == "failed"
        assert job.stage == "failed"
        assert job.error_message == runner.STALE_WORKER_MESSAGE
    # Outputs are dropped, uploads survive so the user can retry.
    assert not (OUTPUT_DIR / job_id).is_dir()
    assert (INPUT_DIR / job_id).is_dir()


def test_a_recently_started_job_is_left_running(client):
    _reset_queue()
    job_id = upload(client, TOOL, [("alive.pdf", make_pdf())]).json()["id"]
    _set_status(
        job_id,
        status="processing",
        stage="converting",
        started_at=utcnow(),
        completed_at=None,
    )

    runner.recover_stale_jobs()

    assert _status(job_id) == "processing"
