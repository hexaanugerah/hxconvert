"""Small in-memory sliding-window rate limiter.

Suitable for a single-process deployment. With multiple workers, replace with a
shared store (for example Redis) so limits apply across processes.
"""
from collections import defaultdict, deque
import hashlib
import hmac
from threading import Lock
import time

from fastapi import Request

from app.core.config import settings
from app.core.errors import RateLimitError

_WINDOW_SECONDS = 60
# Buckets are dropped once their window empties, so the dict only holds clients
# that were active in the last minute. The cap guards against a burst of
# distinct source addresses before the sweep runs.
_MAX_TRACKED_CLIENTS = 2048
_hits: dict[str, deque[float]] = defaultdict(deque)
_lock = Lock()


def client_ip(request: Request) -> str:
    """Address of the caller, as far as the configured proxies can be trusted.

    ``X-Forwarded-For`` is append-only: each proxy appends the address of the
    peer that connected to it. The rightmost entries are therefore the ones
    written by our own infrastructure, while anything to their left was sent by
    the client and can be forged. Reading the leftmost entry (the old
    behaviour) let any caller pick a fresh rate-limit bucket, and a fresh
    anonymous quota, on every request simply by sending a new fake address.

    ``trusted_proxy_hops`` is the number of proxies in front of the API; the
    client address is that many entries from the right.
    """
    if settings.trust_forwarded_for:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            hops = [part.strip() for part in forwarded.split(",") if part.strip()]
            if hops:
                trusted = max(1, settings.trusted_proxy_hops)
                return hops[-min(trusted, len(hops))]
    return request.client.host if request.client else "unknown"


def client_key(request: Request) -> str:
    return client_ip(request)


def client_fingerprint(ip: str | None) -> str | None:
    """Stable, non-reversible tag for a client address.

    Anonymous quotas are counted against this tag as well as the guest cookie,
    so the raw address is never stored with a job.
    """
    if not ip:
        return None
    digest = hmac.new(
        settings.secret_key.encode("utf-8"),
        f"client-ip:{ip}".encode("utf-8"),
        hashlib.sha256,
    )
    return digest.hexdigest()[:32]


def _drop_stale_buckets(now: float) -> None:
    """Forget clients whose window has fully expired (caller holds the lock)."""
    stale = [
        key
        for key, bucket in _hits.items()
        if not bucket or now - bucket[-1] > _WINDOW_SECONDS
    ]
    for key in stale:
        del _hits[key]


def enforce_rate_limit(request: Request) -> None:
    if settings.rate_limit_per_minute <= 0:
        return
    key = client_key(request)
    now = time.monotonic()
    with _lock:
        bucket = _hits[key]
        while bucket and now - bucket[0] > _WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= settings.rate_limit_per_minute:
            raise RateLimitError("Too many requests. Please wait a moment and try again.")
        bucket.append(now)
        if len(_hits) > _MAX_TRACKED_CLIENTS:
            _drop_stale_buckets(now)
