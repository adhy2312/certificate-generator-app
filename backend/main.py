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
from engines.mailer import send_certificate_email, get_mail_capacity_status
from engines.worker import process_batch
from engines.cleanup import run_cleanup
from database import engine, Base, get_db
from models import CertificateLog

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize Database tables
    Base.metadata.create_all(bind=engine)

    # Safely migrate existing databases to include cert_type, error_message, updated_at
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            try:
                conn.execute(text("ALTER TABLE certificate_logs ADD COLUMN cert_type VARCHAR DEFAULT 'Certificate of Participation'"))
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE certificate_logs ADD COLUMN error_message VARCHAR"))
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE certificate_logs ADD COLUMN updated_at TIMESTAMP"))
            except Exception:
                pass
    except Exception:
        pass

    # Recover orphaned PENDING records from abrupt server restarts or redeployments
    try:
        from database import SessionLocal
        with SessionLocal() as db_session:
            orphaned_count = db_session.query(CertificateLog).filter(
                CertificateLog.status == "PENDING"
            ).update({
                CertificateLog.status: "FAILED",
                CertificateLog.error_message: "Server restarted while batch was processing. Click 'Retry Failed' to resume.",
            }, synchronize_session=False)
            if orphaned_count:
                logger.warning(f"Found {orphaned_count} orphaned PENDING certificates from server restart. Marked as FAILED.")
                db_session.commit()
    except Exception as recovery_err:
        logger.error(f"Error recovering orphaned records on startup: {recovery_err}")

    # Start auto-cleanup background tasks
    pdf_task = asyncio.create_task(cleanup_pdfs_loop())
    db_cleanup_task = asyncio.create_task(scheduled_db_cleanup_loop())
    yield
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
async def health_check():
    """Keep-alive ping endpoint. Called by Render cron job every 14 minutes
    to prevent the free-tier web service from spinning down."""
    return {"status": "ok", "service": "ISTE CertHub API"}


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
async def mail_status():
    """Returns configured mail providers, today's sent counts, and 10k/day capacity status."""
    return get_mail_capacity_status()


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

    success, error_msg = send_certificate_email(
        to_email=clean_email,
        name=clean_name,
        event=req.event,
        tier=req.tier,
        cert_id=cert_log.cert_id,
        cert_type=clean_cert_type,
        pdf_bytes=pdf_bytes
    )
    if not success:
        cert_log.status = "FAILED"
        cert_log.error_message = str(error_msg)[:250]
        db.commit()
        raise HTTPException(
            status_code=500,
            detail=f"Certificate generated, but email dispatch failed: {error_msg}"
        )

    cert_log.status = "SENT"
    cert_log.error_message = None
    db.commit()
    return {"success": True, "message": "Certificate generated and sent", "cert_id": cert_log.cert_id}


@app.post("/api/jobs/bulk", dependencies=[Depends(require_admin)])
async def process_bulk(
    req: BulkProcessRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    batch_id = str(uuid.uuid4())

    logs = []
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

        cert_log = CertificateLog(
            batch_id=batch_id,
            name=name,
            email=email,
            event=req.event,
            tier=tier,
            date=req.date,
            cert_type=rec_type,
            status="PENDING"
        )
        logs.append(cert_log)

    if not logs:
        raise HTTPException(status_code=400, detail="No valid records provided for processing.")

    db.add_all(logs)
    db.commit()
    background_tasks.add_task(process_batch, batch_id, req.send_email)

    return {"success": True, "batch_id": batch_id, "total": len(logs), "skipped": skipped}


@app.get("/api/jobs/{batch_id}", dependencies=[Depends(require_admin)])
async def get_job_status(batch_id: str, db: Session = Depends(get_db)):
    # Validate batch_id is a valid UUID format to prevent arbitrary DB probing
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
    sent = status_map.get("SENT", 0)
    generated = status_map.get("GENERATED", 0)
    failed = status_map.get("FAILED", 0)
    cancelled = status_map.get("CANCELLED", 0)
    pending = status_map.get("PENDING", 0)
    total = sum(status_map.values())
    completed = (pending == 0) and (total > 0)

    # Fetch failed student details (capped at 100 for responsive polling; full list via /failed/csv)
    failed_students = []
    recent_errors = []
    if failed > 0:
        failed_rows = db.query(
            CertificateLog.cert_id,
            CertificateLog.name,
            CertificateLog.email,
            CertificateLog.tier,
            CertificateLog.error_message
        ).filter(
            CertificateLog.batch_id == batch_id,
            CertificateLog.status == "FAILED"
        ).limit(100).all()

        failed_students = [
            {
                "cert_id": r[0],
                "name": r[1],
                "email": r[2],
                "tier": r[3],
                "reason": r[4] or "Dispatch failed (unspecified error)",
                "download_url": f"/api/certificates/{r[0]}/download"
            }
            for r in failed_rows
        ]

        # Unique list of error messages for quick summary (r[4] is error_message)
        recent_errors = list({r[4] for r in failed_rows if r[4]})[:5]

    return {
        "batch_id": batch_id,
        "total": total,
        "sent": sent,
        "generated": generated,
        "failed": failed,
        "cancelled": cancelled,
        "pending": pending,
        "completed": completed,
        "recent_errors": recent_errors,
        "failed_students": failed_students,
        "failed_students_truncated": failed > 100,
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
        CertificateLog.status == "FAILED"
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
    writer.writerow(["Name", "Email", "Tier", "Failure Reason"])
    for r in records:
        writer.writerow([
            _sanitize_csv_cell(r.name),
            _sanitize_csv_cell(r.email),
            _sanitize_csv_cell(r.tier),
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
        
    # Update all PENDING records to CANCELLED
    db.query(CertificateLog).filter(
        CertificateLog.batch_id == batch_id, 
        CertificateLog.status == "PENDING"
    ).update({"status": "CANCELLED"}, synchronize_session=False)
    
    db.commit()
    return {"success": True, "message": "Batch processing cancelled."}


@app.post("/api/jobs/{batch_id}/retry", dependencies=[Depends(require_admin)])
async def retry_failed_certificates(batch_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Retries all FAILED certificates in a batch without re-emailing successful ones."""
    try:
        uuid.UUID(batch_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid batch ID format")

    failed_count = db.query(CertificateLog).filter(
        CertificateLog.batch_id == batch_id,
        CertificateLog.status == "FAILED"
    ).update({"status": "PENDING", "error_message": None}, synchronize_session=False)

    db.commit()

    if failed_count == 0:
        return {"success": False, "message": "No failed certificates to retry."}

    background_tasks.add_task(process_batch, batch_id, True)
    return {"success": True, "message": f"Retrying {failed_count} failed certificates.", "retrying": failed_count}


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
