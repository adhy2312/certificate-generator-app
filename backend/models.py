import datetime
import uuid
from sqlalchemy import (
    Column,
    Integer,
    Float,
    String,
    Boolean,
    Text,
    DateTime,
    UniqueConstraint,
    Index,
)
from database import Base


def generate_uuid():
    return str(uuid.uuid4())


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


class CertificateLog(Base):
    """Persistent certificate issuance and delivery record."""
    __tablename__ = "certificate_logs"

    id = Column(Integer, primary_key=True, index=True)
    cert_id = Column(String, unique=True, index=True, default=generate_uuid)
    cert_type = Column(String, default="Certificate of Participation")
    batch_id = Column(String, index=True, nullable=True)
    name = Column(String, index=True)
    email = Column(String, index=True)
    event = Column(String)
    tier = Column(String)
    date = Column(String)
    # States: QUEUED, PENDING, PROCESSING, SENT, DELIVERED, FAILED, RETRYING, CANCELLED, UNKNOWN, BOUNCED, DEFERRED, GENERATED
    status = Column(String, default="QUEUED", index=True)
    error_message = Column(String, nullable=True)
    idempotency_key = Column(String, unique=True, index=True, nullable=True)
    provider_name = Column(String, nullable=True, index=True)
    provider_message_id = Column(String, nullable=True, index=True)
    attempt_count = Column(Integer, default=0)
    next_retry_at = Column(DateTime, nullable=True, index=True)
    locked_by = Column(String, nullable=True, index=True)
    locked_at = Column(DateTime, nullable=True)
    last_error_code = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow, index=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_cert_batch_status", "batch_id", "status"),
        Index("ix_cert_status_retry", "status", "next_retry_at"),
    )


class BatchJob(Base):
    """Durable batch job metadata and worker lease state."""
    __tablename__ = "batch_jobs"

    id = Column(Integer, primary_key=True, index=True)
    batch_id = Column(String, unique=True, index=True, default=generate_uuid)
    event = Column(String, nullable=False)
    date = Column(String, nullable=True)
    cert_type = Column(String, default="Certificate of Participation")
    send_email = Column(Boolean, default=True)
    # States: QUEUED, PROCESSING, COMPLETED, PARTIAL, FAILED, CANCELLED
    status = Column(String, default="QUEUED", index=True)
    total_records = Column(Integer, default=0)
    skipped_records = Column(Integer, default=0)
    request_idempotency_key = Column(String, unique=True, nullable=True, index=True)
    worker_id = Column(String, nullable=True, index=True)
    lease_expires_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, index=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class EmailProviderConfig(Base):
    """Persisted provider configuration, limits, and circuit-breaker/exhaustion state."""
    __tablename__ = "email_provider_configs"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True)  # resend, brevo, mailgun, smtp, gas_legacy
    role = Column(String, default="primary")  # primary, secondary, legacy
    enabled = Column(Boolean, default=True)
    verified_domain = Column(String, nullable=True)
    sender_address = Column(String, nullable=True)
    configured_daily_limit = Column(Integer, default=100)
    provider_approved_daily_limit = Column(Integer, nullable=True)  # None = not yet verified
    rate_limit_per_sec = Column(Float, default=2.0)
    max_concurrent = Column(Integer, default=2)
    quota_reset_type = Column(String, default="utc_midnight")  # utc_midnight, rolling_24h, monthly
    is_exhausted = Column(Boolean, default=False)
    exhausted_until = Column(DateTime, nullable=True)
    consecutive_failures = Column(Integer, default=0)
    circuit_open_until = Column(DateTime, nullable=True)
    last_error = Column(String, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class EmailQuotaUsage(Base):
    """Persistent, atomically updated quota & delivery outcome counters per provider window."""
    __tablename__ = "email_quota_usage"

    id = Column(Integer, primary_key=True, index=True)
    provider_name = Column(String, nullable=False, index=True)
    window_key = Column(String, nullable=False, index=True)  # e.g. 2026-12-04
    reserved_count = Column(Integer, default=0)
    submitted_count = Column(Integer, default=0)
    accepted_count = Column(Integer, default=0)
    delivered_count = Column(Integer, default=0)
    failed_count = Column(Integer, default=0)
    bounced_count = Column(Integer, default=0)
    deferred_count = Column(Integer, default=0)
    unknown_count = Column(Integer, default=0)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        UniqueConstraint("provider_name", "window_key", name="uq_provider_window"),
    )


class DeliveryAttempt(Base):
    """Immutable audit log of every email submission attempt."""
    __tablename__ = "delivery_attempts"

    id = Column(Integer, primary_key=True, index=True)
    cert_id = Column(String, nullable=False, index=True)
    batch_id = Column(String, nullable=True, index=True)
    attempt_number = Column(Integer, default=1)
    provider_name = Column(String, nullable=False, index=True)
    idempotency_key = Column(String, nullable=True, index=True)
    # ACCEPTED, FAILED, DEFERRED, UNKNOWN
    status = Column(String, nullable=False, index=True)
    error_class = Column(String, nullable=True, index=True)
    error_message = Column(String, nullable=True)
    provider_message_id = Column(String, nullable=True, index=True)
    http_status = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=utcnow, index=True)


class RecipientSuppression(Base):
    """Suppression list populated from hard bounces, complaints, and unsubscribes."""
    __tablename__ = "recipient_suppressions"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, nullable=False, index=True)
    reason = Column(String, nullable=False)  # hard_bounce, complaint, unsubscribed, invalid_address
    source_provider = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class ProviderWebhookEvent(Base):
    """Raw & verified provider webhook events for delivery, bounce, and complaint tracking."""
    __tablename__ = "provider_webhook_events"

    id = Column(Integer, primary_key=True, index=True)
    provider_name = Column(String, nullable=False, index=True)
    event_id = Column(String, unique=True, nullable=True, index=True)
    event_type = Column(String, nullable=False, index=True)
    provider_message_id = Column(String, nullable=True, index=True)
    recipient_email = Column(String, nullable=True, index=True)
    raw_payload = Column(Text, nullable=True)
    signature_valid = Column(Boolean, default=False)
    processed = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utcnow, index=True)
