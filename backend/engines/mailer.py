import smtplib
import os
import re
import hmac
import hashlib
import base64
import random
import time
import logging
import threading
import datetime
from dataclasses import dataclass
from enum import Enum
from email.message import EmailMessage
import requests
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

import config
from database import SessionLocal, IS_SQLITE
from models import (
    CertificateLog,
    EmailProviderConfig,
    EmailQuotaUsage,
    DeliveryAttempt,
    RecipientSuppression,
)
from engines.certificate import validate_pdf_bytes

logger = logging.getLogger(__name__)
env = Environment(
    loader=FileSystemLoader(config.TEMPLATES_DIR),
    autoescape=select_autoescape(["html", "xml"]),
)

_http_session = requests.Session()
_sqlite_quota_lock = threading.Lock()
_sync_config_lock = threading.Lock()


class ErrorClass(str, Enum):
    INVALID_RECIPIENT = "INVALID_RECIPIENT"
    AUTH_FAILURE = "AUTH_FAILURE"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    RATE_LIMITED = "RATE_LIMITED"
    NETWORK_TIMEOUT = "NETWORK_TIMEOUT"
    PROVIDER_OUTAGE = "PROVIDER_OUTAGE"
    INVALID_ATTACHMENT = "INVALID_ATTACHMENT"
    PERMANENT_REJECTION = "PERMANENT_REJECTION"
    AMBIGUOUS_OUTCOME = "AMBIGUOUS_OUTCOME"


RETRYABLE_ERRORS = {ErrorClass.RATE_LIMITED, ErrorClass.PROVIDER_OUTAGE, ErrorClass.NETWORK_TIMEOUT}


@dataclass
class SendResult:
    outcome: str  # ACCEPTED | FAILED | DEFERRED | UNKNOWN
    provider_name: str
    provider_message_id: str | None = None
    error_class: ErrorClass | None = None
    error_message: str | None = None
    http_status: int | None = None
    retry_after_seconds: float | None = None


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def get_window_key(quota_reset_type: str = "utc_midnight", now: datetime.datetime | None = None) -> str:
    now = now or utcnow()
    if quota_reset_type == "monthly":
        return now.strftime("%Y-%m")
    return now.strftime("%Y-%m-%d")


def compute_next_reset_at(quota_reset_type: str = "utc_midnight", now: datetime.datetime | None = None) -> datetime.datetime:
    now = now or utcnow()
    if quota_reset_type == "rolling_24h":
        return now + datetime.timedelta(hours=24)
    if quota_reset_type == "monthly":
        year = now.year + (1 if now.month == 12 else 0)
        month = 1 if now.month == 12 else now.month + 1
        return datetime.datetime(year, month, 1)
    # utc_midnight
    tomorrow = (now + datetime.timedelta(days=1)).date()
    return datetime.datetime(tomorrow.year, tomorrow.month, tomorrow.day)


def compute_backoff_seconds(attempt: int, retry_after: float | None = None, base: float = 2.0, cap: float = 120.0) -> float:
    if retry_after is not None and retry_after > 0:
        return min(cap, retry_after + random.uniform(0.1, 0.5))
    exp = min(cap, base * (2 ** max(0, attempt - 1)))
    jitter = random.uniform(0, exp * 0.25)
    return round(exp + jitter, 2)


# ---------------------------------------------------------------------------
# Per-Provider Rate & Concurrency Limiter
# ---------------------------------------------------------------------------
class _ProviderLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._next_allowed: dict[str, float] = {}
        self._semaphores: dict[str, threading.Semaphore] = {}

    def acquire(self, provider_name: str, rate_per_sec: float, max_concurrent: int):
        with self._lock:
            if provider_name not in self._semaphores:
                self._semaphores[provider_name] = threading.Semaphore(max(1, max_concurrent))
            sem = self._semaphores[provider_name]

        sem.acquire()
        if rate_per_sec > 0:
            interval = 1.0 / rate_per_sec
            with self._lock:
                now = time.monotonic()
                wait_until = self._next_allowed.get(provider_name, now)
                sleep_for = max(0.0, wait_until - now)
                self._next_allowed[provider_name] = max(now, wait_until) + interval
            if sleep_for > 0:
                time.sleep(sleep_for)

    def release(self, provider_name: str):
        with self._lock:
            sem = self._semaphores.get(provider_name)
        if sem:
            sem.release()


_limiter = _ProviderLimiter()


# ---------------------------------------------------------------------------
# SMTP Connection Manager (single configured relay/account)
# ---------------------------------------------------------------------------
class SMTPConnectionManager:
    def __init__(self, host=None, port=None, user=None, password=None, timeout=20, delay_between_sends=0.0):
        self.host = host or config.SMTP_SERVER
        self.port = int(port or config.SMTP_PORT)
        self.user = user or config.SENDER_EMAIL
        self.password = password or config.SENDER_PASS
        self.timeout = timeout
        self.delay_between_sends = delay_between_sends
        self.smtp = None
        self.is_connected = False
        self._lock = threading.Lock()

    def connect(self):
        if not self.user or not self.password:
            raise ValueError("Sender email and password/app password are not configured.")
        if self.smtp:
            try:
                self.smtp.quit()
            except Exception:
                pass
        if self.port == 465:
            self.smtp = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout)
            self.smtp.ehlo()
        else:
            self.smtp = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            self.smtp.ehlo()
            self.smtp.starttls()
            self.smtp.ehlo()
        self.smtp.login(self.user, self.password)
        self.is_connected = True

    def send_message_classified(self, msg: EmailMessage) -> SendResult:
        with self._lock:
            try:
                if not self.is_connected or not self.smtp:
                    self.connect()
                self.smtp.send_message(msg)
                if self.delay_between_sends > 0:
                    time.sleep(self.delay_between_sends)
                return SendResult(outcome="ACCEPTED", provider_name="smtp")
            except smtplib.SMTPRecipientsRefused as e:
                return SendResult(
                    outcome="FAILED",
                    provider_name="smtp",
                    error_class=ErrorClass.INVALID_RECIPIENT,
                    error_message=f"Recipient refused: {e}",
                )
            except smtplib.SMTPAuthenticationError as e:
                self.is_connected = False
                return SendResult(
                    outcome="FAILED",
                    provider_name="smtp",
                    error_class=ErrorClass.AUTH_FAILURE,
                    error_message=f"SMTP authentication error: {e}",
                )
            except smtplib.SMTPResponseException as e:
                code = e.smtp_code
                err_text = e.smtp_error.decode("utf-8", errors="ignore") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
                lower = err_text.lower()
                if "quota" in lower or "daily" in lower or code == 452:
                    return SendResult(
                        outcome="FAILED",
                        provider_name="smtp",
                        error_class=ErrorClass.QUOTA_EXHAUSTED,
                        error_message=f"SMTP quota exceeded ({code}): {err_text}",
                        http_status=code,
                    )
                if code in (421, 450, 451):
                    return SendResult(
                        outcome="DEFERRED",
                        provider_name="smtp",
                        error_class=ErrorClass.RATE_LIMITED,
                        error_message=f"SMTP temporary throttle ({code}): {err_text}",
                        http_status=code,
                        retry_after_seconds=5.0,
                    )
                return SendResult(
                    outcome="FAILED",
                    provider_name="smtp",
                    error_class=ErrorClass.PERMANENT_REJECTION,
                    error_message=f"SMTP error ({code}): {err_text}",
                    http_status=code,
                )
            except (TimeoutError, smtplib.SMTPServerDisconnected, ConnectionResetError, BrokenPipeError) as e:
                # Socket dropped mid-send -> outcome is ambiguous
                self.is_connected = False
                return SendResult(
                    outcome="UNKNOWN",
                    provider_name="smtp",
                    error_class=ErrorClass.AMBIGUOUS_OUTCOME,
                    error_message=f"Ambiguous SMTP socket error: {type(e).__name__}: {e}",
                )
            except Exception as e:
                self.is_connected = False
                return SendResult(
                    outcome="FAILED",
                    provider_name="smtp",
                    error_class=ErrorClass.PROVIDER_OUTAGE,
                    error_message=f"SMTP error: {type(e).__name__}: {e}",
                )

    def close(self):
        with self._lock:
            if self.smtp:
                try:
                    self.smtp.quit()
                except Exception:
                    pass
                finally:
                    self.smtp = None
                    self.is_connected = False


# ---------------------------------------------------------------------------
# Provider Adapters
# ---------------------------------------------------------------------------
class EmailProviderAdapter:
    name: str = "base"

    def send(
        self,
        to_email: str,
        name: str,
        subject: str,
        html_body: str,
        pdf_data: bytes,
        attachment_filename: str,
        idempotency_key: str,
    ) -> SendResult:
        raise NotImplementedError


def _parse_retry_after(resp: requests.Response) -> float | None:
    val = resp.headers.get("Retry-After")
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None


class ResendAdapter(EmailProviderAdapter):
    name = "resend"

    def send(self, to_email, name, subject, html_body, pdf_data, attachment_filename, idempotency_key) -> SendResult:
        from_addr = config.RESEND_FROM_EMAIL or config.SENDER_EMAIL or "onboarding@resend.dev"
        payload = {
            "from": f"{config.SENDER_NAME} <{from_addr}>",
            "to": [to_email],
            "subject": subject,
            "html": html_body,
            "attachments": [
                {
                    "filename": attachment_filename,
                    "content": base64.b64encode(pdf_data).decode("utf-8"),
                }
            ],
        }
        headers = {
            "Authorization": f"Bearer {config.RESEND_API_KEY}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        }
        try:
            resp = _http_session.post("https://api.resend.com/emails", headers=headers, json=payload, timeout=(5, 25))
        except requests.ConnectTimeout as e:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.NETWORK_TIMEOUT, error_message=f"Resend connect timeout: {e}")
        except requests.ReadTimeout as e:
            return SendResult(outcome="UNKNOWN", provider_name=self.name, error_class=ErrorClass.AMBIGUOUS_OUTCOME, error_message=f"Resend read timeout (ambiguous): {e}")
        except requests.RequestException as e:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PROVIDER_OUTAGE, error_message=f"Resend network error: {e}")

        if resp.status_code in (200, 201):
            msg_id = None
            try:
                msg_id = resp.json().get("id")
            except Exception:
                pass
            return SendResult(outcome="ACCEPTED", provider_name=self.name, provider_message_id=msg_id, http_status=resp.status_code)

        body_text = resp.text[:300]
        lower = body_text.lower()
        if resp.status_code in (401, 403) and ("api key" in lower or "unauthorized" in lower or "invalid" in lower and "key" in lower):
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.AUTH_FAILURE, error_message=f"Resend auth error ({resp.status_code}): {body_text}", http_status=resp.status_code)
        if resp.status_code == 429:
            if "daily" in lower or "quota" in lower or "monthly" in lower:
                return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.QUOTA_EXHAUSTED, error_message=f"Resend quota exceeded: {body_text}", http_status=429)
            return SendResult(outcome="DEFERRED", provider_name=self.name, error_class=ErrorClass.RATE_LIMITED, error_message=f"Resend rate limited: {body_text}", http_status=429, retry_after_seconds=_parse_retry_after(resp) or 2.0)
        if resp.status_code in (400, 422):
            if "recipient" in lower or "email" in lower and "invalid" in lower:
                return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.INVALID_RECIPIENT, error_message=f"Resend invalid recipient: {body_text}", http_status=resp.status_code)
            if "attachment" in lower:
                return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.INVALID_ATTACHMENT, error_message=f"Resend invalid attachment: {body_text}", http_status=resp.status_code)
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PERMANENT_REJECTION, error_message=f"Resend rejected ({resp.status_code}): {body_text}", http_status=resp.status_code)
        if resp.status_code >= 500:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PROVIDER_OUTAGE, error_message=f"Resend server error ({resp.status_code}): {body_text}", http_status=resp.status_code)
        return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PERMANENT_REJECTION, error_message=f"Resend error ({resp.status_code}): {body_text}", http_status=resp.status_code)


class BrevoAdapter(EmailProviderAdapter):
    name = "brevo"

    def send(self, to_email, name, subject, html_body, pdf_data, attachment_filename, idempotency_key) -> SendResult:
        if not config.SENDER_EMAIL:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.AUTH_FAILURE, error_message="Brevo requires SENDER_EMAIL to be set.")
        payload = {
            "sender": {"name": config.SENDER_NAME, "email": config.SENDER_EMAIL},
            "to": [{"email": to_email, "name": name}],
            "subject": subject,
            "htmlContent": html_body,
            "headers": {"X-Idempotency-Key": idempotency_key},
            "attachment": [{"name": attachment_filename, "content": base64.b64encode(pdf_data).decode("utf-8")}],
        }
        headers = {"api-key": config.BREVO_API_KEY, "Content-Type": "application/json"}
        try:
            resp = _http_session.post("https://api.brevo.com/v3/smtp/email", headers=headers, json=payload, timeout=(5, 25))
        except requests.ConnectTimeout as e:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.NETWORK_TIMEOUT, error_message=f"Brevo connect timeout: {e}")
        except requests.ReadTimeout as e:
            return SendResult(outcome="UNKNOWN", provider_name=self.name, error_class=ErrorClass.AMBIGUOUS_OUTCOME, error_message=f"Brevo read timeout (ambiguous): {e}")
        except requests.RequestException as e:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PROVIDER_OUTAGE, error_message=f"Brevo network error: {e}")

        if resp.status_code in (200, 201, 202):
            msg_id = None
            try:
                msg_id = resp.json().get("messageId")
            except Exception:
                pass
            return SendResult(outcome="ACCEPTED", provider_name=self.name, provider_message_id=msg_id, http_status=resp.status_code)

        body_text = resp.text[:300]
        lower = body_text.lower()
        if resp.status_code in (401, 403):
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.AUTH_FAILURE, error_message=f"Brevo auth error ({resp.status_code}): {body_text}", http_status=resp.status_code)
        if resp.status_code == 402 or "credit" in lower or "quota" in lower:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.QUOTA_EXHAUSTED, error_message=f"Brevo quota exhausted: {body_text}", http_status=resp.status_code)
        if resp.status_code == 429:
            return SendResult(outcome="DEFERRED", provider_name=self.name, error_class=ErrorClass.RATE_LIMITED, error_message=f"Brevo rate limited: {body_text}", http_status=429, retry_after_seconds=_parse_retry_after(resp) or 2.0)
        if resp.status_code >= 500:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PROVIDER_OUTAGE, error_message=f"Brevo server error ({resp.status_code}): {body_text}", http_status=resp.status_code)
        return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PERMANENT_REJECTION, error_message=f"Brevo rejected ({resp.status_code}): {body_text}", http_status=resp.status_code)


class MailgunAdapter(EmailProviderAdapter):
    name = "mailgun"

    def send(self, to_email, name, subject, html_body, pdf_data, attachment_filename, idempotency_key) -> SendResult:
        from_addr = config.SENDER_EMAIL or f"noreply@{config.MAILGUN_DOMAIN}"
        try:
            resp = _http_session.post(
                f"https://api.mailgun.net/v3/{config.MAILGUN_DOMAIN}/messages",
                auth=("api", config.MAILGUN_API_KEY),
                data={
                    "from": f"{config.SENDER_NAME} <{from_addr}>",
                    "to": [to_email],
                    "subject": subject,
                    "html": html_body,
                    "v:idempotency_key": idempotency_key,
                },
                files=[("attachment", (attachment_filename, pdf_data, "application/pdf"))],
                timeout=(5, 25),
            )
        except requests.ConnectTimeout as e:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.NETWORK_TIMEOUT, error_message=f"Mailgun connect timeout: {e}")
        except requests.ReadTimeout as e:
            return SendResult(outcome="UNKNOWN", provider_name=self.name, error_class=ErrorClass.AMBIGUOUS_OUTCOME, error_message=f"Mailgun read timeout (ambiguous): {e}")
        except requests.RequestException as e:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PROVIDER_OUTAGE, error_message=f"Mailgun network error: {e}")

        if resp.status_code == 200:
            msg_id = None
            try:
                msg_id = resp.json().get("id")
            except Exception:
                pass
            return SendResult(outcome="ACCEPTED", provider_name=self.name, provider_message_id=msg_id, http_status=200)

        body_text = resp.text[:300]
        if resp.status_code in (401, 403):
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.AUTH_FAILURE, error_message=f"Mailgun auth error: {body_text}", http_status=resp.status_code)
        if resp.status_code == 429:
            return SendResult(outcome="DEFERRED", provider_name=self.name, error_class=ErrorClass.RATE_LIMITED, error_message=f"Mailgun rate limited: {body_text}", http_status=429, retry_after_seconds=_parse_retry_after(resp) or 2.0)
        if resp.status_code >= 500:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PROVIDER_OUTAGE, error_message=f"Mailgun server error ({resp.status_code}): {body_text}", http_status=resp.status_code)
        return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PERMANENT_REJECTION, error_message=f"Mailgun rejected ({resp.status_code}): {body_text}", http_status=resp.status_code)


class SMTPAdapter(EmailProviderAdapter):
    name = "smtp"

    def __init__(self, smtp_manager: SMTPConnectionManager | None = None):
        self._external_manager = smtp_manager

    def send(self, to_email, name, subject, html_body, pdf_data, attachment_filename, idempotency_key) -> SendResult:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{config.SENDER_NAME} <{config.SENDER_EMAIL}>"
        msg["To"] = to_email
        msg["X-Idempotency-Key"] = idempotency_key
        msg.set_content("Please enable HTML to view this email.")
        msg.add_alternative(html_body, subtype="html")
        msg.add_attachment(pdf_data, maintype="application", subtype="pdf", filename=attachment_filename)

        if self._external_manager is not None:
            return self._external_manager.send_message_classified(msg)
        mgr = SMTPConnectionManager(timeout=20, delay_between_sends=0.0)
        try:
            return mgr.send_message_classified(msg)
        finally:
            mgr.close()


class LegacyGASAdapter(EmailProviderAdapter):
    name = "gas_legacy"

    def send(self, to_email, name, subject, html_body, pdf_data, attachment_filename, idempotency_key) -> SendResult:
        gas_urls = [u.strip() for u in (config.GAS_MAILER_URL or "").split(",") if u.strip()]
        if not gas_urls:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.AUTH_FAILURE, error_message="GAS_MAILER_URL not configured.")
        gas_url = gas_urls[0]
        payload = {
            "to": to_email,
            "subject": subject,
            "html": html_body,
            "attachment_base64": base64.b64encode(pdf_data).decode("utf-8"),
            "filename": attachment_filename,
        }
        try:
            resp = _http_session.post(gas_url, json=payload, timeout=(5, 30))
        except requests.ConnectTimeout as e:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.NETWORK_TIMEOUT, error_message=f"GAS connect timeout: {e}")
        except requests.ReadTimeout as e:
            return SendResult(outcome="UNKNOWN", provider_name=self.name, error_class=ErrorClass.AMBIGUOUS_OUTCOME, error_message=f"GAS read timeout (ambiguous): {e}")
        except requests.RequestException as e:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PROVIDER_OUTAGE, error_message=f"GAS request failed: {e}")

        try:
            rj = resp.json()
        except ValueError:
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PROVIDER_OUTAGE, error_message=f"GAS non-JSON response: {resp.text[:160]}", http_status=resp.status_code)

        if resp.status_code == 200 and rj.get("success"):
            return SendResult(outcome="ACCEPTED", provider_name=self.name, http_status=200)
        err = str(rj.get("error", resp.text))
        lower = err.lower()
        if any(k in lower for k in ["too many times for one day", "quota", "limit exceeded"]):
            return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.QUOTA_EXHAUSTED, error_message=f"GAS quota exceeded: {err}")
        return SendResult(outcome="FAILED", provider_name=self.name, error_class=ErrorClass.PERMANENT_REJECTION, error_message=f"GAS error: {err}")


def _get_adapter(provider_name: str, smtp_manager: SMTPConnectionManager | None = None) -> EmailProviderAdapter | None:
    if provider_name == "resend" and config.RESEND_API_KEY:
        return ResendAdapter()
    if provider_name == "brevo" and config.BREVO_API_KEY:
        return BrevoAdapter()
    if provider_name == "mailgun" and config.MAILGUN_API_KEY and config.MAILGUN_DOMAIN:
        return MailgunAdapter()
    if provider_name == "smtp" and config.SENDER_EMAIL and config.SENDER_PASS:
        return SMTPAdapter(smtp_manager=smtp_manager)
    if provider_name == "gas_legacy" and config.ALLOW_LEGACY_GAS and config.GAS_MAILER_URL:
        return LegacyGASAdapter()
    return None


def _configured_provider_specs() -> list[dict]:
    """Builds ordered provider specifications from environment configuration."""
    available = {}
    if config.RESEND_API_KEY:
        from_addr = config.RESEND_FROM_EMAIL or config.SENDER_EMAIL or "onboarding@resend.dev"
        domain = from_addr.split("@")[-1] if "@" in from_addr else ""
        available["resend"] = {
            "name": "resend",
            "verified_domain": config.VERIFIED_SENDING_DOMAIN or domain,
            "sender_address": from_addr,
            "configured_daily_limit": config.RESEND_DAILY_LIMIT,
            "provider_approved_daily_limit": config.RESEND_APPROVED_DAILY_LIMIT or None,
            "rate_limit_per_sec": config.RESEND_RATE_LIMIT_PER_SEC,
            "max_concurrent": config.MAX_CONCURRENT_MAILERS,
            "quota_reset_type": config.RESEND_QUOTA_RESET_TYPE,
        }
    if config.BREVO_API_KEY:
        domain = config.SENDER_EMAIL.split("@")[-1] if "@" in (config.SENDER_EMAIL or "") else ""
        available["brevo"] = {
            "name": "brevo",
            "verified_domain": config.VERIFIED_SENDING_DOMAIN or domain,
            "sender_address": config.SENDER_EMAIL,
            "configured_daily_limit": config.BREVO_DAILY_LIMIT,
            "provider_approved_daily_limit": config.BREVO_APPROVED_DAILY_LIMIT or None,
            "rate_limit_per_sec": config.BREVO_RATE_LIMIT_PER_SEC,
            "max_concurrent": config.MAX_CONCURRENT_MAILERS,
            "quota_reset_type": config.BREVO_QUOTA_RESET_TYPE,
        }
    if config.MAILGUN_API_KEY and config.MAILGUN_DOMAIN:
        available["mailgun"] = {
            "name": "mailgun",
            "verified_domain": config.MAILGUN_DOMAIN,
            "sender_address": config.SENDER_EMAIL or f"noreply@{config.MAILGUN_DOMAIN}",
            "configured_daily_limit": config.MAILGUN_DAILY_LIMIT,
            "provider_approved_daily_limit": config.MAILGUN_APPROVED_DAILY_LIMIT or None,
            "rate_limit_per_sec": config.MAILGUN_RATE_LIMIT_PER_SEC,
            "max_concurrent": config.MAX_CONCURRENT_MAILERS,
            "quota_reset_type": config.MAILGUN_QUOTA_RESET_TYPE,
        }
    if config.SENDER_EMAIL and config.SENDER_PASS:
        domain = config.SENDER_EMAIL.split("@")[-1] if "@" in config.SENDER_EMAIL else ""
        available["smtp"] = {
            "name": "smtp",
            "verified_domain": domain,
            "sender_address": config.SENDER_EMAIL,
            "configured_daily_limit": config.SMTP_DAILY_LIMIT,
            "provider_approved_daily_limit": config.SMTP_APPROVED_DAILY_LIMIT or None,
            "rate_limit_per_sec": config.SMTP_RATE_LIMIT_PER_SEC,
            "max_concurrent": 1,
            "quota_reset_type": config.SMTP_QUOTA_RESET_TYPE,
        }
    if config.ALLOW_LEGACY_GAS and config.GAS_MAILER_URL:
        available["gas_legacy"] = {
            "name": "gas_legacy",
            "verified_domain": "",
            "sender_address": "",
            "configured_daily_limit": config.GAS_DAILY_LIMIT,
            "provider_approved_daily_limit": None,
            "rate_limit_per_sec": 0.5,
            "max_concurrent": 1,
            "quota_reset_type": "rolling_24h",
        }

    ordered: list[dict] = []
    if config.PRIMARY_MAIL_PROVIDER and config.PRIMARY_MAIL_PROVIDER in available:
        spec = dict(available.pop(config.PRIMARY_MAIL_PROVIDER))
        spec["role"] = "primary"
        ordered.append(spec)

    if config.SECONDARY_MAIL_PROVIDER and config.SECONDARY_MAIL_PROVIDER in available:
        spec = dict(available.pop(config.SECONDARY_MAIL_PROVIDER))
        spec["role"] = "secondary"
        ordered.append(spec)

    for default_name in ["resend", "brevo", "mailgun", "smtp", "gas_legacy"]:
        if default_name in available:
            spec = dict(available.pop(default_name))
            if not ordered:
                spec["role"] = "primary"
            elif len(ordered) == 1:
                spec["role"] = "secondary"
            else:
                spec["role"] = "legacy" if default_name == "gas_legacy" else "secondary"
            ordered.append(spec)

    return ordered


def sync_provider_configs(db: Session) -> list[EmailProviderConfig]:
    """Thread-safe synchronization of provider configs into PostgreSQL/SQLite without overwriting active exhaustion state."""
    from sqlalchemy.exc import IntegrityError
    specs = _configured_provider_specs()
    configured_names = {s["name"] for s in specs}
    now = utcnow()

    with _sync_config_lock:
        for attempt in range(2):
            try:
                existing_rows = {r.name: r for r in db.query(EmailProviderConfig).all()}
                for name, row in existing_rows.items():
                    if name not in configured_names:
                        row.enabled = False

                result_rows = []
                for spec in specs:
                    row = existing_rows.get(spec["name"])
                    if not row:
                        row = EmailProviderConfig(name=spec["name"])
                        db.add(row)
                    row.role = spec["role"]
                    row.enabled = True
                    row.verified_domain = spec["verified_domain"]
                    row.sender_address = spec["sender_address"]
                    row.configured_daily_limit = spec["configured_daily_limit"]
                    row.provider_approved_daily_limit = spec["provider_approved_daily_limit"]
                    row.rate_limit_per_sec = spec["rate_limit_per_sec"]
                    row.max_concurrent = spec["max_concurrent"]
                    row.quota_reset_type = spec["quota_reset_type"]
                    if row.is_exhausted and row.exhausted_until and row.exhausted_until <= now:
                        row.is_exhausted = False
                        row.exhausted_until = None
                    if row.circuit_open_until and row.circuit_open_until <= now:
                        row.circuit_open_until = None
                        row.consecutive_failures = 0
                    result_rows.append(row)

                db.commit()
                return result_rows
            except IntegrityError:
                db.rollback()
                if attempt == 1:
                    raise
        return db.query(EmailProviderConfig).filter(EmailProviderConfig.enabled == True).all()


def _effective_limit(provider: EmailProviderConfig) -> int:
    if provider.provider_approved_daily_limit and provider.provider_approved_daily_limit > 0:
        return min(provider.configured_daily_limit, provider.provider_approved_daily_limit)
    return provider.configured_daily_limit


def reserve_quota_slot(db: Session, provider_name: str) -> tuple[bool, str | None, EmailProviderConfig | None]:
    """
    Atomically reserves 1 quota slot in EmailQuotaUsage using row-level locking.
    Returns (allowed, reason_if_denied, provider_row).
    """
    now = utcnow()

    def _do_reserve() -> tuple[bool, str | None, EmailProviderConfig | None]:
        prov_q = db.query(EmailProviderConfig).filter(EmailProviderConfig.name == provider_name)
        if not IS_SQLITE:
            prov_q = prov_q.with_for_update()
        prov = prov_q.first()
        if not prov or not prov.enabled:
            return False, f"Provider '{provider_name}' is not enabled.", prov

        if prov.circuit_open_until and prov.circuit_open_until > now:
            return False, f"Provider '{provider_name}' circuit breaker open until {prov.circuit_open_until.isoformat()}Z.", prov

        if prov.is_exhausted and prov.exhausted_until and prov.exhausted_until > now:
            return False, f"Provider '{provider_name}' daily quota exhausted until {prov.exhausted_until.isoformat()}Z.", prov
        elif prov.is_exhausted:
            prov.is_exhausted = False
            prov.exhausted_until = None

        window_key = get_window_key(prov.quota_reset_type, now)
        usage_q = db.query(EmailQuotaUsage).filter(
            EmailQuotaUsage.provider_name == provider_name,
            EmailQuotaUsage.window_key == window_key,
        )
        if not IS_SQLITE:
            usage_q = usage_q.with_for_update()
        usage = usage_q.first()
        if not usage:
            usage = EmailQuotaUsage(provider_name=provider_name, window_key=window_key, reserved_count=0)
            db.add(usage)
            db.flush()

        limit = _effective_limit(prov)
        if usage.reserved_count >= limit:
            prov.is_exhausted = True
            prov.exhausted_until = compute_next_reset_at(prov.quota_reset_type, now)
            prov.last_error = f"Configured/approved daily limit ({limit}) reached."
            db.commit()
            return False, prov.last_error, prov

        usage.reserved_count = (usage.reserved_count or 0) + 1
        db.commit()
        return True, None, prov

    if IS_SQLITE:
        with _sqlite_quota_lock:
            return _do_reserve()
    return _do_reserve()


def _record_quota_outcome(db: Session, provider_name: str, quota_reset_type: str, result: SendResult):
    now = utcnow()
    window_key = get_window_key(quota_reset_type, now)

    def _do_update():
        usage_q = db.query(EmailQuotaUsage).filter(
            EmailQuotaUsage.provider_name == provider_name,
            EmailQuotaUsage.window_key == window_key,
        )
        if not IS_SQLITE:
            usage_q = usage_q.with_for_update()
        usage = usage_q.first()
        if not usage:
            usage = EmailQuotaUsage(provider_name=provider_name, window_key=window_key)
            db.add(usage)
            db.flush()

        usage.submitted_count = (usage.submitted_count or 0) + 1
        if result.outcome == "ACCEPTED":
            usage.accepted_count = (usage.accepted_count or 0) + 1
        elif result.outcome == "DEFERRED":
            usage.deferred_count = (usage.deferred_count or 0) + 1
        elif result.outcome == "UNKNOWN":
            usage.unknown_count = (usage.unknown_count or 0) + 1
        else:
            usage.failed_count = (usage.failed_count or 0) + 1

        prov = db.query(EmailProviderConfig).filter(EmailProviderConfig.name == provider_name).first()
        if prov:
            if result.outcome == "ACCEPTED":
                prov.consecutive_failures = 0
                prov.last_error = None
            else:
                prov.last_error = (result.error_message or "")[:250]
                if result.error_class == ErrorClass.QUOTA_EXHAUSTED:
                    prov.is_exhausted = True
                    prov.exhausted_until = compute_next_reset_at(prov.quota_reset_type, now)
                elif result.error_class in (ErrorClass.AUTH_FAILURE, ErrorClass.PROVIDER_OUTAGE):
                    prov.consecutive_failures = (prov.consecutive_failures or 0) + 1
                    if result.error_class == ErrorClass.AUTH_FAILURE or prov.consecutive_failures >= 5:
                        prov.circuit_open_until = now + datetime.timedelta(minutes=5)
        db.commit()

    if IS_SQLITE:
        with _sqlite_quota_lock:
            _do_update()
    else:
        _do_update()


def is_recipient_suppressed(db: Session, email: str) -> str | None:
    row = db.query(RecipientSuppression).filter(RecipientSuppression.email == email.strip().lower()).first()
    return row.reason if row else None


def dispatch_certificate_delivery(
    db: Session,
    cert_log: CertificateLog,
    pdf_bytes: bytes,
    smtp_manager: SMTPConnectionManager | None = None,
) -> SendResult:
    """
    Core idempotent, quota-enforced, rate-limited delivery dispatcher.
    - Checks RecipientSuppression list.
    - Validates PDF attachment bytes.
    - Prevents duplicate sends if already SENT/DELIVERED/UNKNOWN or if a prior ACCEPTED/UNKNOWN attempt exists.
    - Reserves persistent quota slot before calling provider.
    - Only fails over to secondary provider if primary failed BEFORE acceptance (never on UNKNOWN!).
    """
    clean_email = (cert_log.email or "").strip().lower()
    if not clean_email or "@" not in clean_email:
        return SendResult(outcome="FAILED", provider_name="none", error_class=ErrorClass.INVALID_RECIPIENT, error_message="Invalid recipient email address.")

    if not cert_log.cert_id:
        from models import generate_uuid
        cert_log.cert_id = generate_uuid()

    # Idempotency guard: check prior ACCEPTED or UNKNOWN DeliveryAttempt
    prior = db.query(DeliveryAttempt).filter(
        DeliveryAttempt.cert_id == cert_log.cert_id,
        DeliveryAttempt.status.in_(["ACCEPTED", "UNKNOWN"]),
    ).first()
    if prior:
        return SendResult(
            outcome=prior.status,
            provider_name=prior.provider_name,
            provider_message_id=prior.provider_message_id,
            error_message="Duplicate send prevented by idempotency check.",
        )

    suppressed_reason = is_recipient_suppressed(db, clean_email)
    if suppressed_reason:
        return SendResult(
            outcome="FAILED",
            provider_name="suppression",
            error_class=ErrorClass.INVALID_RECIPIENT,
            error_message=f"Recipient suppressed ({suppressed_reason}).",
        )

    valid_pdf, pdf_err = validate_pdf_bytes(pdf_bytes)
    if not valid_pdf:
        return SendResult(
            outcome="FAILED",
            provider_name="validator",
            error_class=ErrorClass.INVALID_ATTACHMENT,
            error_message=pdf_err,
        )

    cert_type = "Certificate of Participation" if cert_log.cert_type == "CERT_Template" else (cert_log.cert_type or "Certificate of Participation")
    clean_name = re.sub(r"[\r\n\t]+", " ", cert_log.name or "").strip().title()
    clean_event = re.sub(r"[\r\n\t]+", " ", cert_log.event or "Event").strip()
    safe_prefix = re.sub(r"[^a-zA-Z0-9_\-]", "_", clean_name)[:35].strip("_") or "Certificate"
    attachment_filename = f"{safe_prefix}_Certificate.pdf"
    subject = re.sub(r"[\r\n\t]+", " ", f"Your {cert_type} - {clean_event}").strip() or "Your Certificate"

    template = env.get_template("email_template.html")
    html_body = template.render(
        name=clean_name,
        event=clean_event,
        tier=cert_log.tier,
        cert_id=cert_log.cert_id,
        cert_type=cert_type,
    )

    providers = sync_provider_configs(db)
    enabled_providers = [p for p in providers if p.enabled]
    if not enabled_providers:
        return SendResult(
            outcome="FAILED",
            provider_name="none",
            error_class=ErrorClass.AUTH_FAILURE,
            error_message="No email provider configured. Set RESEND_API_KEY, BREVO_API_KEY, MAILGUN_API_KEY, or SENDER_EMAIL/SENDER_PASS.",
        )

    idempotency_key = cert_log.idempotency_key or cert_log.cert_id
    last_result: SendResult | None = None

    for prov in enabled_providers:
        adapter = _get_adapter(prov.name, smtp_manager=smtp_manager)
        if not adapter:
            continue

        allowed, deny_reason, prov_row = reserve_quota_slot(db, prov.name)
        if not allowed:
            last_result = SendResult(
                outcome="FAILED",
                provider_name=prov.name,
                error_class=ErrorClass.QUOTA_EXHAUSTED,
                error_message=deny_reason,
            )
            continue

        _limiter.acquire(prov.name, prov.rate_limit_per_sec, prov.max_concurrent)
        try:
            result = adapter.send(
                to_email=clean_email,
                name=clean_name,
                subject=subject,
                html_body=html_body,
                pdf_data=pdf_bytes,
                attachment_filename=attachment_filename,
                idempotency_key=idempotency_key,
            )
        finally:
            _limiter.release(prov.name)

        _record_quota_outcome(db, prov.name, prov.quota_reset_type, result)

        attempt_num = (cert_log.attempt_count or 0) + 1
        db.add(DeliveryAttempt(
            cert_id=cert_log.cert_id,
            batch_id=cert_log.batch_id,
            attempt_number=attempt_num,
            provider_name=prov.name,
            idempotency_key=idempotency_key,
            status=result.outcome,
            error_class=result.error_class.value if result.error_class else None,
            error_message=(result.error_message or "")[:250] if result.error_message else None,
            provider_message_id=result.provider_message_id,
            http_status=result.http_status,
        ))
        db.commit()

        if result.outcome == "ACCEPTED":
            return result

        # CRITICAL: Never fail over to another provider on ambiguous outcome or permanent recipient/attachment error!
        if result.outcome == "UNKNOWN" or result.error_class in (
            ErrorClass.AMBIGUOUS_OUTCOME,
            ErrorClass.INVALID_RECIPIENT,
            ErrorClass.INVALID_ATTACHMENT,
        ):
            return result

        last_result = result
        # Only try secondary provider if primary rejected cleanly before acceptance (e.g. quota/outage)

    return last_result or SendResult(
        outcome="FAILED",
        provider_name="none",
        error_class=ErrorClass.QUOTA_EXHAUSTED,
        error_message="All configured email providers are exhausted or unavailable.",
    )


def send_certificate_email(
    to_email: str,
    name: str,
    pdf_path: str = None,
    event: str = "Event",
    tier: str = "Participant",
    cert_id: str = "",
    cert_type: str = "Certificate of Participation",
    smtp_manager=None,
    pdf_bytes: bytes = None,
    db: Session | None = None,
) -> tuple[bool, str]:
    """Backward-compatible wrapper returning (success, message) backed by durable quota & idempotency."""
    try:
        if pdf_bytes is None:
            if not pdf_path or not os.path.exists(pdf_path):
                return False, "PDF generation failed or file is missing."
            with open(pdf_path, "rb") as f:
                pdf_bytes = f.read()

        own_db = db is None
        session = db or SessionLocal()
        try:
            cert_log = None
            if cert_id:
                cert_log = session.query(CertificateLog).filter(CertificateLog.cert_id == cert_id).first()
            if not cert_log:
                cert_log = CertificateLog(
                    cert_id=cert_id or None,
                    name=name,
                    email=to_email,
                    event=event,
                    tier=tier,
                    cert_type=cert_type,
                )
            res = dispatch_certificate_delivery(session, cert_log, pdf_bytes, smtp_manager=smtp_manager)
            return res.outcome == "ACCEPTED", ("Success" if res.outcome == "ACCEPTED" else (res.error_message or res.outcome))
        finally:
            if own_db:
                session.close()
    except Exception as e:
        logger.error(f"Unexpected error in send_certificate_email: {e}")
        return False, f"Unexpected Mail Error: {type(e).__name__} - {e}"


def get_mail_capacity_status(db: Session | None = None) -> dict:
    """
    Honest, persistent capacity & delivery telemetry.
    Separates configured capacity, provider-approved capacity, remaining quota,
    submitted/accepted/delivered/failed/bounced/deferred/unknown counts.
    """
    own_db = db is None
    session = db or SessionLocal()
    try:
        providers = sync_provider_configs(session)
        now = utcnow()
        provider_list = []
        total_configured = 0
        total_approved = 0
        has_all_approved = True
        total_remaining = 0

        agg = {
            "reserved": 0,
            "submitted": 0,
            "accepted": 0,
            "delivered": 0,
            "failed": 0,
            "bounced": 0,
            "deferred": 0,
            "unknown": 0,
        }

        for p in providers:
            wkey = get_window_key(p.quota_reset_type, now)
            usage = session.query(EmailQuotaUsage).filter(
                EmailQuotaUsage.provider_name == p.name,
                EmailQuotaUsage.window_key == wkey,
            ).first()
            reserved = usage.reserved_count if usage else 0
            submitted = usage.submitted_count if usage else 0
            accepted = usage.accepted_count if usage else 0
            delivered = usage.delivered_count if usage else 0
            failed = usage.failed_count if usage else 0
            bounced = usage.bounced_count if usage else 0
            deferred = usage.deferred_count if usage else 0
            unknown = usage.unknown_count if usage else 0

            eff_limit = _effective_limit(p)
            remaining = 0 if p.is_exhausted else max(0, eff_limit - reserved)

            total_configured += p.configured_daily_limit
            if p.provider_approved_daily_limit:
                total_approved += p.provider_approved_daily_limit
            else:
                has_all_approved = False
            total_remaining += remaining

            agg["reserved"] += reserved
            agg["submitted"] += submitted
            agg["accepted"] += accepted
            agg["delivered"] += delivered
            agg["failed"] += failed
            agg["bounced"] += bounced
            agg["deferred"] += deferred
            agg["unknown"] += unknown

            provider_list.append({
                "provider": p.name,
                "role": p.role,
                "enabled": p.enabled,
                "verified_domain": p.verified_domain or None,
                "sender_address": p.sender_address or None,
                "configured_daily_limit": p.configured_daily_limit,
                "provider_approved_daily_limit": p.provider_approved_daily_limit,
                "quota_reset_type": p.quota_reset_type,
                "rate_limit_per_sec": p.rate_limit_per_sec,
                "window_key": wkey,
                "reserved_today": reserved,
                "submitted_today": submitted,
                "accepted_today": accepted,
                "delivered_today": delivered,
                "failed_today": failed,
                "bounced_today": bounced,
                "deferred_today": deferred,
                "unknown_today": unknown,
                "remaining_quota": remaining,
                "exhausted": p.is_exhausted,
                "circuit_open": bool(p.circuit_open_until and p.circuit_open_until > now),
                "last_error": p.last_error,
            })

        return {
            "utc_timestamp": now.isoformat() + "Z",
            "providers": provider_list,
            "configured_daily_capacity": total_configured,
            "provider_approved_daily_capacity": total_approved if has_all_approved and providers else None,
            "remaining_daily_quota": total_remaining,
            "supports_10k_daily": bool(has_all_approved and total_approved >= 10000),
            "max_concurrent_mailers": config.MAX_CONCURRENT_MAILERS,
            "totals": agg,
        }
    finally:
        if own_db:
            session.close()


# ---------------------------------------------------------------------------
# Webhook Signature Verification
# ---------------------------------------------------------------------------
def verify_resend_webhook(raw_body: bytes, headers: dict, secret: str) -> bool:
    if not secret:
        return False
    svix_id = headers.get("svix-id", "")
    svix_ts = headers.get("svix-timestamp", "")
    svix_sig = headers.get("svix-signature", "")
    if not svix_id or not svix_ts or not svix_sig:
        return False
    try:
        ts_int = int(svix_ts)
        if abs(int(time.time()) - ts_int) > 300:
            return False
    except ValueError:
        return False

    secret_bytes = base64.b64decode(secret.split("_", 1)[1]) if secret.startswith("whsec_") else secret.encode("utf-8")
    signed_content = f"{svix_id}.{svix_ts}.".encode("utf-8") + raw_body
    expected_sig = base64.b64encode(hmac.new(secret_bytes, signed_content, hashlib.sha256).digest()).decode("ascii")
    for part in svix_sig.split(" "):
        if "," in part:
            _, sig_val = part.split(",", 1)
            if hmac.compare_digest(sig_val, expected_sig):
                return True
    return False


def verify_mailgun_webhook(timestamp: str, token: str, signature: str, signing_key: str) -> bool:
    if not signing_key or not timestamp or not token or not signature:
        return False
    expected = hmac.new(signing_key.encode("utf-8"), f"{timestamp}{token}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_brevo_webhook(headers: dict, secret: str) -> bool:
    if not secret:
        return False
    provided = headers.get("x-brevo-signature", "") or headers.get("x-sib-signature", "")
    return bool(provided and hmac.compare_digest(provided, secret))
