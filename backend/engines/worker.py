import logging
import time
import os
import gc
import uuid
import socket
import threading
import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from sqlalchemy import or_, and_, text
from sqlalchemy.orm import Session

import config
from database import SessionLocal, IS_SQLITE
from models import CertificateLog, BatchJob, DeliveryAttempt
from engines.certificate import generate_pdf_from_svg, generate_pdf_bytes
from engines.mailer import (
    dispatch_certificate_delivery,
    compute_backoff_seconds,
    RETRYABLE_ERRORS,
    ErrorClass,
    utcnow,
)

logger = logging.getLogger(__name__)

_sqlite_claim_lock = threading.Lock()
_active_batch_locks_guard = threading.Lock()
_active_batch_locks: dict[str, threading.Lock] = {}


def _get_batch_lock(batch_id: str) -> threading.Lock:
    with _active_batch_locks_guard:
        if batch_id not in _active_batch_locks:
            _active_batch_locks[batch_id] = threading.Lock()
        return _active_batch_locks[batch_id]


def make_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


def recover_stale_jobs(db: Session, lease_seconds: int | None = None) -> dict:
    """
    Safely recovers stale PROCESSING records after a worker crash or server restart.
    NEVER blindly marks PENDING/QUEUED records as FAILED, and NEVER resends records
    that already have an ACCEPTED or UNKNOWN DeliveryAttempt.
    """
    lease = lease_seconds if lease_seconds is not None else config.WORKER_LEASE_SECONDS
    cutoff = utcnow() - datetime.timedelta(seconds=lease)

    stale_rows = db.query(CertificateLog).filter(
        CertificateLog.status == "PROCESSING",
        or_(CertificateLog.locked_at == None, CertificateLog.locked_at < cutoff),
    ).all()

    recovered_pending = 0
    recovered_sent = 0
    recovered_unknown = 0

    for row in stale_rows:
        prior_accepted = db.query(DeliveryAttempt).filter(
            DeliveryAttempt.cert_id == row.cert_id,
            DeliveryAttempt.status == "ACCEPTED",
        ).first()
        if prior_accepted:
            row.status = "SENT"
            row.provider_name = prior_accepted.provider_name
            row.provider_message_id = prior_accepted.provider_message_id
            row.locked_by = None
            row.locked_at = None
            recovered_sent += 1
            continue

        prior_unknown = db.query(DeliveryAttempt).filter(
            DeliveryAttempt.cert_id == row.cert_id,
            DeliveryAttempt.status == "UNKNOWN",
        ).first()
        if prior_unknown:
            row.status = "UNKNOWN"
            row.error_message = "Recovered after restart with ambiguous prior provider outcome."
            row.locked_by = None
            row.locked_at = None
            recovered_unknown += 1
            continue

        row.status = "PENDING"
        row.locked_by = None
        row.locked_at = None
        recovered_pending += 1

    # Release expired batch leases
    expired_batches = db.query(BatchJob).filter(
        BatchJob.status == "PROCESSING",
        BatchJob.lease_expires_at != None,
        BatchJob.lease_expires_at < cutoff,
    ).all()
    for bj in expired_batches:
        bj.worker_id = None
        bj.lease_expires_at = None

    if stale_rows or expired_batches:
        db.commit()
        logger.info(
            f"[Recovery] stale={len(stale_rows)} (pending={recovered_pending}, sent={recovered_sent}, unknown={recovered_unknown}), "
            f"expired_batches={len(expired_batches)}"
        )

    return {
        "recovered_pending": recovered_pending,
        "recovered_sent": recovered_sent,
        "recovered_unknown": recovered_unknown,
        "expired_batches": len(expired_batches),
    }


def claim_next_chunk(
    db: Session,
    worker_id: str,
    batch_id: str | None = None,
    chunk_size: int | None = None,
) -> list[int]:
    """
    Atomically claims up to `chunk_size` ready records for processing.
    Uses PostgreSQL `FOR UPDATE SKIP LOCKED` when on Postgres, and serialized
    locking when on SQLite.
    """
    limit = chunk_size or config.WORKER_CHUNK_SIZE
    now = utcnow()

    def _claim() -> list[int]:
        q = db.query(CertificateLog.id).filter(
            CertificateLog.status.in_(["QUEUED", "PENDING", "RETRYING"]),
            or_(CertificateLog.next_retry_at == None, CertificateLog.next_retry_at <= now),
        )
        if batch_id is not None:
            q = q.filter(CertificateLog.batch_id == batch_id)
        q = q.order_by(CertificateLog.id.asc()).limit(limit)
        if not IS_SQLITE:
            q = q.with_for_update(skip_locked=True)

        ids = [r[0] for r in q.all()]
        if not ids:
            return []

        db.query(CertificateLog).filter(CertificateLog.id.in_(ids)).update(
            {
                CertificateLog.status: "PROCESSING",
                CertificateLog.locked_by: worker_id,
                CertificateLog.locked_at: now,
            },
            synchronize_session=False,
        )
        db.commit()
        return ids

    if IS_SQLITE:
        with _sqlite_claim_lock:
            return _claim()
    return _claim()


def _process_claimed_record(record_id: int, worker_id: str, send_email_override: bool | None = None) -> tuple[int, str]:
    """Processes a single claimed CertificateLog row in its own DB session."""
    db = SessionLocal()
    try:
        rec = db.query(CertificateLog).filter(CertificateLog.id == record_id).first()
        if not rec:
            return record_id, "MISSING"

        # Check batch cancellation & send_email flag
        send_email = send_email_override
        if rec.batch_id:
            bj = db.query(BatchJob).filter(BatchJob.batch_id == rec.batch_id).first()
            if bj:
                if bj.status == "CANCELLED":
                    rec.status = "CANCELLED"
                    rec.locked_by = None
                    rec.locked_at = None
                    db.commit()
                    return record_id, "CANCELLED"
                if send_email is None:
                    send_email = bj.send_email
        if send_email is None:
            send_email = True

        if not send_email:
            try:
                pdf_path = generate_pdf_from_svg(
                    name=rec.name,
                    event_name=rec.event,
                    role=rec.tier,
                    cert_date=rec.date,
                    cert_id=rec.cert_id,
                    cert_type=rec.cert_type,
                )
                if not pdf_path or not os.path.exists(pdf_path):
                    rec.status = "FAILED"
                    rec.error_message = "PDF file missing after rendering."
                    rec.last_error_code = "PDF_MISSING"
                else:
                    rec.status = "GENERATED"
                    rec.error_message = None
                    rec.last_error_code = None
            except Exception as gen_err:
                rec.status = "FAILED"
                rec.error_message = f"PDF render error: {gen_err}"[:250]
                rec.last_error_code = "PDF_RENDER_ERROR"
            rec.locked_by = None
            rec.locked_at = None
            db.commit()
            return record_id, rec.status

        # Generate in-memory PDF for email attachment (zero disk accumulation)
        try:
            pdf_bytes, _ = generate_pdf_bytes(
                name=rec.name,
                event_name=rec.event,
                role=rec.tier,
                cert_date=rec.date,
                cert_id=rec.cert_id,
                cert_type=rec.cert_type,
            )
        except Exception as gen_err:
            rec.status = "FAILED"
            rec.error_message = f"PDF render error: {gen_err}"[:250]
            rec.last_error_code = "PDF_RENDER_ERROR"
            rec.locked_by = None
            rec.locked_at = None
            db.commit()
            return record_id, "FAILED"

        result = dispatch_certificate_delivery(db, rec, pdf_bytes)
        rec.attempt_count = (rec.attempt_count or 0) + 1
        rec.provider_name = result.provider_name

        if result.outcome == "ACCEPTED":
            rec.status = "SENT"
            rec.provider_message_id = result.provider_message_id
            rec.error_message = None
            rec.last_error_code = None
            rec.next_retry_at = None
        elif result.outcome == "UNKNOWN":
            rec.status = "UNKNOWN"
            rec.last_error_code = ErrorClass.AMBIGUOUS_OUTCOME.value
            rec.error_message = (result.error_message or "Ambiguous provider response; manual check required.")[:250]
            rec.next_retry_at = None
        elif (
            result.error_class in RETRYABLE_ERRORS
            and rec.attempt_count < config.MAX_RETRY_ATTEMPTS
        ):
            delay = compute_backoff_seconds(rec.attempt_count, result.retry_after_seconds)
            rec.status = "RETRYING"
            rec.next_retry_at = utcnow() + datetime.timedelta(seconds=delay)
            rec.last_error_code = result.error_class.value
            rec.error_message = (result.error_message or "Temporary error; scheduled retry.")[:250]
        else:
            rec.status = "DEFERRED" if result.outcome == "DEFERRED" else "FAILED"
            rec.last_error_code = result.error_class.value if result.error_class else "DISPATCH_FAILED"
            rec.error_message = (result.error_message or "Email dispatch failed.")[:250]
            rec.next_retry_at = None

        rec.locked_by = None
        rec.locked_at = None
        db.commit()

        if config.MAIL_DELAY_SECONDS > 0:
            time.sleep(config.MAIL_DELAY_SECONDS)

        return record_id, rec.status

    except Exception as exc:
        logger.error(f"Worker {worker_id} exception on record {record_id}: {exc}")
        try:
            db.rollback()
            rec = db.query(CertificateLog).filter(CertificateLog.id == record_id).first()
            if rec:
                rec.status = "FAILED"
                rec.error_message = str(exc)[:250]
                rec.locked_by = None
                rec.locked_at = None
                db.commit()
        except Exception:
            db.rollback()
        return record_id, "FAILED"
    finally:
        db.close()


def refresh_batch_job_status(db: Session, batch_id: str):
    """Updates BatchJob summary status from its CertificateLog rows."""
    from sqlalchemy import func
    bj = db.query(BatchJob).filter(BatchJob.batch_id == batch_id).first()
    if not bj or bj.status == "CANCELLED":
        return

    counts = dict(
        db.query(CertificateLog.status, func.count(CertificateLog.id))
        .filter(CertificateLog.batch_id == batch_id)
        .group_by(CertificateLog.status)
        .all()
    )
    active = sum(counts.get(s, 0) for s in ("QUEUED", "PENDING", "PROCESSING", "RETRYING"))
    failed = sum(counts.get(s, 0) for s in ("FAILED", "BOUNCED", "DEFERRED", "UNKNOWN"))
    succeeded = sum(counts.get(s, 0) for s in ("SENT", "DELIVERED", "GENERATED"))
    now = utcnow()

    if active > 0:
        bj.status = "PROCESSING"
        if not bj.started_at:
            bj.started_at = now
    else:
        bj.completed_at = now
        if failed == 0 and succeeded > 0:
            bj.status = "COMPLETED"
        elif succeeded > 0 and failed > 0:
            bj.status = "PARTIAL"
        elif failed > 0 and succeeded == 0:
            bj.status = "FAILED"
    db.commit()


def process_batch(batch_id: str, send_email: bool = True):
    """
    Processes all ready records for a specific batch using atomic claiming
    and bounded ThreadPoolExecutor concurrency.
    """
    batch_lock = _get_batch_lock(batch_id)
    if not batch_lock.acquire(blocking=False):
        logger.info(f"Batch {batch_id} is already being processed by another local worker.")
        return

    worker_id = make_worker_id()
    try:
        db = SessionLocal()
        try:
            bj = db.query(BatchJob).filter(BatchJob.batch_id == batch_id).first()
            if bj:
                if bj.status == "CANCELLED":
                    return
                bj.status = "PROCESSING"
                bj.worker_id = worker_id
                bj.lease_expires_at = utcnow() + datetime.timedelta(seconds=config.WORKER_LEASE_SECONDS)
                if not bj.started_at:
                    bj.started_at = utcnow()
                db.commit()
        finally:
            db.close()

        max_workers = config.MAX_CONCURRENT_MAILERS if send_email else min(4, config.MAX_CONCURRENT_MAILERS)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            while True:
                db = SessionLocal()
                try:
                    bj = db.query(BatchJob).filter(BatchJob.batch_id == batch_id).first()
                    if bj and bj.status == "CANCELLED":
                        break
                    if bj:
                        bj.lease_expires_at = utcnow() + datetime.timedelta(seconds=config.WORKER_LEASE_SECONDS)
                        db.commit()

                    claimed_ids = claim_next_chunk(db, worker_id, batch_id=batch_id)
                finally:
                    db.close()

                if not claimed_ids:
                    # Check if any RETRYING rows are waiting for next_retry_at
                    db = SessionLocal()
                    try:
                        waiting_retry = db.query(CertificateLog.next_retry_at).filter(
                            CertificateLog.batch_id == batch_id,
                            CertificateLog.status == "RETRYING",
                        ).order_by(CertificateLog.next_retry_at.asc()).first()
                    finally:
                        db.close()

                    if waiting_retry and waiting_retry[0]:
                        wait_sec = max(0.2, min(5.0, (waiting_retry[0] - utcnow()).total_seconds()))
                        time.sleep(wait_sec)
                        continue
                    break

                futures = [
                    executor.submit(_process_claimed_record, rid, worker_id, send_email)
                    for rid in claimed_ids
                ]
                for fut in as_completed(futures):
                    fut.result()

                gc.collect()

        db = SessionLocal()
        try:
            refresh_batch_job_status(db, batch_id)
            bj = db.query(BatchJob).filter(BatchJob.batch_id == batch_id).first()
            if bj:
                bj.worker_id = None
                bj.lease_expires_at = None
                db.commit()
        finally:
            db.close()
    finally:
        batch_lock.release()


class DurableWorkerLoop:
    """Continuous PostgreSQL/SQLite-backed worker loop for standalone or embedded execution."""
    def __init__(self):
        self.worker_id = make_worker_id()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start_background(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self.run_forever, name="durable-cert-worker", daemon=True)
        self._thread.start()
        logger.info(f"Durable worker thread started ({self.worker_id})")

    def stop(self, timeout: float = 5.0):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def run_once(self) -> int:
        """Executes a single poll-and-claim cycle. Returns number of records processed."""
        db = SessionLocal()
        try:
            recover_stale_jobs(db)
            claimed_ids = claim_next_chunk(db, self.worker_id, batch_id=None)
        finally:
            db.close()

        if not claimed_ids:
            return 0

        batch_ids_touched = set()
        with ThreadPoolExecutor(max_workers=config.MAX_CONCURRENT_MAILERS) as executor:
            futures = [
                executor.submit(_process_claimed_record, rid, self.worker_id, None)
                for rid in claimed_ids
            ]
            for fut in as_completed(futures):
                fut.result()

        db = SessionLocal()
        try:
            rows = db.query(CertificateLog.batch_id).filter(CertificateLog.id.in_(claimed_ids)).distinct().all()
            for (bid,) in rows:
                if bid:
                    batch_ids_touched.add(bid)
            for bid in batch_ids_touched:
                refresh_batch_job_status(db, bid)
        finally:
            db.close()

        gc.collect()
        return len(claimed_ids)

    def run_forever(self):
        while not self._stop_event.is_set():
            try:
                processed = self.run_once()
                if processed == 0:
                    self._stop_event.wait(config.WORKER_POLL_INTERVAL)
            except Exception as e:
                logger.error(f"DurableWorkerLoop error: {e}")
                self._stop_event.wait(config.WORKER_POLL_INTERVAL)
