"""Shared job creation used by every upload endpoint."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import math
import threading
import time

from fastapi import Request, Response, UploadFile
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import (
    RateLimitError,
    ServiceBusyError,
    UnsupportedFormatError,
    ValidationAppError,
)
from app.core.rate_limit import client_fingerprint, client_ip
from app.core.security import AuthError, get_or_create_guest_id
from app.core.timing import log_stage
from app.core.storage import (
    extension_of,
    job_input_dir,
    job_temp_dir,
    remove_job_files,
    save_upload,
    stored_name,
    write_input_manifest,
)
from app.models.conversion import ConversionJob
from app.models.user import User, utcnow
from app.repositories.conversions import identity_usage_since
from app.services.registry import ToolSpec, get_tool, require_available

QUOTA_WINDOW = timedelta(hours=24)
# How long a request may wait for a free upload slot before the API answers 503.
# Uploads spool to disk, so queueing them indefinitely only moves the pile from
# the CPU into open connections.
UPLOAD_SLOT_WAIT_SECONDS = 30.0
# Interval between slot checks; short enough that a waiting request starts as
# soon as a slot frees up, long enough to stay invisible next to the upload.
UPLOAD_SLOT_POLL_SECONDS = 0.05
# Upper bound for a JSON-typed option (the PDF editor's element list).
MAX_JSON_OPTION_CHARS = 200_000


def _quota_limits(registered: bool) -> tuple[int, int]:
    """(job quota, byte quota) for this identity; 0 means unlimited."""
    jobs = settings.daily_job_quota if registered else settings.guest_daily_job_quota
    return max(0, jobs), max(0, settings.daily_megabyte_quota) * 1024 * 1024


def enforce_daily_quota(
    db: Session,
    *,
    user_id: str | None,
    guest_id: str | None,
    registered: bool,
    incoming_bytes: int = 0,
    exclude_job_id: str | None = None,
    client_hash: str | None = None,
) -> None:
    """Reject a job that would exceed the identity's rolling 24-hour quota.

    Counted from the database rather than memory so the limit holds across
    worker restarts and multiple processes sharing the same database.
    """
    job_limit, byte_limit = _quota_limits(registered)
    if not job_limit and not byte_limit:
        return
    used_jobs, used_bytes = identity_usage_since(
        db,
        user_id=user_id,
        guest_id=guest_id,
        since=utcnow() - QUOTA_WINDOW,
        exclude_job_id=exclude_job_id,
        client_hash=client_hash,
    )
    if job_limit and used_jobs >= job_limit:
        raise RateLimitError(
            f"Kuota harian tercapai: maksimal {job_limit} konversi per 24 jam. "
            + (
                "Coba lagi nanti."
                if registered
                else "Masuk ke akun untuk mendapat kuota lebih besar."
            )
        )
    if byte_limit and used_bytes + incoming_bytes > byte_limit:
        raise RateLimitError(
            f"Kuota ukuran harian tercapai: maksimal {byte_limit // (1024 * 1024)} MB "
            f"per 24 jam (sudah terpakai {used_bytes / (1024 * 1024):.1f} MB)."
        )


_TRUE_STRINGS = {"1", "true", "yes", "on"}


def _as_bool(value: object) -> bool:
    """Coerce a checkbox option, including the string forms JSON/form clients send.

    ``bool("false")`` is True in Python, which would silently turn an explicit
    opt-out into an opt-in (for example ``allow_copying: "false"``).
    """
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    return bool(value)


def validate_options(tool: ToolSpec, raw: dict) -> dict:
    """Keep only declared options and coerce/validate their values."""
    resolved: dict = {}
    for option in tool.options:
        if option.name not in raw or raw[option.name] is None:
            resolved[option.name] = option.default
            continue
        value = raw[option.name]
        if option.type == "checkbox":
            resolved[option.name] = _as_bool(value)
        elif option.type == "number":
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                raise ValidationAppError(f"Opsi '{option.label}' harus berupa angka.")
            if not math.isfinite(parsed):
                raise ValidationAppError(f"Opsi '{option.label}' harus berupa angka.")
            number = int(parsed)
            if option.min is not None:
                number = max(option.min, number)
            if option.max is not None:
                number = min(option.max, number)
            resolved[option.name] = number
        elif option.type == "select":
            allowed = {choice["value"] for choice in option.choices}
            # A list/dict is unhashable and used to raise a TypeError (HTTP 500)
            # instead of falling back to the default like any other bad value.
            if isinstance(value, (str, int, float, bool)) and value in allowed:
                resolved[option.name] = value
            else:
                resolved[option.name] = option.default
        elif option.type == "json":
            # The PDF editor sends its element list as JSON; it can be larger
            # than a normal text option, but stays bounded. Truncating the
            # payload would silently produce invalid JSON, so an oversized
            # value is rejected with a clear message instead.
            serialized = (
                json.dumps(value) if isinstance(value, (dict, list)) else str(value)
            )
            if len(serialized) > MAX_JSON_OPTION_CHARS:
                raise ValidationAppError(
                    f"Opsi '{option.label}' terlalu besar "
                    f"(maksimal {MAX_JSON_OPTION_CHARS} karakter)."
                )
            resolved[option.name] = serialized
        else:
            resolved[option.name] = str(value)[:2000]
    return resolved


async def _create_job(
    *,
    request: Request,
    response: Response,
    db: Session,
    user: User | None,
    tool_id: str,
    uploads: list[UploadFile],
    raw_options: dict | None = None,
) -> ConversionJob:
    tool = get_tool(tool_id)
    require_available(tool)

    if not uploads:
        raise ValidationAppError("Pilih minimal satu berkas untuk dikonversi.")
    if user is None and not settings.allow_anonymous:
        raise AuthError("Masuk untuk memulai konversi.")

    max_files = min(tool.max_files, settings.max_files_per_job)
    if len(uploads) > max_files:
        raise ValidationAppError(
            f"'{tool.label}' menerima maksimal {max_files} berkas per pekerjaan."
        )
    if len(uploads) < tool.min_files:
        raise ValidationAppError(
            f"'{tool.label}' memerlukan minimal {tool.min_files} berkas."
        )

    options = validate_options(tool, raw_options or {})
    guest_id = None if user else get_or_create_guest_id(request, response)
    if user is None and guest_id is None:
        raise AuthError("Masuk untuk memulai konversi.")
    # Guests are also limited by address: a cookie can be discarded at will, the
    # address a request comes from cannot (behind a trusted proxy).
    client_hash = None if user else client_fingerprint(client_ip(request))

    # Check the job count before any file is written, and the size quota again
    # below once the real uploaded size is known.
    enforce_daily_quota(
        db,
        user_id=user.id if user else None,
        guest_id=guest_id,
        registered=user is not None,
        client_hash=client_hash,
    )

    job = ConversionJob(
        user_id=user.id if user else None,
        guest_id=guest_id,
        client_hash=client_hash,
        tool=tool.id,
        original_filename="",
        input_format="",
        output_format=tool.output,
        status="queued",
        options_json=json.dumps(options),
        expires_at=utcnow() + timedelta(hours=settings.result_ttl_hours),
    )
    db.add(job)
    db.flush()

    entries: list[dict[str, str]] = []
    total_size = 0
    try:
        input_dir = job_input_dir(job.id)
        for upload in uploads:
            ext = extension_of(upload.filename)
            if ext not in tool.inputs:
                raise UnsupportedFormatError(
                    f"'{tool.label}' tidak menerima berkas {ext or 'ini'}. "
                    f"Format yang didukung: {', '.join(tool.inputs)}."
                )
            destination = input_dir / stored_name(upload.filename)
            log_start = time.perf_counter()
            written, digest = await save_upload(upload, destination)
            log_stage(
                "upload_file",
                (time.perf_counter() - log_start) * 1000,
                job_id=job.id,
                tool=tool.id,
                detail=f"size_mb={written / (1024 * 1024):.2f}",
            )
            total_size += written
            # Enforce the total batch size while writing, so an oversized
            # selection is rejected before the remaining files hit the disk.
            max_batch_bytes = settings.max_batch_size_mb * 1024 * 1024
            if total_size > max_batch_bytes:
                raise ValidationAppError(
                    f"Total ukuran batch melebihi batas {settings.max_batch_size_mb} MB. "
                    f"Ukuran total: {total_size / (1024 * 1024):.1f} MB"
                )
            entries.append(
                {
                    "stored": destination.name,
                    "original": (upload.filename or destination.name)[:255],
                    "sha256": digest,
                }
            )
        if not entries:
            raise ValidationAppError("Tidak ada berkas yang diunggah.")
        enforce_daily_quota(
            db,
            user_id=user.id if user else None,
            guest_id=guest_id,
            registered=user is not None,
            incoming_bytes=total_size,
            exclude_job_id=job.id,
            client_hash=client_hash,
        )

        # Keep the order the user selected; the worker reads it back.
        write_input_manifest(job.id, entries)
        job.original_filename = ", ".join(entry["original"] for entry in entries)[:255]
        job.input_format = extension_of(uploads[0].filename).lstrip(".")
        job.file_size = total_size
        job_temp_dir(job.id)
        db.commit()
    except Exception:
        db.rollback()
        remove_job_files(job.id)
        raise

    db.refresh(job)
    return job


_slot_guard = threading.Lock()
_slot_state: tuple[int, threading.BoundedSemaphore] | None = None


def _upload_slots() -> threading.BoundedSemaphore:
    """Process-wide upload slots shared by every upload endpoint."""
    global _slot_state
    limit = max(1, settings.max_concurrent_uploads)
    with _slot_guard:
        if _slot_state is None or _slot_state[0] != limit:
            _slot_state = (limit, threading.BoundedSemaphore(limit))
        return _slot_state[1]


async def _wait_for_slot(semaphore: threading.BoundedSemaphore) -> bool:
    """Wait for a free slot without blocking the event loop or a thread.

    Polling instead of handing the blocking acquire to a worker thread keeps the
    default executor free: those threads are needed by the uploads that already
    hold a slot, so blocking them would stall the very work being waited on.
    """
    deadline = time.monotonic() + max(0.0, UPLOAD_SLOT_WAIT_SECONDS)
    while True:
        if semaphore.acquire(blocking=False):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(UPLOAD_SLOT_POLL_SECONDS)


async def create_job(
    *,
    request: Request,
    response: Response,
    db: Session,
    user: User | None,
    tool_id: str,
    uploads: list[UploadFile],
    raw_options: dict | None = None,
) -> ConversionJob:
    """Create a job while holding one of ``max_concurrent_uploads`` slots."""
    semaphore = _upload_slots()
    if not await _wait_for_slot(semaphore):
        raise ServiceBusyError(
            "Server sedang sibuk memproses unggahan lain. Coba lagi dalam beberapa saat."
        )
    try:
        return await _create_job(
            request=request,
            response=response,
            db=db,
            user=user,
            tool_id=tool_id,
            uploads=uploads,
            raw_options=raw_options,
        )
    finally:
        semaphore.release()
