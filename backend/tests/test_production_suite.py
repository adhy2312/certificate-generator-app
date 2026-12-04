import os
import sys
import uuid
import time
import hmac
import json
import hashlib
import base64
import tracemalloc
import datetime
import threading
from unittest.mock import patch, MagicMock
import requests
import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

os.environ["DATABASE_URL"] = "sqlite:///./test_prod_suite.db"
os.environ["GATEKEEPER_PASSWORD"] = "prod-audit-secret-pw"
os.environ["ENABLE_EMBEDDED_WORKER"] = "false"

from fastapi.testclient import TestClient
import config
import main
from database import SessionLocal, Base, engine
from models import (
    CertificateLog,
    BatchJob,
    EmailProviderConfig,
    EmailQuotaUsage,
    DeliveryAttempt,
    RecipientSuppression,
    ProviderWebhookEvent,
)
from engines.certificate import generate_pdf_bytes, validate_pdf_bytes
from engines.mailer import (
    sync_provider_configs,
    reserve_quota_slot,
    dispatch_certificate_delivery,
    get_mail_capacity_status,
    utcnow,
)
from engines.worker import (
    process_batch,
    recover_stale_jobs,
    claim_next_chunk,
)

Base.metadata.create_all(bind=engine)
client = TestClient(main.app)


@pytest.fixture(autouse=True)
def reset_env_and_db():
    config.GATEKEEPER_PASSWORD = "prod-audit-secret-pw"
    config.RESEND_API_KEY = "re_mock_key"
    config.RESEND_FROM_EMAIL = "certs@iste-test.org"
    config.RESEND_DAILY_LIMIT = 20000
    config.RESEND_APPROVED_DAILY_LIMIT = 20000
    config.RESEND_RATE_LIMIT_PER_SEC = 1000.0
    config.BREVO_API_KEY = ""
    config.MAILGUN_API_KEY = ""
    config.SENDER_EMAIL = ""
    config.SENDER_PASS = ""
    config.ALLOW_LEGACY_GAS = False
    config.PRIMARY_MAIL_PROVIDER = "resend"
    config.SECONDARY_MAIL_PROVIDER = ""
    config.MAX_CONCURRENT_MAILERS = 4
    config.MAIL_DELAY_SECONDS = 0.0
    config.MAX_RETRY_ATTEMPTS = 3
    config.RESEND_WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"supersecretkey123").decode("ascii")
    config.MAILGUN_WEBHOOK_SIGNING_KEY = "mg-secret-key"
    config.BREVO_WEBHOOK_SECRET = "brevo-secret"

    with SessionLocal() as db:
        for model in [
            DeliveryAttempt,
            ProviderWebhookEvent,
            RecipientSuppression,
            EmailQuotaUsage,
            EmailProviderConfig,
            CertificateLog,
            BatchJob,
        ]:
            db.query(model).delete()
        db.commit()
    yield


def _admin_headers():
    r = client.post("/api/verify-password", json={"password": "prod-audit-secret-pw"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


# 1. Generate one certificate
def test_01_generate_one_certificate():
    pdf_bytes, fname = generate_pdf_bytes(
        name="Adhithya Mohan",
        event_name="TechXplore 2026",
        role="Participant",
        cert_date="December 4, 2026",
        cert_id="cert-0001",
        cert_type="Certificate of Participation",
    )
    ok, msg = validate_pdf_bytes(pdf_bytes)
    assert ok is True, msg
    assert fname == "Adhithya_Mohan_cert-000.pdf"


# 2. Generate 100 certificates across all templates
def test_02_generate_100_certificates_all_types():
    types = [
        "Certificate of Participation",
        "Certificate of Merit - 1st Prize",
        "Certificate of Appreciation",
        "Certificate of Recognition",
        "Certificate of Volunteering",
    ]
    for i in range(100):
        pdf_bytes, _ = generate_pdf_bytes(
            name=f"Student {i}",
            event_name="ISTE Annual Summit",
            role="Participant",
            cert_date="Dec 2026",
            cert_id=f"id-{i:04d}",
            cert_type=types[i % len(types)],
        )
        ok, _ = validate_pdf_bytes(pdf_bytes)
        assert ok is True


# 3. Process a simulated 1,000-record batch (and measure throughput, memory, CPU, latency)
def test_03_process_1000_record_batch_load():
    headers = _admin_headers()
    records = [{"Name": f"User {i}", "Email": f"user{i}@mbcet.ac.in", "Tier": "Participant"} for i in range(1000)]

    t_queue_start = time.perf_counter()
    resp = client.post(
        "/api/jobs/bulk",
        json={"records": records, "event": "LoadTest1K", "send_email": True},
        headers=headers,
    )
    queue_latency = time.perf_counter() - t_queue_start
    assert resp.status_code == 200
    batch_id = resp.json()["batch_id"]

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"id": "re_msg_1k"}

    tracemalloc.start()
    cpu_start = time.process_time()
    wall_start = time.perf_counter()

    with patch("engines.mailer._http_session.post", return_value=mock_resp), \
         patch("engines.worker.generate_pdf_bytes", return_value=(b"%PDF-1.4\n" + b"0" * 200, "cert.pdf")):
        process_batch(batch_id, send_email=True)

    wall_elapsed = time.perf_counter() - wall_start
    cpu_elapsed = time.process_time() - cpu_start
    _, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    status_resp = client.get(f"/api/jobs/{batch_id}", headers=headers).json()
    assert status_resp["sent"] == 1000
    assert status_resp["failed"] == 0
    assert status_resp["completed"] is True

    throughput = 1000 / wall_elapsed
    print(
        f"\n[LOAD 1K] queue_latency={queue_latency:.3f}s wall={wall_elapsed:.2f}s "
        f"cpu={cpu_elapsed:.2f}s throughput={throughput:.1f} rec/s peak_mem={peak_mem / 1024 / 1024:.2f} MB"
    )


# 4. Simulate a 10,000-record batch ingestion & queuing
def test_04_simulate_10000_record_batch_ingest_and_claim():
    headers = _admin_headers()
    records = [{"Name": f"Student {i}", "Email": f"s{i}@mbcet.ac.in", "Tier": "Participant"} for i in range(10000)]

    t0 = time.perf_counter()
    resp = client.post(
        "/api/jobs/bulk",
        json={"records": records, "event": "MegaEvent10K", "send_email": True},
        headers=headers,
    )
    ingest_sec = time.perf_counter() - t0
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 10000
    batch_id = data["batch_id"]

    # Verify atomic chunk claiming on 10k rows
    with SessionLocal() as db:
        claimed = claim_next_chunk(db, "worker-10k", batch_id=batch_id, chunk_size=100)
        assert len(claimed) == 100
    print(f"\n[LOAD 10K] ingest_10k_records={ingest_sec:.2f}s")


# 5. Provider quota exhaustion
def test_05_provider_quota_exhaustion():
    config.RESEND_DAILY_LIMIT = 2
    config.RESEND_APPROVED_DAILY_LIMIT = 2
    with SessionLocal() as db:
        sync_provider_configs(db)
        for i in range(2):
            ok, reason, _ = reserve_quota_slot(db, "resend")
            assert ok is True, reason
        ok3, reason3, _ = reserve_quota_slot(db, "resend")
        assert ok3 is False
        assert "limit" in reason3.lower()


# 6. Provider 429 response
def test_06_provider_429_rate_limit():
    batch_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(BatchJob(batch_id=batch_id, event="E", status="QUEUED", total_records=1))
        db.add(CertificateLog(batch_id=batch_id, name="A", email="a@test.com", event="E", tier="P", status="QUEUED"))
        db.commit()

    r429 = MagicMock()
    r429.status_code = 429
    r429.headers = {"Retry-After": "1"}
    r429.text = "Too many requests"

    with patch("engines.mailer._http_session.post", return_value=r429), \
         patch("engines.worker.generate_pdf_bytes", return_value=(b"%PDF-1.4\n" + b"0" * 200, "c.pdf")):
        with SessionLocal() as db:
            rec = db.query(CertificateLog).filter(CertificateLog.batch_id == batch_id).first()
            res = dispatch_certificate_delivery(db, rec, b"%PDF-1.4\n" + b"0" * 200)
            assert res.outcome == "DEFERRED"
            assert res.error_class.value == "RATE_LIMITED"


# 7. Provider 500 response
def test_07_provider_500_outage():
    r500 = MagicMock()
    r500.status_code = 500
    r500.headers = {}
    r500.text = "Internal server error"

    with patch("engines.mailer._http_session.post", return_value=r500):
        with SessionLocal() as db:
            rec = CertificateLog(name="A", email="a@test.com", event="E", tier="P")
            res = dispatch_certificate_delivery(db, rec, b"%PDF-1.4\n" + b"0" * 200)
            assert res.outcome == "FAILED"
            assert res.error_class.value == "PROVIDER_OUTAGE"


# 8. Network connect timeout
def test_08_network_connect_timeout():
    with patch("engines.mailer._http_session.post", side_effect=requests.ConnectTimeout("connect timed out")):
        with SessionLocal() as db:
            rec = CertificateLog(name="A", email="a@test.com", event="E", tier="P")
            res = dispatch_certificate_delivery(db, rec, b"%PDF-1.4\n" + b"0" * 200)
            assert res.outcome == "FAILED"
            assert res.error_class.value == "NETWORK_TIMEOUT"


# 9. Ambiguous provider acceptance (ReadTimeout -> UNKNOWN, NEVER fails over!)
def test_09_ambiguous_acceptance_no_failover():
    config.BREVO_API_KEY = "xkeysib-secondary"
    config.SECONDARY_MAIL_PROVIDER = "brevo"
    config.SENDER_EMAIL = "certs@iste-test.org"

    with patch("engines.mailer._http_session.post", side_effect=requests.ReadTimeout("read timed out")) as mock_post:
        with SessionLocal() as db:
            rec = CertificateLog(name="A", email="a@test.com", event="E", tier="P")
            res = dispatch_certificate_delivery(db, rec, b"%PDF-1.4\n" + b"0" * 200)
            assert res.outcome == "UNKNOWN"
            assert res.error_class.value == "AMBIGUOUS_OUTCOME"
            # Must NOT call secondary provider (Brevo) after ambiguous outcome!
            assert mock_post.call_count == 1


# 10. Worker crash and recovery
def test_10_worker_crash_and_recovery():
    stale_time = utcnow() - datetime.timedelta(seconds=300)
    with SessionLocal() as db:
        c1 = CertificateLog(cert_id="c-pending", name="P", email="p@t.com", event="E", tier="T", status="PROCESSING", locked_by="dead-w", locked_at=stale_time)
        c2 = CertificateLog(cert_id="c-sent", name="S", email="s@t.com", event="E", tier="T", status="PROCESSING", locked_by="dead-w", locked_at=stale_time)
        c3 = CertificateLog(cert_id="c-unk", name="U", email="u@t.com", event="E", tier="T", status="PROCESSING", locked_by="dead-w", locked_at=stale_time)
        db.add_all([c1, c2, c3])
        db.add(DeliveryAttempt(cert_id="c-sent", provider_name="resend", status="ACCEPTED", provider_message_id="msg-1"))
        db.add(DeliveryAttempt(cert_id="c-unk", provider_name="resend", status="UNKNOWN"))
        db.commit()

        summary = recover_stale_jobs(db, lease_seconds=60)
        assert summary["recovered_pending"] == 1
        assert summary["recovered_sent"] == 1
        assert summary["recovered_unknown"] == 1
        assert db.query(CertificateLog).filter(CertificateLog.cert_id == "c-pending").first().status == "PENDING"
        assert db.query(CertificateLog).filter(CertificateLog.cert_id == "c-sent").first().status == "SENT"
        assert db.query(CertificateLog).filter(CertificateLog.cert_id == "c-unk").first().status == "UNKNOWN"


# 11. Duplicate batch submission
def test_11_duplicate_batch_submission_prevented():
    headers = _admin_headers()
    payload = {
        "records": [{"Name": "Alice", "Email": "alice@test.com", "Tier": "Winner"}],
        "event": "DupTest",
        "request_idempotency_key": "unique-batch-key-001",
    }
    r1 = client.post("/api/jobs/bulk", json=payload, headers=headers)
    r2 = client.post("/api/jobs/bulk", json=payload, headers=headers)
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json()["batch_id"] == r2.json()["batch_id"]
    assert r2.json()["duplicate_prevented"] is True


# 12. Concurrent worker execution (no duplicate claiming)
def test_12_concurrent_workers_no_duplicate_claims():
    batch_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(BatchJob(batch_id=batch_id, event="Conc", status="QUEUED", total_records=40))
        for i in range(40):
            db.add(CertificateLog(batch_id=batch_id, name=f"U{i}", email=f"u{i}@t.com", event="Conc", tier="P", status="QUEUED"))
        db.commit()

    claimed_a, claimed_b = [], []

    def worker_claim(target_list, wid):
        with SessionLocal() as db:
            while True:
                ids = claim_next_chunk(db, wid, batch_id=batch_id, chunk_size=5)
                if not ids:
                    break
                target_list.extend(ids)

    t1 = threading.Thread(target=worker_claim, args=(claimed_a, "w-a"))
    t2 = threading.Thread(target=worker_claim, args=(claimed_b, "w-b"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(claimed_a) + len(claimed_b) == 40
    assert set(claimed_a).isdisjoint(set(claimed_b))


# 13. Duplicate retry prevention (never resends SENT/DELIVERED/UNKNOWN)
def test_13_duplicate_retry_prevention():
    headers = _admin_headers()
    batch_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(BatchJob(batch_id=batch_id, event="RetryTest", status="PARTIAL", total_records=4))
        db.add_all([
            CertificateLog(batch_id=batch_id, cert_id="r-sent", name="A", email="a@t.com", event="R", tier="P", status="SENT"),
            CertificateLog(batch_id=batch_id, cert_id="r-deliv", name="B", email="b@t.com", event="R", tier="P", status="DELIVERED"),
            CertificateLog(batch_id=batch_id, cert_id="r-unk", name="C", email="c@t.com", event="R", tier="P", status="UNKNOWN"),
            CertificateLog(batch_id=batch_id, cert_id="r-fail", name="D", email="d@t.com", event="R", tier="P", status="FAILED"),
        ])
        db.commit()

    resp = client.post(f"/api/jobs/{batch_id}/retry", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["retrying"] == 1

    with SessionLocal() as db:
        assert db.query(CertificateLog).filter(CertificateLog.cert_id == "r-sent").first().status == "SENT"
        assert db.query(CertificateLog).filter(CertificateLog.cert_id == "r-deliv").first().status == "DELIVERED"
        assert db.query(CertificateLog).filter(CertificateLog.cert_id == "r-unk").first().status == "UNKNOWN"
        assert db.query(CertificateLog).filter(CertificateLog.cert_id == "r-fail").first().status == "RETRYING"


# 14. Invalid / suppressed recipient
def test_14_invalid_and_suppressed_recipient():
    with SessionLocal() as db:
        db.add(RecipientSuppression(email="bounced@test.com", reason="hard_bounce", source_provider="resend"))
        db.commit()

        rec_bad = CertificateLog(name="Bad", email="not-an-email", event="E", tier="P")
        res1 = dispatch_certificate_delivery(db, rec_bad, b"%PDF-1.4\n" + b"0" * 200)
        assert res1.outcome == "FAILED"
        assert res1.error_class.value == "INVALID_RECIPIENT"

        rec_sup = CertificateLog(name="Sup", email="bounced@test.com", event="E", tier="P")
        res2 = dispatch_certificate_delivery(db, rec_sup, b"%PDF-1.4\n" + b"0" * 200)
        assert res2.outcome == "FAILED"
        assert "suppressed" in res2.error_message.lower()


# 15. Cancellation during processing
def test_15_cancellation_during_processing():
    headers = _admin_headers()
    batch_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(BatchJob(batch_id=batch_id, event="CancelTest", status="QUEUED", total_records=3))
        for i in range(3):
            db.add(CertificateLog(batch_id=batch_id, name=f"C{i}", email=f"c{i}@t.com", event="CancelTest", tier="P", status="QUEUED"))
        db.commit()

    resp = client.post(f"/api/jobs/{batch_id}/cancel", json={"password": "prod-audit-secret-pw"}, headers=headers)
    assert resp.status_code == 200
    status = client.get(f"/api/jobs/{batch_id}", headers=headers).json()
    assert status["cancelled"] == 3
    assert status["batch_status"] == "CANCELLED"


# 16. Database connection failure
def test_16_database_connection_failure():
    def broken_db():
        mock_sess = MagicMock()
        mock_sess.execute.side_effect = RuntimeError("DB connection lost")
        yield mock_sess

    main.app.dependency_overrides[main.get_db] = broken_db
    try:
        resp = client.get("/health")
        assert resp.status_code == 503
    finally:
        main.app.dependency_overrides.clear()


# 17. Provider webhook verification (Resend + Mailgun + suppression)
def test_17_provider_webhook_verification():
    with SessionLocal() as db:
        db.add(CertificateLog(cert_id="wh-1", name="W", email="w@test.com", event="E", tier="P", status="SENT", provider_name="resend", provider_message_id="re_msg_99"))
        db.commit()

    payload = json.dumps({
        "type": "email.bounced",
        "data": {"email_id": "re_msg_99", "to": ["w@test.com"]},
    }).encode("utf-8")

    # Invalid signature must be rejected (401)
    bad = client.post("/api/webhooks/resend", content=payload, headers={"svix-id": "msg_1", "svix-timestamp": str(int(time.time())), "svix-signature": "v1,bad"})
    assert bad.status_code == 401

    # Valid Svix signature
    ts = str(int(time.time()))
    svix_id = "msg_valid_1"
    secret_bytes = base64.b64decode(config.RESEND_WEBHOOK_SECRET.split("_", 1)[1])
    sig = base64.b64encode(hmac.new(secret_bytes, f"{svix_id}.{ts}.".encode("utf-8") + payload, hashlib.sha256).digest()).decode("ascii")
    good = client.post("/api/webhooks/resend", content=payload, headers={"svix-id": svix_id, "svix-timestamp": ts, "svix-signature": f"v1,{sig}"})
    assert good.status_code == 200

    with SessionLocal() as db:
        assert db.query(CertificateLog).filter(CertificateLog.cert_id == "wh-1").first().status == "BOUNCED"
        assert db.query(RecipientSuppression).filter(RecipientSuppression.email == "w@test.com").first() is not None


# 18. Daily quota reset
def test_18_daily_quota_reset():
    with SessionLocal() as db:
        sync_provider_configs(db)
        prov = db.query(EmailProviderConfig).filter(EmailProviderConfig.name == "resend").first()
        prov.is_exhausted = True
        prov.exhausted_until = utcnow() - datetime.timedelta(minutes=5)
        db.commit()

        sync_provider_configs(db)
        prov_after = db.query(EmailProviderConfig).filter(EmailProviderConfig.name == "resend").first()
        assert prov_after.is_exhausted is False


# 19. PDF generation failure
def test_19_pdf_generation_failure_handled():
    batch_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(BatchJob(batch_id=batch_id, event="PdfFail", status="QUEUED", total_records=1))
        db.add(CertificateLog(batch_id=batch_id, name="FailPdf", email="fp@test.com", event="PdfFail", tier="P", status="QUEUED"))
        db.commit()

    with patch("engines.worker.generate_pdf_bytes", side_effect=RuntimeError("Template missing")):
        process_batch(batch_id, send_email=True)

    with SessionLocal() as db:
        rec = db.query(CertificateLog).filter(CertificateLog.batch_id == batch_id).first()
        assert rec.status == "FAILED"
        assert rec.last_error_code == "PDF_RENDER_ERROR"


# 20. Application restart during an active batch (PENDING/QUEUED preserved, not marked FAILED!)
def test_20_app_restart_preserves_pending_and_resumes():
    batch_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(BatchJob(batch_id=batch_id, event="RestartTest", status="PROCESSING", total_records=2))
        db.add(CertificateLog(batch_id=batch_id, name="R1", email="r1@t.com", event="RestartTest", tier="P", status="PENDING"))
        db.add(CertificateLog(batch_id=batch_id, name="R2", email="r2@t.com", event="RestartTest", tier="P", status="QUEUED"))
        db.commit()

        recover_stale_jobs(db)
        pending_count = db.query(CertificateLog).filter(
            CertificateLog.batch_id == batch_id,
            CertificateLog.status.in_(["PENDING", "QUEUED"]),
        ).count()
        assert pending_count == 2
