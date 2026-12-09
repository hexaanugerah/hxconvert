"""Background job execution and file retention cleanup.

Jobs run in a worker thread with a hard timeout. The queue is the job table
itself: `app.workers.dispatcher` starts queued jobs and keeps the number of
running conversions at or below ``max_concurrent_conversions``, counted from the
database so the limit also holds across processes. Replaceable with Celery/RQ +
Redis for larger deployments without changing the API contract.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import timedelta
import json
import logging
from pathlib import Path
import shutil
import threading

from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import AppError
from app.core.storage import (
    job_inputs,
    job_output_dir,
    job_temp_dir,
    read_input_manifest,
    remove_job_files,
    remove_job_outputs,
    sanitize_filename,
)
from app.models.conversion import ConversionJob
from app.models.user import utcnow
from app.repositories.conversions import add_log, set_warnings
from app.services.base import ConversionContext
from app.core.timing import measure, record_outcome, stage_timer
from app.services.batch_conversion import process_batch_conversion
from app.services.document_inspection import build_page_records, preview_failures
from app.services.registry import get_tool
from app.services import result_cache
from app.services.docx_fonts import ensure_embedded_fonts

logger = logging.getLogger("docuconvert.worker")

ACTIVE_STATUSES = ("queued", "processing")

# A batch of N files is allowed the single-conversion budget per file: a large
# batch is not a hung job, but it still has to end. The ceiling stops a stuck
# batch from pinning a worker for the rest of the day.
_BATCH_TIMEOUT_CEILING_SECONDS = 60 * 60


def _batch_timeout_seconds(file_count: int) -> int:
    budget = settings.conversion_timeout_seconds * max(1, file_count)
    return min(budget, _BATCH_TIMEOUT_CEILING_SECONDS)


def _ensure_result_fonts(target, inputs) -> None:
    """Give a PDF-to-DOCX result the source fonts, even when it is cached.

    A DOCX produced by an older build (or served from the result cache) may
    still reference the PDF font without carrying it, so Word on another
    machine substitutes a wider face and the layout moves. Embedding here is
    best effort and never fails the job.
    """
    if not inputs or target.suffix.lower() != ".docx":
        return
    if inputs[0].suffix.lower() != ".pdf":
        return
    try:
        ensure_embedded_fonts(target, inputs[0])
    except Exception:
        logger.exception("Font embedding failed for %s", target.name)


def _cached_result_filename(
    meta: dict, original_name: str | None, fallback_extension: str
) -> str:
    """Name a cached result after the file this job uploaded.

    The cache key is the content hash plus tool/options, so two jobs with
    identical bytes share one entry. The stored filename belongs to whichever
    job created the entry (and may contain that user's original name), so it
    cannot be reused verbatim. When the cached name is derived from its source
    stem, swap in the current job's stem and keep the same suffix/qualifier;
    fixed names (``protected.pdf``, ``slides.zip``) are left alone.
    """
    filename = sanitize_filename(meta.get("filename") or f"result.{fallback_extension}")
    if not filename:
        filename = f"result.{fallback_extension}"
    source_stem = str(meta.get("source_stem") or "")
    current_stem = sanitize_filename(Path(original_name or "").stem) if original_name else ""
    if not source_stem or not current_stem:
        return filename

    cached_stem = Path(filename).stem
    suffix = Path(filename).suffix
    if cached_stem == source_stem:
        return sanitize_filename(f"{current_stem}{suffix}") or filename
    for separator in ("-", "_"):
        prefix = f"{source_stem}{separator}"
        if cached_stem.startswith(prefix):
            remainder = cached_stem[len(source_stem):]
            return sanitize_filename(f"{current_stem}{remainder}{suffix}") or filename
    return filename


def _fail(db, job: ConversionJob, message: str, log_message: str | None = None) -> None:
    record_outcome("failed")
    job.status = "failed"
    job.stage = "failed"
    job.error_message = message[:1000]
    job.completed_at = utcnow()
    job.expires_at = utcnow() + timedelta(hours=settings.result_ttl_hours)
    add_log(db, job.id, "failed", log_message or message)
    db.commit()


def _ordered_inputs(job_id: str) -> tuple[list, list[str], list[str | None]]:
    """Uploaded files in the order the user selected them (see storage)."""
    return job_inputs(job_id)


def _discard_outputs_if_job_deleted(job_id: str) -> None:
    """Remove results written by a worker whose job row was deleted meanwhile.

    Deleting a job or an account removes its folders, but a conversion already
    running may recreate the output folder and write its result after that
    cleanup. The row is the source of truth: if it no longer exists, nothing
    will ever serve this result, so drop it instead of leaking it on disk.
    """
    try:
        with SessionLocal() as check_db:
            exists = check_db.scalar(
                select(ConversionJob.id).where(ConversionJob.id == job_id)
            )
    except Exception:  # pragma: no cover - cleanup must not break the worker
        logger.exception("Could not verify job %s before output cleanup", job_id)
        return
    if exists is None:
        remove_job_outputs(job_id)


def _cancelled(db, job: ConversionJob, message: str) -> None:
    """Mark a job cancelled and drop its result, keeping uploads for retry."""
    record_outcome("cancelled")
    job.status = "cancelled"
    job.stage = "cancelled"
    job.error_message = None
    job.completed_at = utcnow()
    job.expires_at = utcnow() + timedelta(hours=settings.result_ttl_hours)
    remove_job_outputs(job.id)
    add_log(db, job.id, "cancelled", message)
    db.commit()


def _run_single_conversion(
    db,
    job: ConversionJob,
    tool,
    context: ConversionContext,
    inputs: list,
    options: dict,
    workdir,
) -> None:
    """Convert one uploaded file: result cache, execution, previews.

    This is deliberately separate from ``run_conversion_job`` so batch jobs
    never fall through into this path. Previously the code after the batch
    branch ran for every job, referencing a ``context`` that did not exist for
    batch jobs and marking every multi-file conversion as failed.
    """
    # Content-hash result cache: identical file + tool + options reuse
    # the previous conversion instead of recomputing it.
    cache_key = None
    reused = None
    try:
        if len(inputs) == 1 and result_cache.is_eligible(inputs[0]):
            with stage_timer("cache_key", job_id=job.id, tool=job.tool):
                cache_key = result_cache.compute_key(
                    tool.id, options, result_cache.file_sha256(inputs[0])
                )
            reused = result_cache.lookup(cache_key)
    except Exception:
        cache_key = None
        reused = None

    db.refresh(job)
    if job.cancel_requested or job.status == "cancelled":
        _cancelled(db, job, "Cancelled before the conversion started.")
        return

    if reused:
        cached_path, cached_meta = reused
        filename = _cached_result_filename(
            cached_meta,
            context.original_names[0] if context.original_names else None,
            tool.output,
        )
        output_dir = job_output_dir(job.id)
        target = output_dir / filename
        shutil.copy2(cached_path, target)
        _ensure_result_fonts(target, inputs)
        job.output_filename = filename
        job.output_path = str(target)
        job.output_size = target.stat().st_size
        job.status = "completed"
        job.stage = "completed"
        job.cache_key = cache_key
        job.completed_at = utcnow()
        job.expires_at = utcnow() + timedelta(hours=settings.result_ttl_hours)
        record_outcome("completed")

        warnings = list(cached_meta.get("warnings") or [])
        try:
            with stage_timer("previews", job_id=job.id, tool=job.tool):
                records = build_page_records(
                    inputs,
                    output_path=target,
                    preview_dir=output_dir / "previews",
                )
        except Exception:
            logger.exception("Page inspection failed for job %s", job.id)
            records = []
            warnings.append("Pratinjau halaman tidak dapat dibuat untuk hasil ini.")
        warnings.extend(preview_failures(records))
        job.page_count = len(records) or None
        job.pages_json = json.dumps([record.as_dict() for record in records]) if records else None

        set_warnings(job, warnings)
        add_log(db, job.id, "completed", f"Reused cached conversion ({job.output_size} bytes).")
        db.commit()

        shutil.rmtree(workdir, ignore_errors=True)
        return

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"convert-{job.id[:8]}")
    future = executor.submit(
        measure,
        "conversion",
        lambda: tool.handler(context),
        job_id=job.id,
        tool=job.tool,
    )
    try:
        result = future.result(timeout=settings.conversion_timeout_seconds)
    except FutureTimeout:
        future.cancel()
        _fail(db, job, "Konversi memakan waktu terlalu lama dan dihentikan. Coba berkas yang lebih kecil.")
        remove_job_outputs(job.id)
        return
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    db.refresh(job)
    if job.cancel_requested:
        try:
            result.path.unlink(missing_ok=True)
        except OSError:
            pass
        _cancelled(db, job, "Cancelled while the conversion was running.")
        return

    if not result.path.exists() or result.path.stat().st_size == 0:
        _fail(db, job, "Konverter menghasilkan berkas kosong.")
        remove_job_outputs(job.id)
        return

    filename = sanitize_filename(result.filename)
    if not filename:
        filename = f"result.{tool.output}"
    output_dir = job_output_dir(job.id)
    target = output_dir / filename
    with stage_timer("save_result", job_id=job.id, tool=job.tool):
        shutil.move(str(result.path), target)
    _ensure_result_fonts(target, inputs)

    job.output_filename = filename
    job.output_path = str(target)
    job.output_size = target.stat().st_size
    job.status = "completed"
    job.stage = "completed"
    job.completed_at = utcnow()
    job.expires_at = utcnow() + timedelta(hours=settings.result_ttl_hours)
    record_outcome("completed")

    # Store the successful result for future identical requests.
    if cache_key is not None:
        # Remember the entry on the job so deleting or expiring the job can drop
        # it too instead of leaving a copy of the result on disk.
        job.cache_key = cache_key
        with stage_timer("cache_store", job_id=job.id, tool=job.tool):
            result_cache.store(
                cache_key,
                target,
                {
                    "filename": filename,
                    "mime": result.mime,
                    "warnings": result.warnings,
                    # Used on a cache hit to name the result after the current
                    # upload instead of the job that populated the entry.
                    "source_stem": (
                        sanitize_filename(Path(context.original_names[0]).stem)
                        if context.original_names
                        else None
                    ),
                },
            )

    # Inspect the real result (or the uploaded source) and render one
    # preview per page. Preview failures never fail the conversion.
    warnings = list(result.warnings)
    try:
        with stage_timer("previews", job_id=job.id, tool=job.tool):
            records = build_page_records(
                inputs,
                output_path=target,
                preview_dir=output_dir / "previews",
            )
    except Exception:
        logger.exception("Page inspection failed for job %s", job.id)
        records = []
        warnings.append("Pratinjau halaman tidak dapat dibuat untuk hasil ini.")
    warnings.extend(preview_failures(records))

    job.page_count = len(records) or None
    job.pages_json = json.dumps([record.as_dict() for record in records]) if records else None

    set_warnings(job, warnings)
    add_log(db, job.id, "completed", f"Conversion finished ({job.output_size} bytes).")
    db.commit()


def run_conversion_job(job_id: str) -> None:
    db = SessionLocal()
    job: ConversionJob | None = None
    workdir = None
    try:
        job = db.get(ConversionJob, job_id)
        if job is None or job.status not in ACTIVE_STATUSES:
            return
        if job.cancel_requested:
            _cancelled(db, job, "Cancelled before the conversion started.")
            return

        job.status = "processing"
        job.stage = "converting"
        job.started_at = utcnow()
        add_log(db, job.id, "started", f"Tool '{job.tool}' started.")
        db.commit()

        tool = get_tool(job.tool)
        available, reason = tool.availability()
        if not available:
            _fail(db, job, reason or "This tool is unavailable.", "Tool unavailable at execution time.")
            return

        inputs, original_names, digests = _ordered_inputs(job.id)
        if not inputs:
            _fail(db, job, "Berkas yang diunggah sudah tidak tersedia. Silakan unggah ulang.")
            return

        options = json.loads(job.options_json or "{}")
        workdir = job_temp_dir(job.id)
        
        # Determine if this is a multi-input tool (processes all files at once)
        is_multi_input = tool.multiple
        
        if is_multi_input:
            # Multi-input tools (merge-pdf, merge-docx, image-to-pdf) process all files at once
            context = ConversionContext(
                inputs=inputs,
                original_names=original_names,
                options=options,
                workdir=workdir,
            )

            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"convert-{job.id[:8]}")
            future = executor.submit(tool.handler, context)
            try:
                result = future.result(timeout=settings.conversion_timeout_seconds)
            except FutureTimeout:
                future.cancel()
                _fail(db, job, "Konversi memakan waktu terlalu lama dan dihentikan. Coba berkas yang lebih kecil.")
                remove_job_outputs(job.id)
                return
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

            db.refresh(job)
            if job.cancel_requested:
                try:
                    result.path.unlink(missing_ok=True)
                except OSError:
                    pass
                _cancelled(db, job, "Cancelled while the conversion was running.")
                return

            if not result.path.exists() or result.path.stat().st_size == 0:
                _fail(db, job, "Konverter menghasilkan berkas kosong.")
                remove_job_outputs(job.id)
                return

            filename = sanitize_filename(result.filename)
            if not filename:
                filename = f"result.{tool.output}"
            output_dir = job_output_dir(job.id)
            target = output_dir / filename
            shutil.move(str(result.path), target)

            job.output_filename = filename
            job.output_path = str(target)
            job.output_size = target.stat().st_size
            job.status = "completed"
            job.stage = "completed"
            job.completed_at = utcnow()
            job.expires_at = utcnow() + timedelta(hours=settings.result_ttl_hours)
            record_outcome("completed")

            # Multi-input results (merged PDFs, image-to-PDF) are also paginated:
            # build the same page records and previews as single-file jobs so the
            # frontend reports real page counts and previews for them too.
            warnings_multi = list(result.warnings)
            try:
                records = build_page_records(
                    inputs,
                    output_path=target,
                    preview_dir=output_dir / "previews",
                )
            except Exception:
                logger.exception("Page inspection failed for job %s", job.id)
                records = []
                warnings_multi.append(
                    "Page previews could not be generated for this result."
                )
            warnings_multi.extend(preview_failures(records))

            job.page_count = len(records) or None
            job.pages_json = json.dumps([record.as_dict() for record in records]) if records else None

            set_warnings(job, warnings_multi)

            # Multi-input tools (merge, compare, signature, image-to-PDF) turn
            # several uploads into ONE result, so there are no per-input
            # results to report: the `/files/{index}/download` copies only
            # exist for per-file batch conversions. Recording `batch_results`
            # here listed every input as a separate successful file and exposed
            # download links that always answered 410.
            add_log(db, job.id, "completed", f"Multi-input conversion finished ({job.output_size} bytes).")
            db.commit()
        else:
            # Determine if this is a batch conversion (multiple input files)
            is_batch = len(inputs) > 1
            
            if is_batch:
                # Process each file (bounded worker pool) and create ZIP
                job_id = job.id
                stage_updates_stopped = threading.Event()

                def _stage(stage_name: str) -> None:
                    """Persist a progress stage while the batch job runs.

                    The batch runs in its own thread, so it writes through a
                    short-lived session instead of sharing the worker's, and it
                    stops once a timed-out job has been marked failed.
                    """
                    if stage_updates_stopped.is_set():
                        return
                    with SessionLocal() as stage_db:
                        stage_job = stage_db.get(ConversionJob, job_id)
                        if stage_job is not None:
                            stage_job.stage = stage_name
                            stage_db.commit()

                # The batch path had no timeout at all: a stuck converter (or
                # a batch of slowly hanging files) held the job in
                # "processing" forever. Run it in a thread and apply a
                # per-file budget, exactly like the single-file paths.
                batch_executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix=f"batch-{job_id[:8]}"
                )
                batch_future = batch_executor.submit(
                    measure,
                    "batch",
                    lambda: process_batch_conversion(
                        batch_id=job_id,
                        tool_id=job.tool,
                        input_files=inputs,
                        original_names=original_names,
                        options=options,
                        workdir=workdir,
                        on_stage=_stage,
                        digests=digests,
                    ),
                    job_id=job_id,
                    tool=job.tool,
                    detail=lambda r: (
                        f"files={r.total_files} ok={r.successful} "
                        f"failed={r.failed}"
                    ),
                )
                try:
                    batch_result = batch_future.result(
                        timeout=_batch_timeout_seconds(len(inputs))
                    )
                except FutureTimeout:
                    stage_updates_stopped.set()
                    batch_future.cancel()
                    _fail(
                        db,
                        job,
                        "Konversi batch memakan waktu terlalu lama dan dihentikan. "
                        "Coba lebih sedikit berkas atau berkas yang lebih kecil.",
                    )
                    remove_job_outputs(job.id)
                    return
                finally:
                    batch_executor.shutdown(wait=False, cancel_futures=True)
                
                db.refresh(job)
                if job.cancel_requested:
                    _cancelled(db, job, "Cancelled while the batch was running.")
                    return

                if batch_result.successful == 0:
                    _fail(db, job, "Semua berkas gagal dikonversi.")
                    remove_job_outputs(job.id)
                    return
                
                # Store batch results
                job.batch_results_json = json.dumps([
                    {
                        "index": r.index,
                        "original_name": r.original_name,
                        "success": r.success,
                        "output_filename": r.output_filename,
                        "output_mime": r.output_mime,
                        "error_message": r.error_message,
                        "warnings": r.warnings,
                    }
                    for r in batch_result.file_results
                ])
                
                # If we have a ZIP, use that as the main output
                if batch_result.zip_path and batch_result.zip_path.exists():
                    job.output_filename = batch_result.zip_filename
                    job.output_path = str(batch_result.zip_path)
                    job.output_size = batch_result.zip_path.stat().st_size
                    job.zip_path = str(batch_result.zip_path)
                    job.zip_filename = batch_result.zip_filename
                elif batch_result.successful == 1:
                    # Single successful file - use its output
                    success_result = next(r for r in batch_result.file_results if r.success)
                    job.output_filename = success_result.output_filename
                    job.output_path = str(success_result.output_path) if success_result.output_path else None
                    job.output_size = success_result.output_path.stat().st_size if success_result.output_path and success_result.output_path.exists() else None
                
                job.status = "completed"
                job.stage = "completed"
                job.completed_at = utcnow()
                job.expires_at = utcnow() + timedelta(hours=settings.result_ttl_hours)
                record_outcome("completed")

                # Collect all warnings (including archive-size notices)
                all_warnings = list(batch_result.warnings)
                for r in batch_result.file_results:
                    all_warnings.extend(r.warnings)
                if batch_result.failed > 0:
                    all_warnings.append(f"{batch_result.failed} dari {batch_result.total_files} berkas gagal dikonversi.")
                
                set_warnings(job, all_warnings)
                add_log(db, job.id, "completed", f"Batch conversion finished ({batch_result.successful}/{batch_result.total_files} successful).")
                db.commit()
            else:
                # Single file conversion: cache lookup, execution, previews.
                context = ConversionContext(
                    inputs=inputs,
                    original_names=original_names,
                    options=options,
                    workdir=workdir,
                )
                _run_single_conversion(
                    db, job, tool, context, inputs, options, workdir
                )

        # Uploads stay until the result expires: a failed/cancelled job can be
        # retried without a new upload, and the visual comparison page renders
        # the original against the result. Expiry deletes the whole job folder.
        if workdir is not None:
            shutil.rmtree(workdir, ignore_errors=True)
    except AppError as exc:
        if job is not None:
            _fail(db, job, exc.message)
    except Exception:
        logger.exception("Conversion job %s failed unexpectedly", job_id)
        if job is not None:
            db.rollback()
            try:
                job = db.get(ConversionJob, job_id)
                if job is not None:
                    _fail(
                        db,
                        job,
                        "Konversi gagal secara tak terduga. Berkas mungkin rusak atau menggunakan fitur yang tidak didukung.",
                    )
            except Exception:  # pragma: no cover
                logger.exception("Could not record failure for job %s", job_id)
        remove_job_outputs(job_id)
    finally:
        if job is not None:
            _discard_outputs_if_job_deleted(job_id)
        db.close()


STALE_WORKER_MESSAGE = (
    "Konversi dihentikan karena proses worker berhenti sebelum selesai. Silakan coba lagi."
)


def recover_stale_jobs() -> int:
    """Fail jobs whose worker died and will never report back.

    A row left in ``processing`` past its own hard timeout cannot still be
    running: the process that owned it is gone. Marking it failed ends the
    spinner instead of leaving it ``processing`` until the retention window
    expires. Uploads are kept so the user can retry; only outputs are dropped.
    """
    db = SessionLocal()
    recovered = 0
    try:
        jobs = list(
            db.scalars(select(ConversionJob).where(ConversionJob.status == "processing")).all()
        )
        for job in jobs:
            if job.started_at is None:
                continue
            # One timeout per uploaded file, capped like the batch runner does,
            # so a legitimately long batch is not mistaken for a dead worker.
            budget = _batch_timeout_seconds(len(read_input_manifest(job.id)) or 1)
            cutoff = utcnow() - timedelta(seconds=budget)
            # The guarded UPDATE is the claim: a second process (or the worker
            # itself) racing us affects no rows and logs nothing.
            claimed = db.execute(
                update(ConversionJob)
                .where(
                    ConversionJob.id == job.id,
                    ConversionJob.status == "processing",
                    ConversionJob.started_at < cutoff,
                )
                .values(
                    status="failed",
                    stage="failed",
                    error_message=STALE_WORKER_MESSAGE,
                    completed_at=utcnow(),
                    expires_at=utcnow() + timedelta(hours=settings.result_ttl_hours),
                )
                # The row is reloaded by the caller; evaluating the datetime
                # comparison against in-session objects is both unnecessary and
                # wrong for the naive datetimes SQLite hands back.
                .execution_options(synchronize_session=False)
            ).rowcount == 1
            if not claimed:
                continue
            record_outcome("failed")
            remove_job_outputs(job.id)
            add_log(db, job.id, "failed", "Worker stopped before the conversion finished.")
            db.commit()
            recovered += 1
        if recovered:
            logger.warning("Recovered %s job(s) whose worker stopped", recovered)
    except Exception:  # pragma: no cover - recovery must not break the loop
        logger.exception("Stale job recovery failed")
        db.rollback()
    finally:
        db.close()
    return recovered


def cleanup_expired_jobs() -> int:
    """Mark expired jobs and delete their stored files."""
    db = SessionLocal()
    removed = 0
    try:
        now = utcnow()
        jobs = list(
            db.scalars(
                select(ConversionJob).where(
                    ConversionJob.expires_at.is_not(None),
                    ConversionJob.expires_at < now,
                    # expires_at is set when the job is created, not when it
                    # finishes. Expiring a queued or processing job would delete
                    # its uploads before it ever ran (and could pull files out
                    # from under a running conversion).
                    ConversionJob.status.in_(("completed", "failed", "cancelled")),
                )
            ).all()
        )
        for job in jobs:
            remove_job_files(job.id)
            result_cache.remove(job.cache_key)
            job.status = "expired"
            job.cache_key = None
            job.output_path = None
            job.output_size = None
            # Clear everything else that describes the deleted files, so an
            # expired job does not keep advertising a ZIP or old previews.
            job.output_filename = None
            job.zip_path = None
            job.zip_filename = None
            job.batch_results_json = None
            job.pages_json = None
            job.page_count = None
            job.warnings_json = None
            add_log(db, job.id, "expired", "Files were deleted according to the retention policy.")
            removed += 1
        if jobs:
            db.commit()
    except Exception:  # pragma: no cover
        logger.exception("Cleanup failed")
        db.rollback()
    finally:
        db.close()

    # Expired conversion-results cache entries follow the same retention idea.
    try:
        removed += result_cache.purge_expired()
    except Exception:  # pragma: no cover
        logger.exception("Result cache cleanup failed")
    return removed


async def cleanup_loop() -> None:
    while True:
        await asyncio.sleep(max(60, settings.cleanup_interval_minutes * 60))
        try:
            # A crashed worker never reports back, so its row is failed before
            # the expired-file pass runs.
            await asyncio.to_thread(recover_stale_jobs)
            count = await asyncio.to_thread(cleanup_expired_jobs)
            if count:
                logger.info("Cleaned up %s expired conversion job(s)", count)
        except Exception:  # pragma: no cover
            logger.exception("Expired job cleanup iteration failed")
