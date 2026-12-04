import logging
import uuid
import os
import re
import hmac
import hashlib
import base64
import zipfile
import tempfile
import time
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Depends, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy.orm import Session
from pydantic import BaseModel, validator, EmailStr
from typing import List, Optional

import config
from engines.parser import process_source
from engines.certificate import generate_pdf_from_svg, generate_pdf_bytes
from engines.mailer import (
    dispatch_certificate_delivery,
    get_mail_capacity_status,
    verify_resend_webhook,
    verify_brevo_webhook,
    verify_mailgun_webhook,
    get_window_key,
    utcnow,
)
from engines.worker import process_batch, recover_stale_jobs, DurableWorkerLoop, refresh_batch_job_status
from engines.cleanup import run_cleanup
from database import engine, Base, get_db, init_db, SessionLocal
from models import (
    CertificateLog,
    BatchJob,
    EmailProviderConfig,
    EmailQuotaUsage,
    RecipientSuppression,
    ProviderWebhookEvent,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Rate limiting: simple in-memory store (resets on server restart)
# ---------------------------------------------------------------------------
_login_attempts: dict = {}  # ip -> (count, window_start_epoch)
MAX_LOGIN_ATTEMPTS = 10
LOGIN_WINDOW_SECONDS = 300  # 5 minutes

def get_client_ip(request: Request) -> str:
    """Extract real client IP from Cloudflare / Render proxy headers or fallback to request.client."""
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip()
    x_forwarded_for = request.headers.get("x-forwarded-for")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"

def check_rate_limit(ip: str):
    now = time.time()
    # Periodically evict stale entries to prevent unbounded memory growth
    if len(_login_attempts) > 1000:
        stale = [k for k, (_, ts) in _login_attempts.items() if now - ts > LOGIN_WINDOW_SECONDS]
        for k in stale:
            _login_attempts.pop(k, None)

    entry = _login_attempts.get(ip, (0, now))
    count, window_start = entry
    if now - window_start > LOGIN_WINDOW_SECONDS:
        # Reset window
        _login_attempts[ip] = (1, now)
        return
    count += 1
    _login_attempts[ip] = (count, window_start)
    if count > MAX_LOGIN_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail=f"Too many attempts. Please wait {LOGIN_WINDOW_SECONDS // 60} minutes."
        )

def reset_rate_limit(ip: str):
    """Reset rate limit counter on successful action."""
    if ip in _login_attempts:
        _login_attempts.pop(ip, None)


# ---------------------------------------------------------------------------
# Admin Authentication & Signed Session Tokens
# ---------------------------------------------------------------------------
TOKEN_TTL_SECONDS = 86400  # 24 hours


def _verify_admin_password(candidate: str) -> bool:
    """Constant-time password check; fails closed if GATEKEEPER_PASSWORD is unset."""
    configured = config.GATEKEEPER_PASSWORD
    if not configured:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), configured.encode("utf-8"))


def _issue_admin_token() -> str:
    exp = int(time.time()) + TOKEN_TTL_SECONDS
    payload = f"admin:{exp}".encode("utf-8")
    sig = hmac.new(config.GATEKEEPER_PASSWORD.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    raw = f"{exp}.{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _verify_admin_token(token: str) -> bool:
    if not token or not config.GATEKEEPER_PASSWORD:
        return False
    try:
        decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        exp_str, sig = decoded.split(".", 1)
        exp = int(exp_str)
        if exp < int(time.time()):
            return False
        expected_sig = hmac.new(
            config.GATEKEEPER_PASSWORD.encode("utf-8"),
            f"admin:{exp}".encode("utf-8"),
            hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(sig, expected_sig)
    except Exception:
        return False


def require_admin(request: Request):
    """Dependency enforcing valid admin session token on protected endpoints."""
    if not config.GATEKEEPER_PASSWORD:
        raise HTTPException(status_code=503, detail="Admin authentication is not configured on server.")
    auth_header = request.headers.get("authorization", "")
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.headers.get("x-admin-token", "").strip()
    if not token:
        token = request.query_params.get("token", "").strip()
    if not _verify_admin_token(token):
        raise HTTPException(status_code=401, detail="Unauthorized: Valid admin session required.")


def _mask_email(email: str) -> str:
    if not email or "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "*" * max(1, len(local) - 1)
    else:
        masked_local = local[:2] + "*" * min(5, len(local) - 2)
    return f"{masked_local}@{domain}"


# ---------------------------------------------------------------------------
# Auto-cleanup background task (remove PDFs older than 2 hours)
# ---------------------------------------------------------------------------
async def cleanup_pdfs_loop():
    while True:
        try:
            now = time.time()
            for filename in os.listdir(config.OUTPUT_DIR):
                if filename.endswith(".pdf"):
                    file_path = os.path.join(config.OUTPUT_DIR, filename)
                    if os.stat(file_path).st_mtime < now - 7200:
                        os.remove(file_path)
        except Exception as e:
            logger.error(f"Cleanup error: {e}")
        await asyncio.sleep(3600)


# ---------------------------------------------------------------------------
# Scheduled DB cleanup loop — runs every 6 hours to prune old records when
# Supabase storage approaches the free-tier 500 MB limit.
# ---------------------------------------------------------------------------
async def scheduled_db_cleanup_loop():
    # Wait 60s on startup so the DB has time to initialise
    await asyncio.sleep(60)
    while True:
        try:
            db = next(get_db())
            try:
                result = run_cleanup(db)
                if result["triggered"]:
                    logger.info(f"[Scheduled Cleanup] {result['message']} | DB size: {result['db_size_mb']} MB")
            finally:
                db.close()
        except Exception as e:
            logger.error(f"[Scheduled Cleanup] Error during DB cleanup: {e}")
        # Run every 6 hours
        await asyncio.sleep(6 * 3600)


_embedded_worker: DurableWorkerLoop | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _embedded_worker
    init_db()

    # Safely recover any stale PROCESSING records from abrupt restarts (never marks PENDING as FAILED)
    try:
        with SessionLocal() as db_session:
            recover_stale_jobs(db_session)
    except Exception as recovery_err:
        logger.error(f"Error recovering stale jobs on startup: {recovery_err}")

    if config.ENABLE_EMBEDDED_WORKER:
        _embedded_worker = DurableWorkerLoop()
        _embedded_worker.start_background()

    # Start auto-cleanup background tasks
    pdf_task = asyncio.create_task(cleanup_pdfs_loop())
    db_cleanup_task = asyncio.create_task(scheduled_db_cleanup_loop())
    yield
    if _embedded_worker:
        _embedded_worker.stop()
    pdf_task.cancel()
    db_cleanup_task.cancel()


app = FastAPI(title="ISTE CertHub API", lifespan=lifespan)

# ---------------------------------------------------------------------------
# CRITICAL: Raw low-level CORS middleware.
# FastAPI's built-in CORSMiddleware has a known bug: if an exception is raised
# DURING request body parsing (e.g. a malformed multipart upload), the error
# response is emitted BEFORE the middleware chain runs, so no CORS header is
# attached and the browser sees it as a CORS failure.
# This raw middleware runs at the very bottom of the stack and forcefully
# injects the header onto every response, including crash responses.
# ---------------------------------------------------------------------------
@app.middleware("http")
async def force_cors(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception as exc:
        # Unhandled exception — return a clean JSON 500 with CORS header
        response = JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "*"
    return response

# Also keep the built-in middleware for preflight OPTIONS requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(level=logging.INFO)


# ---------------------------------------------------------------------------
# Global exception handlers — always include CORS so the browser sees the
# actual error instead of a phantom "No CORS header" failure.
# ---------------------------------------------------------------------------
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "*",
            "Access-Control-Allow-Headers": "*",
        },
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": str(exc)},
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "*",
            "Access-Control-Allow-Headers": "*",
        },
    )

@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {exc}")
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "*",
            "Access-Control-Allow-Headers": "*",
        },
    )


MAX_STR = 200  # max length for text fields

class PasswordRequest(BaseModel):
    password: str

    @validator("password")
    def password_length(cls, v):
        if len(v) > 128:
            raise ValueError("Password too long")
        return v


class SingleProcessRequest(BaseModel):
    name: str
    email: str
    event: str
    tier: str
    date: str = ""
    cert_type: str = "Certificate of Participation"
    send_email: bool = True

    @validator("name", "event", "tier", "cert_type")
    def no_oversized_strings(cls, v):
        if len(v) > MAX_STR:
            raise ValueError(f"Field exceeds maximum length of {MAX_STR} characters")
        return v.strip()

    @validator("email")
    def valid_email(cls, v):
        if len(v) > 254 or "@" not in v:
            raise ValueError("Invalid email address")
        return v.strip()

    @validator("date")
    def safe_date(cls, v):
        if len(v) > 50:
            raise ValueError("Date field too long")
        return v.strip()


class BulkProcessRequest(BaseModel):
    records: List[dict]
    event: str
    date: Optional[str] = None
    cert_type: str = "Certificate of Participation"
    send_email: bool = True
    request_idempotency_key: Optional[str] = None

    @validator("records")
    def limit_records(cls, v):
        if len(v) > config.MAX_BATCH_RECORDS:
            raise ValueError(f"Bulk jobs are limited to {config.MAX_BATCH_RECORDS} records per batch")
        return v

    @validator("event", "cert_type")
    def no_oversized_strings(cls, v):
        if v and len(v) > MAX_STR:
            raise ValueError(f"Field exceeds maximum length of {MAX_STR} characters")
        return v.strip() if v else v


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health_check(db: Session = Depends(get_db)):
    """Health check verifying database connectivity."""
    from sqlalchemy import text
    try:
        db.execute(text("SELECT 1"))
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {e}")
    return {
        "status": "ok",
        "service": "ISTE CertHub API",
        "database": "connected",
        "embedded_worker": config.ENABLE_EMBEDDED_WORKER,
    }


@app.post("/api/admin/cleanup")
async def trigger_cleanup(
    req: PasswordRequest,
    request: Request,
    db: Session = Depends(get_db)
):
    """Manually trigger the database cleanup agent.
    Requires the GATEKEEPER_PASSWORD for authorization.
    Optionally force the cleanup even if storage is below the threshold
    by passing ?force=true as a query parameter.
    """
    client_ip = get_client_ip(request)
    check_rate_limit(client_ip)
    if not config.GATEKEEPER_PASSWORD:
        raise HTTPException(status_code=503, detail="Admin password is not configured on server.")
    if not _verify_admin_password(req.password):
        raise HTTPException(status_code=401, detail="Invalid password")

    reset_rate_limit(client_ip)
    force = request.query_params.get("force", "false").lower() == "true"
    result = run_cleanup(db, force=force)
    return result


@app.get("/api/admin/mail-status", dependencies=[Depends(require_admin)])
async def mail_status(db: Session = Depends(get_db)):
    """Returns configured/approved provider quotas, real usage counters, queue size, and active jobs."""
    status = get_mail_capacity_status(db)
    queue_size = db.query(CertificateLog).filter(
        CertificateLog.status.in_(["QUEUED", "PENDING", "RETRYING", "PROCESSING"])
    ).count()
    active_jobs = db.query(BatchJob).filter(
        BatchJob.status.in_(["QUEUED", "PROCESSING"])
    ).count()
    status["queue_size"] = queue_size
    status["active_jobs"] = active_jobs
    return status


@app.get("/api/admin/deliverability-guidance", dependencies=[Depends(require_admin)])
async def deliverability_guidance():
    """Returns verified domain configuration and SPF/DKIM/DMARC guidance."""
    domain = config.VERIFIED_SENDING_DOMAIN or (
        config.RESEND_FROM_EMAIL.split("@")[-1]
        if "@" in (config.RESEND_FROM_EMAIL or "")
        else (config.SENDER_EMAIL.split("@")[-1] if "@" in (config.SENDER_EMAIL or "") else "")
    )
    return {
        "verified_sending_domain": domain or None,
        "spf": {
            "required": True,
            "guidance": "Publish a single SPF TXT record at your domain root authorizing your transactional provider (e.g. include:amazonses.com or provider-specified SPF).",
        },
        "dkim": {
            "required": True,
            "guidance": "Add the 2–3 CNAME/TXT DKIM records generated by Resend/Brevo/Mailgun and confirm 'Verified' status before dispatching batches.",
        },
        "dmarc": {
            "required": True,
            "guidance": f"Publish `_dmarc.{domain or 'yourdomain.com'}` TXT record: `v=DMARC1; p=quarantine; rua=mailto:postmaster@{domain or 'yourdomain.com'}`.",
        },
        "webhooks": {
            "resend": "/api/webhooks/resend",
            "brevo": "/api/webhooks/brevo",
            "mailgun": "/api/webhooks/mailgun",
        },
    }


@app.post("/api/verify-password")
async def verify_password(req: PasswordRequest, request: Request):
    client_ip = get_client_ip(request)
    check_rate_limit(client_ip)
    if not config.GATEKEEPER_PASSWORD:
        raise HTTPException(status_code=503, detail="Admin password is not configured on server.")
    if _verify_admin_password(req.password):
        reset_rate_limit(client_ip)
        return {"success": True, "token": _issue_admin_token()}
    raise HTTPException(status_code=401, detail="Invalid password")


@app.post("/api/parse-preview", dependencies=[Depends(require_admin)])
async def parse_preview(request: Request):
    """
    Accepts either:
      - multipart/form-data with a 'file' field (CSV/XLSX upload)
      - multipart/form-data with a 'url' field (Google Sheets link)
    Reads the body manually to avoid FastAPI's UploadFile multipart
    parsing bug that crashes before the CORS middleware runs.
    """
    MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB (supports 10,000+ row files)
    try:
        content_type = request.headers.get("content-type", "")

        # --- Raw body size guard ---
        body = await request.body()
        if len(body) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="File too large. Maximum size is 5 MB.")

        # --- Route by content type ---
        if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
            form = await request.form()

            url_val = form.get("url")
            file_val = form.get("file")

            if file_val and hasattr(file_val, "read"):
                contents = await file_val.read()
                records = process_source(file_data=contents)
            elif url_val:
                records = process_source(url=str(url_val))
            else:
                raise HTTPException(status_code=400, detail="Provide a Google Sheets URL or upload a file.")
        else:
            raise HTTPException(status_code=400, detail="Unsupported content type. Use multipart/form-data.")

        return {"records": records[:3], "full_records": records}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/jobs/single", dependencies=[Depends(require_admin)])
async def process_single(req: SingleProcessRequest, db: Session = Depends(get_db)):
    logger.info(f"Processing single generation for {req.name}")
    clean_name = req.name.strip().title()
    clean_email = req.email.strip().lower()
    clean_cert_type = "Certificate of Participation" if req.cert_type == "CERT_Template" else req.cert_type
    cert_log = CertificateLog(
        name=clean_name, email=clean_email, event=req.event, tier=req.tier,
        date=req.date, cert_type=clean_cert_type
    )
    db.add(cert_log)
    db.commit()
    db.refresh(cert_log)

    if not req.send_email:
        try:
            pdf_path = generate_pdf_from_svg(clean_name, req.event, req.tier, req.date, cert_log.cert_id, cert_log.cert_type)
        except Exception as gen_err:
            cert_log.status = "FAILED"
            cert_log.error_message = f"Generation failed: {gen_err}"[:250]
            db.commit()
            raise HTTPException(status_code=500, detail=f"PDF generation failed: {gen_err}")

        if not pdf_path or not os.path.exists(pdf_path):
            cert_log.status = "FAILED"
            cert_log.error_message = "PDF file missing after generation."
            db.commit()
            raise HTTPException(status_code=500, detail="PDF generation failed: output file missing.")

        cert_log.status = "GENERATED"
        cert_log.error_message = None
        db.commit()
        return FileResponse(
            pdf_path,
            media_type="application/pdf",
            filename=f"{re.sub(r'[^a-zA-Z0-9_-]', '_', clean_name)}_Certificate.pdf"
        )

    try:
        pdf_bytes, _ = generate_pdf_bytes(clean_name, req.event, req.tier, req.date, cert_log.cert_id, cert_log.cert_type)
    except Exception as gen_err:
        cert_log.status = "FAILED"
        cert_log.error_message = f"Generation failed: {gen_err}"[:250]
        db.commit()
        raise HTTPException(status_code=500, detail=f"PDF generation failed: {gen_err}")

    res = dispatch_certificate_delivery(db, cert_log, pdf_bytes)
    cert_log.attempt_count = (cert_log.attempt_count or 0) + 1
    cert_log.provider_name = res.provider_name
    if res.outcome == "ACCEPTED":
        cert_log.status = "SENT"
        cert_log.provider_message_id = res.provider_message_id
        cert_log.error_message = None
        cert_log.last_error_code = None
        db.commit()
        return {"success": True, "message": "Certificate generated and sent", "cert_id": cert_log.cert_id, "provider": res.provider_name}

    if res.outcome == "UNKNOWN":
        cert_log.status = "UNKNOWN"
        cert_log.last_error_code = res.error_class.value if res.error_class else "AMBIGUOUS_OUTCOME"
        cert_log.error_message = str(res.error_message)[:250]
        db.commit()
        raise HTTPException(
            status_code=502,
            detail="Submission outcome ambiguous (UNKNOWN). Check provider dashboard before retrying to avoid duplicate email."
        )

    cert_log.status = "DEFERRED" if res.outcome == "DEFERRED" else "FAILED"
    cert_log.last_error_code = res.error_class.value if res.error_class else "DISPATCH_FAILED"
    cert_log.error_message = str(res.error_message)[:250]
    db.commit()
    raise HTTPException(
        status_code=500,
        detail=f"Certificate generated, but email dispatch failed: {res.error_message}"
    )


@app.post("/api/jobs/bulk", dependencies=[Depends(require_admin)])
async def process_bulk(
    req: BulkProcessRequest,
    request: Request,
    db: Session = Depends(get_db)
):
    req_idem_key = (req.request_idempotency_key or request.headers.get("x-idempotency-key") or "").strip() or None
    if req_idem_key:
        existing_batch = db.query(BatchJob).filter(BatchJob.request_idempotency_key == req_idem_key).first()
        if existing_batch:
            return {
                "success": True,
                "batch_id": existing_batch.batch_id,
                "total": existing_batch.total_records,
                "skipped": existing_batch.skipped_records,
                "duplicate_prevented": True,
            }

    batch_id = str(uuid.uuid4())
    logs = []
    seen_idem_keys = set()
    skipped = 0

    for record in req.records:
        name = str(record.get("Name", ""))[:MAX_STR].strip().title()
        email = str(record.get("Email", ""))[:254].strip().lower()
        tier = str(record.get("Tier", ""))[:MAX_STR].strip()
        raw_type = str(record.get("Type", req.cert_type))[:MAX_STR].strip()
        rec_type = "Certificate of Participation" if raw_type in ["CERT_Template", ""] else raw_type

        if not name or not email or "@" not in email:
            skipped += 1
            continue

        item_idem = hashlib.sha256(f"{batch_id}:{email}:{rec_type}".encode("utf-8")).hexdigest()
        if item_idem in seen_idem_keys:
            skipped += 1
            continue
        seen_idem_keys.add(item_idem)

        cert_log = CertificateLog(
            batch_id=batch_id,
            name=name,
            email=email,
            event=req.event,
            tier=tier,
            date=req.date,
            cert_type=rec_type,
            status="QUEUED",
            idempotency_key=item_idem,
        )
        logs.append(cert_log)

    if not logs:
        raise HTTPException(status_code=400, detail="No valid records provided for processing.")

    batch_job = BatchJob(
        batch_id=batch_id,
        event=req.event,
        date=req.date,
        cert_type=req.cert_type,
        send_email=req.send_email,
        status="QUEUED",
        total_records=len(logs),
        skipped_records=skipped,
        request_idempotency_key=req_idem_key,
    )
    db.add(batch_job)
    db.add_all(logs)
    db.commit()

    return {"success": True, "batch_id": batch_id, "total": len(logs), "skipped": skipped, "duplicate_prevented": False}


@app.get("/api/jobs", dependencies=[Depends(require_admin)])
async def list_recent_jobs(db: Session = Depends(get_db)):
    """Lists recent batch jobs for dashboard persistence across page refreshes."""
    jobs = db.query(BatchJob).order_by(BatchJob.id.desc()).limit(15).all()
    return [
        {
            "batch_id": j.batch_id,
            "event": j.event,
            "cert_type": j.cert_type,
            "send_email": j.send_email,
            "status": j.status,
            "total_records": j.total_records,
            "created_at": j.created_at.isoformat() + "Z" if j.created_at else None,
        }
        for j in jobs
    ]


@app.get("/api/jobs/{batch_id}", dependencies=[Depends(require_admin)])
async def get_job_status(batch_id: str, db: Session = Depends(get_db)):
    try:
        uuid.UUID(batch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid batch ID format")

    from sqlalchemy import func
    counts_raw = db.query(CertificateLog.status, func.count(CertificateLog.id))\
        .filter(CertificateLog.batch_id == batch_id)\
        .group_by(CertificateLog.status).all()

    if not counts_raw:
        db.expire_all()
        counts_raw = db.query(CertificateLog.status, func.count(CertificateLog.id))\
            .filter(CertificateLog.batch_id == batch_id)\
            .group_by(CertificateLog.status).all()
        if not counts_raw:
            raise HTTPException(status_code=404, detail="Batch not found")

    status_map = {status: count for status, count in counts_raw}
    queued = status_map.get("QUEUED", 0)
    pending = status_map.get("PENDING", 0)
    processing = status_map.get("PROCESSING", 0)
    retrying = status_map.get("RETRYING", 0)
    sent = status_map.get("SENT", 0)
    delivered = status_map.get("DELIVERED", 0)
    generated = status_map.get("GENERATED", 0)
    failed = status_map.get("FAILED", 0)
    bounced = status_map.get("BOUNCED", 0)
    deferred = status_map.get("DEFERRED", 0)
    unknown = status_map.get("UNKNOWN", 0)
    cancelled = status_map.get("CANCELLED", 0)

    active_pending = queued + pending + processing + retrying
    total = sum(status_map.values())
    completed = (active_pending == 0) and (total > 0)

    bj = db.query(BatchJob).filter(BatchJob.batch_id == batch_id).first()
    speed_per_min = None
    est_seconds_remaining = None
    if bj and bj.started_at:
        elapsed = max(1.0, ((bj.completed_at or utcnow()) - bj.started_at).total_seconds())
        done_count = sent + delivered + generated + failed + bounced + deferred + unknown + cancelled
        if done_count > 0:
            rate_per_sec = done_count / elapsed
            speed_per_min = round(rate_per_sec * 60.0, 1)
            if active_pending > 0 and rate_per_sec > 0:
                est_seconds_remaining = int(round(active_pending / rate_per_sec))

    failed_students = []
    recent_errors = []
    problem_count = failed + bounced + deferred + unknown
    if problem_count > 0:
        failed_rows = db.query(
            CertificateLog.cert_id,
            CertificateLog.name,
            CertificateLog.email,
            CertificateLog.tier,
            CertificateLog.error_message,
            CertificateLog.status,
            CertificateLog.last_error_code,
        ).filter(
            CertificateLog.batch_id == batch_id,
            CertificateLog.status.in_(["FAILED", "BOUNCED", "DEFERRED", "UNKNOWN"]),
        ).limit(100).all()

        failed_students = [
            {
                "cert_id": r[0],
                "name": r[1],
                "email": r[2],
                "tier": r[3],
                "reason": r[4] or "Dispatch failed (unspecified error)",
                "status": r[5],
                "error_code": r[6],
                "download_url": f"/api/certificates/{r[0]}/download",
            }
            for r in failed_rows
        ]
        recent_errors = list({r[4] for r in failed_rows if r[4]})[:5]

    return {
        "batch_id": batch_id,
        "batch_status": bj.status if bj else ("COMPLETED" if completed else "PROCESSING"),
        "event": bj.event if bj else None,
        "total": total,
        "queued": queued,
        "pending": active_pending,
        "processing": processing,
        "retrying": retrying,
        "sent": sent,
        "delivered": delivered,
        "generated": generated,
        "failed": failed,
        "bounced": bounced,
        "deferred": deferred,
        "unknown": unknown,
        "cancelled": cancelled,
        "completed": completed,
        "processing_speed_per_min": speed_per_min,
        "estimated_seconds_remaining": est_seconds_remaining,
        "recent_errors": recent_errors,
        "failed_students": failed_students,
        "failed_students_truncated": problem_count > 100,
    }


@app.get("/api/jobs/{batch_id}/failed/csv", dependencies=[Depends(require_admin)])
async def export_failed_students_csv(batch_id: str, db: Session = Depends(get_db)):
    """Exports a CSV list of all students whose certificates failed to generate or deliver."""
    try:
        uuid.UUID(batch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid batch ID format")

    records = db.query(CertificateLog).filter(
        CertificateLog.batch_id == batch_id,
        CertificateLog.status.in_(["FAILED", "BOUNCED", "DEFERRED", "UNKNOWN"]),
    ).all()

    import io, csv
    from fastapi.responses import Response

    def _sanitize_csv_cell(val: any) -> str:
        s = str(val or "").strip()
        if s.startswith(('=', '+', '-', '@', '\t', '\r')):
            return f"'{s}"
        return s

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Name", "Email", "Tier", "Status", "Error Code", "Failure Reason"])
    for r in records:
        writer.writerow([
            _sanitize_csv_cell(r.name),
            _sanitize_csv_cell(r.email),
            _sanitize_csv_cell(r.tier),
            _sanitize_csv_cell(r.status),
            _sanitize_csv_cell(r.last_error_code or ""),
            _sanitize_csv_cell(r.error_message or "Dispatch failed")
        ])

    output.seek(0)
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=failed_students_{batch_id[:8]}.csv"}
    )

@app.post("/api/jobs/{batch_id}/cancel")
async def cancel_job(batch_id: str, req: PasswordRequest, request: Request, db: Session = Depends(get_db)):
    client_ip = get_client_ip(request)
    check_rate_limit(client_ip)
    if not config.GATEKEEPER_PASSWORD:
        raise HTTPException(status_code=503, detail="Admin password is not configured on server.")
    if not _verify_admin_password(req.password):
        raise HTTPException(status_code=401, detail="Invalid password")

    reset_rate_limit(client_ip)

    try:
        uuid.UUID(batch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid batch ID format")
        
    # Update all uncompleted queued/pending/retrying records to CANCELLED
    db.query(CertificateLog).filter(
        CertificateLog.batch_id == batch_id,
        CertificateLog.status.in_(["QUEUED", "PENDING", "RETRYING"]),
    ).update({"status": "CANCELLED"}, synchronize_session=False)

    bj = db.query(BatchJob).filter(BatchJob.batch_id == batch_id).first()
    if bj:
        bj.status = "CANCELLED"
        bj.completed_at = utcnow()

    db.commit()
    return {"success": True, "message": "Batch processing cancelled."}


@app.post("/api/jobs/{batch_id}/retry", dependencies=[Depends(require_admin)])
async def retry_failed_certificates(batch_id: str, db: Session = Depends(get_db)):
    """Retries only FAILED/DEFERRED certificates; never resends SENT, DELIVERED, or UNKNOWN."""
    try:
        uuid.UUID(batch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid batch ID format")

    failed_count = db.query(CertificateLog).filter(
        CertificateLog.batch_id == batch_id,
        CertificateLog.status.in_(["FAILED", "DEFERRED"]),
    ).update(
        {
            CertificateLog.status: "RETRYING",
            CertificateLog.next_retry_at: None,
            CertificateLog.error_message: None,
        },
        synchronize_session=False,
    )

    if failed_count == 0:
        db.commit()
        return {"success": False, "message": "No retryable failed/deferred certificates found."}

    bj = db.query(BatchJob).filter(BatchJob.batch_id == batch_id).first()
    if bj:
        bj.status = "QUEUED"
        bj.completed_at = None

    db.commit()
    return {"success": True, "message": f"Queued {failed_count} failed/deferred certificates for retry.", "retrying": failed_count}


# ---------------------------------------------------------------------------
# Provider Webhook Endpoints (Delivery, Bounce & Complaint Tracking)
# ---------------------------------------------------------------------------
def _apply_webhook_outcome(
    db: Session,
    provider_name: str,
    event_id: str | None,
    event_type: str,
    provider_message_id: str | None,
    recipient_email: str | None,
    raw_body: str,
    signature_valid: bool,
):
    if event_id and db.query(ProviderWebhookEvent).filter(ProviderWebhookEvent.event_id == event_id).first():
        return {"duplicate": True}

    evt = ProviderWebhookEvent(
        provider_name=provider_name,
        event_id=event_id,
        event_type=event_type,
        provider_message_id=provider_message_id,
        recipient_email=(recipient_email or "").strip().lower() or None,
        raw_payload=raw_body[:4000],
        signature_valid=signature_valid,
        processed=False,
    )
    db.add(evt)

    if not signature_valid:
        db.commit()
        return {"accepted": False, "reason": "invalid_signature"}

    cert = None
    if provider_message_id:
        cert = db.query(CertificateLog).filter(CertificateLog.provider_message_id == provider_message_id).first()

    lower_type = event_type.lower()
    wkey = get_window_key("utc_midnight")
    usage = db.query(EmailQuotaUsage).filter(
        EmailQuotaUsage.provider_name == provider_name,
        EmailQuotaUsage.window_key == wkey,
    ).first()

    if "delivered" in lower_type:
        if cert:
            cert.status = "DELIVERED"
        if usage:
            usage.delivered_count = (usage.delivered_count or 0) + 1
    elif "bounce" in lower_type or "complained" in lower_type or "spam" in lower_type:
        if cert:
            cert.status = "BOUNCED"
            cert.error_message = f"Provider webhook: {event_type}"
        if usage:
            usage.bounced_count = (usage.bounced_count or 0) + 1
        clean_email = (recipient_email or (cert.email if cert else "") or "").strip().lower()
        if clean_email and not db.query(RecipientSuppression).filter(RecipientSuppression.email == clean_email).first():
            reason = "complaint" if ("complained" in lower_type or "spam" in lower_type) else "hard_bounce"
            db.add(RecipientSuppression(email=clean_email, reason=reason, source_provider=provider_name))
    elif "delayed" in lower_type or "deferred" in lower_type:
        if cert and cert.status not in ("DELIVERED", "BOUNCED"):
            cert.status = "DEFERRED"
        if usage:
            usage.deferred_count = (usage.deferred_count or 0) + 1

    evt.processed = True
    db.commit()
    return {"accepted": True}


@app.post("/api/webhooks/resend")
async def resend_webhook(request: Request, db: Session = Depends(get_db)):
    raw_body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    sig_valid = verify_resend_webhook(raw_body, headers, config.RESEND_WEBHOOK_SECRET)
    if config.RESEND_WEBHOOK_SECRET and not sig_valid:
        raise HTTPException(status_code=401, detail="Invalid Resend webhook signature")
    import json
    payload = json.loads(raw_body.decode("utf-8") or "{}")
    data = payload.get("data", {})
    to_list = data.get("to") or []
    rec_email = to_list[0] if isinstance(to_list, list) and to_list else None
    result = _apply_webhook_outcome(
        db=db,
        provider_name="resend",
        event_id=headers.get("svix-id"),
        event_type=payload.get("type", "unknown"),
        provider_message_id=data.get("email_id"),
        recipient_email=rec_email,
        raw_body=raw_body.decode("utf-8", errors="ignore"),
        signature_valid=sig_valid or not config.RESEND_WEBHOOK_SECRET,
    )
    return {"status": "ok", **result}


@app.post("/api/webhooks/brevo")
async def brevo_webhook(request: Request, db: Session = Depends(get_db)):
    raw_body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    sig_valid = verify_brevo_webhook(headers, config.BREVO_WEBHOOK_SECRET)
    if config.BREVO_WEBHOOK_SECRET and not sig_valid:
        raise HTTPException(status_code=401, detail="Invalid Brevo webhook signature")
    import json
    payload = json.loads(raw_body.decode("utf-8") or "{}")
    result = _apply_webhook_outcome(
        db=db,
        provider_name="brevo",
        event_id=str(payload.get("id") or payload.get("ts_event") or "") or None,
        event_type=payload.get("event", "unknown"),
        provider_message_id=payload.get("message-id"),
        recipient_email=payload.get("email"),
        raw_body=raw_body.decode("utf-8", errors="ignore"),
        signature_valid=sig_valid or not config.BREVO_WEBHOOK_SECRET,
    )
    return {"status": "ok", **result}


@app.post("/api/webhooks/mailgun")
async def mailgun_webhook(request: Request, db: Session = Depends(get_db)):
    raw_body = await request.body()
    import json
    payload = json.loads(raw_body.decode("utf-8") or "{}")
    sig_obj = payload.get("signature", {})
    sig_valid = verify_mailgun_webhook(
        str(sig_obj.get("timestamp", "")),
        str(sig_obj.get("token", "")),
        str(sig_obj.get("signature", "")),
        config.MAILGUN_WEBHOOK_SIGNING_KEY,
    )
    if config.MAILGUN_WEBHOOK_SIGNING_KEY and not sig_valid:
        raise HTTPException(status_code=401, detail="Invalid Mailgun webhook signature")
    evt_data = payload.get("event-data", {})
    msg_headers = (evt_data.get("message") or {}).get("headers") or {}
    result = _apply_webhook_outcome(
        db=db,
        provider_name="mailgun",
        event_id=evt_data.get("id"),
        event_type=evt_data.get("event", "unknown"),
        provider_message_id=msg_headers.get("message-id"),
        recipient_email=evt_data.get("recipient"),
        raw_body=raw_body.decode("utf-8", errors="ignore"),
        signature_valid=sig_valid or not config.MAILGUN_WEBHOOK_SIGNING_KEY,
    )
    return {"status": "ok", **result}


def get_cert_pdf_filename(name: str, cert_id: str) -> str:
    clean_prefix = re.sub(r'[^a-zA-Z0-9_\-]', '_', (name or '').strip().title())[:35].strip('_')
    if not clean_prefix:
        clean_prefix = "cert"
    short_id = (cert_id or "")[:8]
    return f"{clean_prefix}_{short_id}.pdf"


@app.get("/api/certificates/search")
async def search_certificates(query: str, db: Session = Depends(get_db)):
    """Public search endpoint allowing students to find and download their certificates by email, name, or Certificate ID."""
    clean_q = query.strip()
    if not clean_q or len(clean_q) < 3:
        raise HTTPException(status_code=400, detail="Search query must be at least 3 characters")
    
    from sqlalchemy import or_, func
    # Match exact email, exact cert_id, or fuzzy student name
    records = db.query(CertificateLog).filter(
        or_(
            func.lower(CertificateLog.email) == clean_q.lower(),
            CertificateLog.cert_id == clean_q,
            func.lower(CertificateLog.name).like(f"%{clean_q.lower()}%")
        )
    ).order_by(CertificateLog.id.desc()).limit(30).all()

    return [
        {
            "cert_id": r.cert_id,
            "name": r.name,
            "email": _mask_email(r.email),
            "event": r.event,
            "tier": r.tier,
            "date": r.date,
            "cert_type": r.cert_type or "Certificate of Participation",
            "download_url": f"/api/certificates/{r.cert_id}/download"
        }
        for r in records
    ]


@app.get("/api/certificates/{cert_id}/download")
async def download_single_certificate(cert_id: str, db: Session = Depends(get_db)):
    """Direct download for an individual certificate by ID."""
    record = db.query(CertificateLog).filter(CertificateLog.cert_id == cert_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Certificate not found")

    filename = get_cert_pdf_filename(record.name, record.cert_id)
    pdf_path = os.path.join(config.OUTPUT_DIR, filename)

    if not os.path.exists(pdf_path):
        try:
            pdf_path = generate_pdf_from_svg(
                name=record.name,
                event_name=record.event,
                role=record.tier,
                cert_date=record.date,
                cert_id=record.cert_id,
                cert_type=record.cert_type
            )
        except Exception as e:
            logger.error(f"Failed to generate certificate {record.cert_id}: {e}")

    if not pdf_path or not os.path.exists(pdf_path):
        raise HTTPException(status_code=500, detail="Unable to retrieve or regenerate PDF.")

    display_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', (record.name or '').strip().title())[:35].strip('_') or "Certificate"
    return FileResponse(
        pdf_path,
        media_type="application/pdf",
        filename=f"{display_name}_Certificate.pdf"
    )


@app.get("/api/jobs/{batch_id}/download", dependencies=[Depends(require_admin)])
async def download_batch_zip(batch_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        uuid.UUID(batch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid batch ID format")

    records = db.query(CertificateLog).filter(CertificateLog.batch_id == batch_id).all()
    if not records:
        raise HTTPException(status_code=404, detail="No certificates found for this batch.")

    temp_zip = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    temp_zip_path = temp_zip.name
    temp_zip.close()

    # Use ZIP_STORED because PDFs are already internally compressed.
    # This prevents CPU spikes and creates the ZIP in seconds even for 1000+ files!
    with zipfile.ZipFile(temp_zip_path, "w", zipfile.ZIP_STORED) as zip_file:
        for record in records:
            filename = get_cert_pdf_filename(record.name, record.cert_id)
            pdf_path = os.path.join(config.OUTPUT_DIR, filename)

            # Regenerate on-the-fly if missing/purged
            if not os.path.exists(pdf_path):
                try:
                    pdf_path = generate_pdf_from_svg(
                        name=record.name,
                        event_name=record.event,
                        role=record.tier,
                        cert_date=record.date,
                        cert_id=record.cert_id,
                        cert_type=record.cert_type
                    )
                except Exception as e:
                    logger.warning(f"Could not generate certificate for {record.name}: {e}")

            if pdf_path and os.path.exists(pdf_path):
                zip_file.write(pdf_path, arcname=filename)

    background_tasks.add_task(os.remove, temp_zip_path)

    return FileResponse(
        path=temp_zip_path,
        media_type="application/zip",
        filename=f"certificates_batch_{batch_id}.zip"
    )
