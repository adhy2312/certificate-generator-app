import os
import sys
import uuid
import pytest
from unittest.mock import patch, MagicMock

# Ensure backend directory is on sys.path and use an isolated test DB
BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

os.environ["DATABASE_URL"] = "sqlite:///./test_suite.db"
os.environ["GATEKEEPER_PASSWORD"] = "test-secret-pw-123"

from fastapi.testclient import TestClient
import config
import main
from database import SessionLocal, Base, engine
from models import CertificateLog
Base.metadata.create_all(bind=engine)
from engines.certificate import generate_pdf_bytes
from engines.mailer import (
    SMTPPoolManager,
    send_certificate_email,
    reset_exhausted_gas_urls,
    get_mail_capacity_status,
)
from engines.worker import process_batch

client = TestClient(main.app)


@pytest.fixture(autouse=True)
def clean_state():
    reset_exhausted_gas_urls()
    config.GATEKEEPER_PASSWORD = "test-secret-pw-123"
    yield
    reset_exhausted_gas_urls()


def _get_admin_headers():
    resp = client.post("/api/verify-password", json={"password": "test-secret-pw-123"})
    assert resp.status_code == 200
    token = resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_empty_gatekeeper_password_fails_closed():
    config.GATEKEEPER_PASSWORD = ""
    resp = client.post("/api/verify-password", json={"password": ""})
    assert resp.status_code == 503

    resp2 = client.post("/api/admin/cleanup", json={"password": ""})
    assert resp2.status_code == 503


def test_admin_endpoints_require_auth():
    assert client.get("/api/admin/mail-status").status_code == 401
    assert client.post("/api/jobs/bulk", json={"records": [], "event": "Test"}).status_code == 401
    assert client.post("/api/jobs/single", json={
        "name": "Alice", "email": "alice@example.com", "event": "Test", "tier": "Participant"
    }).status_code == 401
    assert client.get(f"/api/jobs/{uuid.uuid4()}").status_code == 401


def test_bulk_accepts_10k_records_and_rejects_over_limit():
    headers = _get_admin_headers()
    # 10,001 records should fail validation (422)
    too_many = [{"Name": f"User {i}", "Email": f"u{i}@example.com", "Tier": "Participant"} for i in range(10001)]
    resp = client.post("/api/jobs/bulk", json={"records": too_many, "event": "MegaEvent"}, headers=headers)
    assert resp.status_code == 422

    # 10,000 records should pass validation (mock process_batch so it doesn't actually run 10k)
    ten_k = [{"Name": f"User {i}", "Email": f"u{i}@example.com", "Tier": "Participant"} for i in range(10000)]
    with patch("main.process_batch"):
        resp_ok = client.post("/api/jobs/bulk", json={"records": ten_k, "event": "MegaEvent", "send_email": False}, headers=headers)
    assert resp_ok.status_code == 200
    data = resp_ok.json()
    assert data["total"] == 10000
    assert data["skipped"] == 0


def test_job_status_recent_errors_and_truncation():
    headers = _get_admin_headers()
    batch_id = str(uuid.uuid4())
    with SessionLocal() as db:
        rows = [
            CertificateLog(
                batch_id=batch_id,
                name=f"Student {i}",
                email=f"s{i}@example.com",
                event="TechFest",
                tier="Participant",
                status="FAILED",
                error_message=f"SMTP Error {i % 3}",
            )
            for i in range(120)
        ]
        db.add_all(rows)
        db.commit()

    resp = client.get(f"/api/jobs/{batch_id}", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["failed"] == 120
    assert len(data["failed_students"]) == 100
    assert data["failed_students_truncated"] is True
    # Verify recent_errors contains error_message, NOT tier ("Participant")
    assert all("SMTP Error" in e for e in data["recent_errors"])
    assert "Participant" not in data["recent_errors"]


def test_public_search_masks_email():
    with SessionLocal() as db:
        db.add(CertificateLog(
            name="Adhithya Tester",
            email="adhithya.secret@mbcet.ac.in",
            event="Hackathon",
            tier="Winner",
            status="SENT",
        ))
        db.commit()

    resp = client.get("/api/certificates/search?query=Adhithya")
    assert resp.status_code == 200
    results = resp.json()
    assert len(results) >= 1
    assert results[0]["email"] != "adhithya.secret@mbcet.ac.in"
    assert results[0]["email"].endswith("@mbcet.ac.in")
    assert "*" in results[0]["email"]


def test_generate_pdf_bytes_in_memory():
    pdf_bytes, filename = generate_pdf_bytes(
        name="Test Student",
        event_name="ISTE Summit 2026",
        role="Participant",
        cert_date="December 4, 2026",
        cert_id="abcd1234-5678",
        cert_type="Certificate of Participation",
    )
    assert pdf_bytes.startswith(b"%PDF")
    assert len(pdf_bytes) > 1000
    assert filename == "Test_Student_abcd1234.pdf"


def test_smtp_pool_rotation_and_failover():
    config.SENDER_EMAIL = "acc1@example.com"
    config.SENDER_PASS = "pass1"
    config.SMTP_ACCOUNTS = "acc2@example.com:pass2"

    pool = SMTPPoolManager(delay_between_sends=0.0)
    assert len(pool.managers) == 2

    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"] = "Test"
    msg["From"] = "ISTE <acc1@example.com>"
    msg["To"] = "student@example.com"
    msg.set_content("Hello")

    # Simulate acc1 hitting daily limit and acc2 succeeding
    with patch.object(pool.managers[0], "send_message", return_value=(False, "Daily Sending Limit / Quota Exceeded (550): limit")) as m0, \
         patch.object(pool.managers[1], "send_message", return_value=(True, "Success")) as m1:
        ok, err = pool.send_message(msg)
        assert ok is True
        assert err == "Success"
        assert m0.called or m1.called


def test_gas_pool_continues_on_non_quota_error():
    config.RESEND_API_KEY = ""
    config.BREVO_API_KEY = ""
    config.MAILGUN_API_KEY = ""
    config.SENDER_EMAIL = ""
    config.SENDER_PASS = ""
    config.SMTP_ACCOUNTS = ""
    config.GAS_MAILER_URL = "https://script.google.com/macros/s/first/exec,https://script.google.com/macros/s/second/exec"

    r1 = MagicMock()
    r1.status_code = 200
    r1.json.return_value = {"success": False, "error": "Transient script error"}

    r2 = MagicMock()
    r2.status_code = 200
    r2.json.return_value = {"success": True}

    with patch("engines.mailer._http_session.post", side_effect=[r1, r2]) as mock_post:
        ok, err = send_certificate_email(
            to_email="student@example.com",
            name="Test Student",
            pdf_bytes=b"%PDF-1.4 fake",
            event="TechX",
        )
        assert ok is True
        assert mock_post.call_count == 2


def test_mail_capacity_status_reports_10k_ready():
    config.RESEND_API_KEY = "re_test_key"
    status = get_mail_capacity_status()
    assert status["supports_10k_daily"] is True
    assert status["estimated_daily_capacity"] >= 10000


def test_process_batch_concurrent_worker():
    batch_id = str(uuid.uuid4())
    with SessionLocal() as db:
        for i in range(5):
            db.add(CertificateLog(
                batch_id=batch_id,
                name=f"Batch Student {i}",
                email=f"b{i}@example.com",
                event="Workshop",
                tier="Participant",
                status="PENDING",
            ))
        db.commit()

    with patch("engines.worker.send_certificate_email", return_value=(True, "Success")):
        process_batch(batch_id, send_email=True)

    with SessionLocal() as db:
        sent_count = db.query(CertificateLog).filter(
            CertificateLog.batch_id == batch_id,
            CertificateLog.status == "SENT",
        ).count()
        assert sent_count == 5
