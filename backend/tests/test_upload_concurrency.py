"""Uploads are limited to ``max_concurrent_uploads`` per process."""
from __future__ import annotations

from app.core.config import settings
from app.services import job_creation
from tests.conftest import make_pdf, upload


def test_uploads_are_refused_when_every_slot_is_busy(client, monkeypatch):
    monkeypatch.setattr(settings, "max_concurrent_uploads", 1)
    # No waiting: the point of the test is the busy response, not the queue.
    monkeypatch.setattr(job_creation, "UPLOAD_SLOT_WAIT_SECONDS", 0.0)

    slots = job_creation._upload_slots()
    assert slots.acquire(blocking=False), "the only slot should start free"
    try:
        blocked = upload(client, "extract-text", [("busy.pdf", make_pdf())])
    finally:
        slots.release()

    assert blocked.status_code == 503
    assert blocked.json()["error"]["code"] == "server_busy"
    assert "sibuk" in blocked.json()["error"]["message"]

    # The slot was freed, so the same upload is accepted afterwards.
    accepted = upload(client, "extract-text", [("busy.pdf", make_pdf())])
    assert accepted.status_code == 202, accepted.text


def test_a_slot_is_released_even_when_the_upload_is_rejected(client, monkeypatch):
    monkeypatch.setattr(settings, "max_concurrent_uploads", 1)
    slots = job_creation._upload_slots()

    assert upload(client, "extract-text", [("slot.pdf", make_pdf())]).status_code == 202
    assert slots.acquire(blocking=False)
    slots.release()

    # A rejected upload (wrong extension) must give its slot back as well.
    rejected = upload(client, "extract-text", [("slot.txt", b"plain text")])
    assert rejected.status_code == 415
    assert slots.acquire(blocking=False)
    slots.release()
