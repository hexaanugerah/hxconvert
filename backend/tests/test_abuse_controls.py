"""Regression tests for the abuse controls: spoofed addresses, resettable guest
quota, cached results surviving a delete, and batches without a timeout."""
from __future__ import annotations

import time

from fastapi.testclient import TestClient
from starlette.requests import Request

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.rate_limit import client_ip
from app.models.conversion import ConversionJob
from tests.conftest import make_pdf, upload


def _completed(client: TestClient, response) -> dict:
    assert response.status_code == 202, response.text
    detail = client.get(f"/api/v1/conversions/{response.json()['id']}").json()
    assert detail["status"] == "completed", detail
    return detail


def _forged_request(header: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"x-forwarded-for", header.encode("latin-1"))],
            "client": ("10.0.0.9", 5000),
        }
    )


def test_forwarded_for_only_trusts_entries_appended_by_our_proxies(monkeypatch):
    monkeypatch.setattr(settings, "trust_forwarded_for", True)
    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)

    # A caller can prepend anything; only the entry written by the last proxy
    # (the rightmost one) is the real address.
    assert client_ip(_forged_request("203.0.113.7, 198.51.100.4")) == "198.51.100.4"
    assert (
        client_ip(_forged_request("6.6.6.6, 6.6.6.6, 203.0.113.7, 198.51.100.4"))
        == "198.51.100.4"
    )

    # A two-proxy chain (e.g. an edge in front of the app) reads one hop deeper.
    monkeypatch.setattr(settings, "trusted_proxy_hops", 2)
    assert (
        client_ip(_forged_request("6.6.6.6, 203.0.113.7, 198.51.100.4"))
        == "203.0.113.7"
    )

    # Directly exposed: the header is ignored completely.
    monkeypatch.setattr(settings, "trust_forwarded_for", False)
    assert client_ip(_forged_request("6.6.6.6")) == "10.0.0.9"


def test_guest_quota_survives_clearing_the_cookie(client, monkeypatch):
    # The address is counted too, so dropping the guest cookie (which mints a
    # new guest id) must not hand out a fresh daily quota.
    baseline = client.get("/api/v1/conversions/stats").json()["used_jobs_24h"]
    monkeypatch.setattr(settings, "guest_daily_job_quota", baseline + 1)

    first = upload(client, "extract-text", [("quota-before-reset.pdf", make_pdf())])
    assert first.status_code == 202, first.text

    client.cookies.clear()
    blocked = upload(client, "extract-text", [("quota-after-reset.pdf", make_pdf())])
    assert blocked.status_code == 429, blocked.text
    assert blocked.json()["error"]["code"] == "rate_limited"
    assert "Kuota harian" in blocked.json()["error"]["message"]

    # The IP-bound usage is what the dashboard reports, so the number on screen
    # matches the enforced limit.
    assert client.get("/api/v1/conversions/stats").json()["used_jobs_24h"] == baseline + 1


def _cache_entry(job_id: str):
    with SessionLocal() as db:
        key = db.get(ConversionJob, job_id).cache_key
    assert key, "the job should record the cache entry it created or reused"
    return settings.storage_dir / "cache" / key


def test_deleting_a_job_removes_its_cached_result(client):
    from uuid import uuid4

    body = f"cache delete check {uuid4().hex}".encode()
    job = _completed(client, upload(client, "txt-to-pdf", [("secret.txt", body)], {}))
    entry = _cache_entry(job["id"])
    assert entry.is_dir()

    deleted = client.delete(f"/api/v1/conversions/{job['id']}")
    assert deleted.status_code == 204
    assert not entry.exists()


def test_clearing_history_removes_cached_results(client):
    from uuid import uuid4

    bodies = [f"history cache {uuid4().hex}".encode() for _ in range(2)]
    jobs = [
        _completed(client, upload(client, "txt-to-pdf", [(f"history-{index}.txt", body)], {}))
        for index, body in enumerate(bodies)
    ]
    entries = [_cache_entry(job["id"]) for job in jobs]
    assert len({entry.name for entry in entries}) == 2
    assert all(entry.is_dir() for entry in entries)

    cleared = client.delete("/api/v1/conversions")
    assert cleared.status_code == 200
    assert all(not entry.exists() for entry in entries)


def test_batch_conversion_has_a_timeout(client, monkeypatch):
    from app.workers import runner

    def slow_batch(**_kwargs):
        time.sleep(3)
        return None

    monkeypatch.setattr(runner, "process_batch_conversion", slow_batch)
    # One second per file: a two-file batch is abandoned after two seconds.
    monkeypatch.setattr(settings, "conversion_timeout_seconds", 1)

    response = upload(
        client,
        "extract-text",
        [("timeout-a.pdf", make_pdf()), ("timeout-b.pdf", make_pdf())],
    )
    assert response.status_code == 202, response.text

    detail = client.get(f"/api/v1/conversions/{response.json()['id']}").json()
    assert detail["status"] == "failed", detail
    assert "terlalu lama" in (detail["error_message"] or "")
    assert detail["download_url"] is None


def test_anonymous_usage_is_stored_as_a_hash(client):
    from uuid import uuid4

    job = _completed(
        client, upload(client, "extract-text", [("hashed.pdf", make_pdf(uuid4().hex))])
    )
    with SessionLocal() as db:
        stored = db.get(ConversionJob, job["id"])
        assert stored.client_hash and len(stored.client_hash) == 32
        # The address itself is never stored with the job.
        assert "testclient" not in stored.client_hash
