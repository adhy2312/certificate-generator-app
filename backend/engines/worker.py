import logging
import time
import os
import gc
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from sqlalchemy import or_
from models import CertificateLog
from engines.certificate import generate_pdf_from_svg, generate_pdf_bytes
from engines.mailer import send_certificate_email, SMTPPoolManager
from database import SessionLocal
import config

logger = logging.getLogger(__name__)

# Concurrency lock to prevent simultaneous bulk jobs from colliding on memory/connections
_BATCH_LOCK = threading.Lock()

CHUNK_SIZE = 50


def _process_single_record(record_data: dict, send_email: bool, smtp_pool: SMTPPoolManager | None) -> tuple[int, str, str | None]:
    """
    Worker task for a single certificate record.
    Returns (record_id, new_status, error_message).
    """
    rec_id = record_data["id"]
    name = record_data["name"]
    email = record_data["email"]
    event = record_data["event"]
    tier = record_data["tier"]
    date_str = record_data["date"]
    cert_id = record_data["cert_id"]
    cert_type = record_data["cert_type"]

    try:
        if not send_email:
            pdf_path = generate_pdf_from_svg(
                name=name,
                event_name=event,
                role=tier,
                cert_date=date_str,
                cert_id=cert_id,
                cert_type=cert_type,
            )
            if not pdf_path or not os.path.exists(pdf_path):
                return rec_id, "FAILED", "PDF file missing after rendering."
            return rec_id, "GENERATED", None

        # High-throughput in-memory PDF generation (zero disk accumulation for 10k+/day)
        pdf_bytes, _ = generate_pdf_bytes(
            name=name,
            event_name=event,
            role=tier,
            cert_date=date_str,
            cert_id=cert_id,
            cert_type=cert_type,
        )

        success, err_msg = send_certificate_email(
            to_email=email,
            name=name,
            event=event,
            tier=tier,
            cert_id=cert_id,
            cert_type=cert_type,
            smtp_manager=smtp_pool,
            pdf_bytes=pdf_bytes,
        )
        if success:
            if config.MAIL_DELAY_SECONDS > 0:
                time.sleep(config.MAIL_DELAY_SECONDS)
            return rec_id, "SENT", None
        return rec_id, "FAILED", str(err_msg)[:250]

    except Exception as e:
        logger.error(f"Exception processing record {rec_id} ({name}): {e}")
        return rec_id, "FAILED", str(e)[:250]


def _is_fatal_quota_error(err_msg: str) -> bool:
    lower_err = (err_msg or "").lower()
    return any(k in lower_err for k in [
        "all configured smtp accounts have reached",
        "all configured google apps script",
        "daily email quota exceeded",
        "daily sending limit / quota exceeded",
        "no email provider configured",
    ])


def _is_fatal_auth_error(err_msg: str) -> bool:
    lower_err = (err_msg or "").lower()
    return any(k in lower_err for k in [
        "smtp auth error",
        "535 5.7.8",
        "invalid credentials",
    ])


def process_batch(batch_id: str, send_email: bool = True):
    """
    High-capacity, fault-tolerant background worker supporting 10,000+ certificates/day:
      - Concurrent ThreadPoolExecutor dispatch across configured mailers
      - Zero-disk in-memory PDF generation when emailing
      - Chunked DB commits to avoid 10,000 individual transaction overhead
      - Multi-account SMTP pool rotation & transactional API failover
      - Mid-batch cancellation detection and circuit breakers
    """
    logger.info(f"Worker queued for batch {batch_id} (send_email={send_email})")

    with _BATCH_LOCK:
        logger.info(f"Worker lock acquired. Starting processing for batch {batch_id}")
        db = SessionLocal()
        smtp_pool = None
        try:
            pending_rows = db.query(
                CertificateLog.id,
                CertificateLog.name,
                CertificateLog.email,
                CertificateLog.event,
                CertificateLog.tier,
                CertificateLog.date,
                CertificateLog.cert_id,
                CertificateLog.cert_type,
            ).filter(
                CertificateLog.batch_id == batch_id,
                or_(CertificateLog.status == "PENDING", CertificateLog.status == None)
            ).order_by(CertificateLog.id.asc()).all()

            if not pending_rows:
                time.sleep(0.5)
                pending_rows = db.query(
                    CertificateLog.id,
                    CertificateLog.name,
                    CertificateLog.email,
                    CertificateLog.event,
                    CertificateLog.tier,
                    CertificateLog.date,
                    CertificateLog.cert_id,
                    CertificateLog.cert_type,
                ).filter(
                    CertificateLog.batch_id == batch_id,
                    or_(CertificateLog.status == "PENDING", CertificateLog.status == None)
                ).order_by(CertificateLog.id.asc()).all()

            total_records = len(pending_rows)
            logger.info(f"Batch {batch_id}: found {total_records} pending record(s) to process.")
            if total_records == 0:
                return

            record_dicts = [
                {
                    "id": r[0],
                    "name": r[1],
                    "email": r[2],
                    "event": r[3],
                    "tier": r[4],
                    "date": r[5],
                    "cert_id": r[6],
                    "cert_type": r[7],
                }
                for r in pending_rows
            ]

            if send_email:
                pool = SMTPPoolManager(delay_between_sends=0.0)
                if pool.has_accounts():
                    smtp_pool = pool
                    smtp_pool.connect_all()

            max_workers = config.MAX_CONCURRENT_MAILERS if send_email else min(4, config.MAX_CONCURRENT_MAILERS)
            halted = False

            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                for start in range(0, total_records, CHUNK_SIZE):
                    # Check if batch was cancelled between chunks
                    db.expire_all()
                    cancelled_exists = db.query(CertificateLog.id).filter(
                        CertificateLog.batch_id == batch_id,
                        CertificateLog.status == "CANCELLED"
                    ).first()
                    if cancelled_exists:
                        logger.info(f"Batch {batch_id} was cancelled by user. Halting pipeline.")
                        break

                    chunk = record_dicts[start:start + CHUNK_SIZE]
                    futures = {
                        executor.submit(_process_single_record, rec, send_email, smtp_pool): rec
                        for rec in chunk
                    }

                    sent_ids = []
                    generated_ids = []
                    failed_updates = []
                    fatal_quota_msg = None
                    fatal_auth_msg = None

                    for fut in as_completed(futures):
                        rec_id, new_status, err_msg = fut.result()
                        if new_status == "SENT":
                            sent_ids.append(rec_id)
                        elif new_status == "GENERATED":
                            generated_ids.append(rec_id)
                        else:
                            failed_updates.append((rec_id, err_msg))
                            if err_msg and _is_fatal_quota_error(err_msg):
                                fatal_quota_msg = err_msg
                            elif err_msg and _is_fatal_auth_error(err_msg):
                                fatal_auth_msg = err_msg

                    # Bulk-commit chunk results
                    if sent_ids:
                        db.query(CertificateLog).filter(CertificateLog.id.in_(sent_ids)).update(
                            {CertificateLog.status: "SENT", CertificateLog.error_message: None},
                            synchronize_session=False,
                        )
                    if generated_ids:
                        db.query(CertificateLog).filter(CertificateLog.id.in_(generated_ids)).update(
                            {CertificateLog.status: "GENERATED", CertificateLog.error_message: None},
                            synchronize_session=False,
                        )
                    for rec_id, err_msg in failed_updates:
                        db.query(CertificateLog).filter(CertificateLog.id == rec_id).update(
                            {CertificateLog.status: "FAILED", CertificateLog.error_message: err_msg},
                            synchronize_session=False,
                        )
                    db.commit()

                    processed_so_far = min(start + len(chunk), total_records)
                    logger.info(
                        f"Batch {batch_id} chunk [{processed_so_far}/{total_records}]: "
                        f"sent={len(sent_ids)}, generated={len(generated_ids)}, failed={len(failed_updates)}"
                    )

                    # Trip circuit breaker only if all providers hit quota or auth failed
                    if fatal_quota_msg and len(sent_ids) == 0:
                        logger.critical(f"All email providers exhausted! Tripping circuit breaker: {fatal_quota_msg}")
                        db.query(CertificateLog).filter(
                            CertificateLog.batch_id == batch_id,
                            CertificateLog.status == "PENDING"
                        ).update({
                            CertificateLog.status: "FAILED",
                            CertificateLog.error_message: fatal_quota_msg[:250],
                        }, synchronize_session=False)
                        db.commit()
                        halted = True
                        break

                    if fatal_auth_msg and len(sent_ids) == 0:
                        logger.critical(f"SMTP Authentication failure! Tripping circuit breaker: {fatal_auth_msg}")
                        db.query(CertificateLog).filter(
                            CertificateLog.batch_id == batch_id,
                            CertificateLog.status == "PENDING"
                        ).update({
                            CertificateLog.status: "FAILED",
                            CertificateLog.error_message: "SMTP authentication failed. Verify SENDER_EMAIL / SENDER_PASS.",
                        }, synchronize_session=False)
                        db.commit()
                        halted = True
                        break

                    gc.collect()

            if not halted:
                logger.info(f"Batch {batch_id} processing cycle completed.")

        except Exception as batch_err:
            logger.error(f"Fatal error in batch worker {batch_id}: {batch_err}")
        finally:
            if smtp_pool:
                smtp_pool.close()
            db.close()
            gc.collect()
