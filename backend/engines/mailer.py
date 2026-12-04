import smtplib
import os
import re
import json
import time
import config
import logging
import base64
import threading
import datetime
import requests
from email.message import EmailMessage
from jinja2 import Environment, FileSystemLoader, select_autoescape

logger = logging.getLogger(__name__)
env = Environment(
    loader=FileSystemLoader(config.TEMPLATES_DIR),
    autoescape=select_autoescape(['html', 'xml'])
)

# Thread-safe daily state tracking (resets automatically at UTC midnight)
_STATE_LOCK = threading.Lock()
_EXHAUSTED_TODAY: dict[str, set[str]] = {}   # date_str -> set of exhausted provider/account keys
_DAILY_SENT_COUNTS: dict[str, dict[str, int]] = {}  # date_str -> {provider_key: count}

# Shared HTTP session for connection pooling (thread-safe for keep-alive)
_http_session = requests.Session()


def _today_key() -> str:
    return datetime.datetime.utcnow().strftime("%Y-%m-%d")


def _is_exhausted_today(key: str) -> bool:
    today = _today_key()
    with _STATE_LOCK:
        # Prune old days
        for d in list(_EXHAUSTED_TODAY.keys()):
            if d != today:
                _EXHAUSTED_TODAY.pop(d, None)
        return key in _EXHAUSTED_TODAY.get(today, set())


def _mark_exhausted_today(key: str):
    today = _today_key()
    with _STATE_LOCK:
        _EXHAUSTED_TODAY.setdefault(today, set()).add(key)


def _increment_sent_count(key: str):
    today = _today_key()
    with _STATE_LOCK:
        for d in list(_DAILY_SENT_COUNTS.keys()):
            if d != today:
                _DAILY_SENT_COUNTS.pop(d, None)
        day_map = _DAILY_SENT_COUNTS.setdefault(today, {})
        day_map[key] = day_map.get(key, 0) + 1


def _get_sent_count(key: str) -> int:
    today = _today_key()
    with _STATE_LOCK:
        return _DAILY_SENT_COUNTS.get(today, {}).get(key, 0)


def reset_exhausted_gas_urls():
    """Resets all daily exhausted caches (for manual recovery or tests)."""
    with _STATE_LOCK:
        _EXHAUSTED_TODAY.clear()


class SMTPConnectionManager:
    """
    Persistent, self-healing, thread-safe SMTP connection manager.
    Reuses an authenticated TLS connection across hundreds/thousands of emails
    and automatically reconnects if the socket drops or server times out.
    """
    def __init__(self, host=None, port=None, user=None, password=None, timeout=20, delay_between_sends=0.0, daily_limit=None):
        self.host = host or config.SMTP_SERVER
        self.port = int(port or config.SMTP_PORT)
        self.user = user or config.SENDER_EMAIL
        self.password = password or config.SENDER_PASS
        self.timeout = timeout
        self.delay_between_sends = delay_between_sends
        self.daily_limit = daily_limit if daily_limit is not None else config.SMTP_DAILY_LIMIT
        self.smtp = None
        self.is_connected = False
        self._lock = threading.Lock()

    @property
    def account_key(self) -> str:
        return f"smtp:{self.user}"

    def connect(self):
        """Establish TLS connection and authenticate with SMTP server."""
        if not self.user or not self.password:
            raise ValueError("Sender email and password/app password are not configured.")

        try:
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
            logger.info(f"Connected and authenticated to SMTP server {self.host}:{self.port} as {self.user}")
        except Exception as e:
            self.is_connected = False
            self.smtp = None
            raise e

    def send_message(self, msg: EmailMessage, retry_count=1) -> tuple[bool, str]:
        """Thread-safe send using active connection, reconnecting on disconnect."""
        with self._lock:
            for attempt in range(retry_count + 1):
                try:
                    if not self.is_connected or not self.smtp:
                        self.connect()

                    # Ensure From header matches the authenticated SMTP account
                    if self.user and "From" in msg:
                        msg.replace_header("From", f"{config.SENDER_NAME} <{self.user}>")

                    self.smtp.send_message(msg)
                    _increment_sent_count(self.account_key)

                    if self.delay_between_sends > 0:
                        time.sleep(self.delay_between_sends)

                    return True, "Success"

                except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, ConnectionResetError, BrokenPipeError, TimeoutError) as net_err:
                    logger.warning(f"SMTP connection lost ({type(net_err).__name__}) for {self.user}. Reconnecting ({attempt + 1}/{retry_count + 1})...")
                    self.is_connected = False
                    time.sleep(1.0)
                    try:
                        self.connect()
                    except Exception as reconnect_err:
                        if attempt == retry_count:
                            return False, f"SMTP Reconnection Failed: {reconnect_err}"

                except smtplib.SMTPRecipientsRefused as e:
                    logger.error(f"Recipient refused: {e}")
                    return False, f"Recipient Refused: {e}"

                except smtplib.SMTPAuthenticationError as e:
                    logger.error(f"SMTP Auth error for {self.user}: {e}")
                    self.is_connected = False
                    return False, f"SMTP Auth Error: {e}"

                except smtplib.SMTPResponseException as e:
                    err_code = e.smtp_code
                    err_msg = e.smtp_error.decode('utf-8', errors='ignore') if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
                    logger.error(f"SMTP Error {err_code} ({self.user}): {err_msg}")
                    if err_code == 421 and attempt < retry_count:
                        logger.warning(f"SMTP 421 temporary limit. Backing off 3s before retry {attempt + 2}...")
                        time.sleep(3.0)
                        try:
                            self.connect()
                            continue
                        except Exception:
                            pass
                    lower_err = err_msg.lower()
                    if "quota" in lower_err or "limit" in lower_err or err_code in (452, 550) and ("daily" in lower_err or "limit" in lower_err or "quota" in lower_err or err_code == 452):
                        _mark_exhausted_today(self.account_key)
                        return False, f"Daily Sending Limit / Quota Exceeded ({err_code}): {err_msg}"
                    return False, f"SMTP Error ({err_code}): {err_msg}"

                except Exception as e:
                    logger.error(f"Unexpected email error ({self.user}): {e}")
                    if attempt == retry_count:
                        return False, f"Email Dispatch Error: {type(e).__name__} - {e}"
                    time.sleep(1.0)

            return False, "Email sending failed after retries."

    def close(self):
        """Cleanly terminate the SMTP session."""
        with self._lock:
            if self.smtp:
                try:
                    self.smtp.quit()
                except Exception:
                    pass
                finally:
                    self.smtp = None
                    self.is_connected = False

    def __enter__(self):
        try:
            self.connect()
        except Exception as e:
            logger.warning(f"Pre-connect failed for {self.user}: {e}. Will attempt on first send.")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


def _parse_smtp_accounts() -> list[dict]:
    """
    Parse configured SMTP accounts from SMTP_ACCOUNTS (JSON or comma-separated email:pass)
    plus the primary SENDER_EMAIL/SENDER_PASS if set.
    """
    accounts = []
    seen_emails = set()

    if config.SENDER_EMAIL and config.SENDER_PASS:
        accounts.append({
            "email": config.SENDER_EMAIL.strip(),
            "pass": config.SENDER_PASS.strip(),
            "host": config.SMTP_SERVER,
            "port": config.SMTP_PORT,
            "daily_limit": config.SMTP_DAILY_LIMIT,
        })
        seen_emails.add(config.SENDER_EMAIL.strip().lower())

    raw = (config.SMTP_ACCOUNTS or "").strip()
    if raw:
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                for item in parsed:
                    email = str(item.get("email", "")).strip()
                    pwd = str(item.get("pass", item.get("password", ""))).strip()
                    if email and pwd and email.lower() not in seen_emails:
                        accounts.append({
                            "email": email,
                            "pass": pwd,
                            "host": item.get("host", config.SMTP_SERVER),
                            "port": int(item.get("port", config.SMTP_PORT)),
                            "daily_limit": int(item.get("daily_limit", config.SMTP_DAILY_LIMIT)),
                        })
                        seen_emails.add(email.lower())
            except Exception as e:
                logger.error(f"Failed to parse SMTP_ACCOUNTS JSON: {e}")
        else:
            for pair in raw.split(","):
                pair = pair.strip()
                if ":" in pair:
                    email, pwd = pair.split(":", 1)
                    email = email.strip()
                    pwd = pwd.strip()
                    if email and pwd and email.lower() not in seen_emails:
                        accounts.append({
                            "email": email,
                            "pass": pwd,
                            "host": config.SMTP_SERVER,
                            "port": config.SMTP_PORT,
                            "daily_limit": config.SMTP_DAILY_LIMIT,
                        })
                        seen_emails.add(email.lower())

    return accounts


class SMTPPoolManager:
    """
    Manages a pool of SMTPConnectionManagers for 10,000+/day multi-account rotation
    and automatic failover when any single account hits its daily sending limit.
    """
    def __init__(self, delay_between_sends=0.0):
        self.managers: list[SMTPConnectionManager] = [
            SMTPConnectionManager(
                host=acc["host"],
                port=acc["port"],
                user=acc["email"],
                password=acc["pass"],
                delay_between_sends=delay_between_sends,
                daily_limit=acc["daily_limit"],
            )
            for acc in _parse_smtp_accounts()
        ]
        self._rr_lock = threading.Lock()
        self._rr_index = 0

    def has_accounts(self) -> bool:
        return len(self.managers) > 0

    def connect_all(self):
        for mgr in self.managers:
            try:
                mgr.connect()
            except Exception as e:
                logger.warning(f"Pool pre-connect warning for {mgr.user}: {e}")

    def _next_available_managers(self) -> list[SMTPConnectionManager]:
        """Return non-exhausted managers in round-robin order."""
        if not self.managers:
            return []
        with self._rr_lock:
            start = self._rr_index % len(self.managers)
            self._rr_index += 1
        ordered = self.managers[start:] + self.managers[:start]
        return [
            m for m in ordered
            if not _is_exhausted_today(m.account_key) and _get_sent_count(m.account_key) < m.daily_limit
        ]

    def send_message(self, msg: EmailMessage) -> tuple[bool, str]:
        candidates = self._next_available_managers()
        if not candidates:
            return False, "Daily Sending Limit / Quota Exceeded: All configured SMTP accounts have reached their daily limit."

        last_err = "SMTP dispatch failed."
        for mgr in candidates:
            ok, err = mgr.send_message(msg)
            if ok:
                return True, "Success"
            last_err = err
            # If recipient refused, don't retry on other accounts
            if "recipient refused" in err.lower():
                return False, err
            # Otherwise (quota, auth, connection), try the next account in pool
        return False, last_err

    def close(self):
        for mgr in self.managers:
            mgr.close()


def _send_via_resend(to_email: str, subject: str, html_body: str, pdf_data: bytes, attachment_filename: str) -> tuple[bool, str]:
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
    resp = _http_session.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {config.RESEND_API_KEY}", "Content-Type": "application/json"},
        json=payload,
        timeout=30,
    )
    if resp.status_code in (200, 201):
        _increment_sent_count("api:resend")
        return True, "Success"
    err = resp.text[:250]
    if resp.status_code == 429 or "quota" in err.lower() or "limit" in err.lower():
        if "daily" in err.lower() or "quota" in err.lower():
            _mark_exhausted_today("api:resend")
        return False, f"Resend rate/quota limit ({resp.status_code}): {err}"
    return False, f"Resend API Error ({resp.status_code}): {err}"


def _send_via_brevo(to_email: str, name: str, subject: str, html_body: str, pdf_data: bytes, attachment_filename: str) -> tuple[bool, str]:
    if not config.SENDER_EMAIL:
        return False, "Brevo requires SENDER_EMAIL to be configured as the verified sender."
    payload = {
        "sender": {"name": config.SENDER_NAME, "email": config.SENDER_EMAIL},
        "to": [{"email": to_email, "name": name}],
        "subject": subject,
        "htmlContent": html_body,
        "attachment": [
            {
                "name": attachment_filename,
                "content": base64.b64encode(pdf_data).decode("utf-8"),
            }
        ],
    }
    resp = _http_session.post(
        "https://api.brevo.com/v3/smtp/email",
        headers={"api-key": config.BREVO_API_KEY, "Content-Type": "application/json"},
        json=payload,
        timeout=30,
    )
    if resp.status_code in (200, 201, 202):
        _increment_sent_count("api:brevo")
        return True, "Success"
    err = resp.text[:250]
    if resp.status_code in (402, 429) or "credit" in err.lower() or "quota" in err.lower():
        _mark_exhausted_today("api:brevo")
        return False, f"Brevo quota exceeded ({resp.status_code}): {err}"
    return False, f"Brevo API Error ({resp.status_code}): {err}"


def _send_via_mailgun(to_email: str, subject: str, html_body: str, pdf_data: bytes, attachment_filename: str) -> tuple[bool, str]:
    from_addr = config.SENDER_EMAIL or f"noreply@{config.MAILGUN_DOMAIN}"
    resp = _http_session.post(
        f"https://api.mailgun.net/v3/{config.MAILGUN_DOMAIN}/messages",
        auth=("api", config.MAILGUN_API_KEY),
        data={
            "from": f"{config.SENDER_NAME} <{from_addr}>",
            "to": [to_email],
            "subject": subject,
            "html": html_body,
        },
        files=[("attachment", (attachment_filename, pdf_data, "application/pdf"))],
        timeout=30,
    )
    if resp.status_code == 200:
        _increment_sent_count("api:mailgun")
        return True, "Success"
    err = resp.text[:250]
    if resp.status_code == 429 or "limit" in err.lower():
        return False, f"Mailgun limit ({resp.status_code}): {err}"
    return False, f"Mailgun API Error ({resp.status_code}): {err}"


def get_mail_capacity_status() -> dict:
    """Returns configured mail providers, today's sent counts, and estimated daily capacity."""
    smtp_accounts = _parse_smtp_accounts()
    gas_urls = [u.strip() for u in (config.GAS_MAILER_URL or "").split(",") if u.strip()]

    providers = []
    total_daily_capacity = 0

    if config.RESEND_API_KEY:
        providers.append({
            "provider": "resend",
            "sent_today": _get_sent_count("api:resend"),
            "exhausted": _is_exhausted_today("api:resend"),
            "estimated_daily_limit": "50,000+ (plan-dependent)",
        })
        total_daily_capacity += 50000

    if config.BREVO_API_KEY:
        providers.append({
            "provider": "brevo",
            "sent_today": _get_sent_count("api:brevo"),
            "exhausted": _is_exhausted_today("api:brevo"),
            "estimated_daily_limit": "10,000+ (plan-dependent)",
        })
        total_daily_capacity += 10000

    if config.MAILGUN_API_KEY and config.MAILGUN_DOMAIN:
        providers.append({
            "provider": "mailgun",
            "sent_today": _get_sent_count("api:mailgun"),
            "exhausted": _is_exhausted_today("api:mailgun"),
            "estimated_daily_limit": "10,000+ (plan-dependent)",
        })
        total_daily_capacity += 10000

    for acc in smtp_accounts:
        key = f"smtp:{acc['email']}"
        providers.append({
            "provider": "smtp",
            "account": acc["email"],
            "host": acc["host"],
            "sent_today": _get_sent_count(key),
            "daily_limit": acc["daily_limit"],
            "exhausted": _is_exhausted_today(key),
        })
        total_daily_capacity += acc["daily_limit"]

    for idx, u in enumerate(gas_urls, 1):
        key = f"gas:{u}"
        providers.append({
            "provider": "gas",
            "account": f"gas_proxy_{idx}",
            "sent_today": _get_sent_count(key),
            "daily_limit": config.GAS_DAILY_LIMIT,
            "exhausted": _is_exhausted_today(key),
        })
        total_daily_capacity += config.GAS_DAILY_LIMIT

    return {
        "utc_date": _today_key(),
        "providers": providers,
        "estimated_daily_capacity": total_daily_capacity,
        "supports_10k_daily": total_daily_capacity >= 10000,
        "max_concurrent_mailers": config.MAX_CONCURRENT_MAILERS,
    }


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
) -> tuple[bool, str]:
    """
    Sends certificate PDF to recipient with 10k+/day multi-provider resilience:
      1. High-volume Transactional Email APIs (Resend, Brevo, Mailgun) if configured.
      2. Google Apps Script Proxy Pool (comma-separated GAS_MAILER_URLs) with daily reset.
      3. Multi-account Direct SMTP Pool (SENDER_EMAIL + SMTP_ACCOUNTS) with automatic rotation & failover.
    """
    try:
        if cert_type == "CERT_Template":
            cert_type = "Certificate of Participation"

        # Sanitize text inputs & prevent CRLF header injection
        clean_name = re.sub(r'[\r\n\t]+', ' ', name or '').strip().title()
        clean_event = re.sub(r'[\r\n\t]+', ' ', event or 'Event').strip()
        safe_name_str = re.sub(r'[^a-zA-Z0-9_\-]', '_', clean_name)[:35].strip('_') or "Certificate"
        attachment_filename = f"{safe_name_str}_Certificate.pdf"

        subject = re.sub(r'[\r\n\t]+', ' ', f"Your {cert_type} - {clean_event}").strip() or "Your Certificate"

        # Load and render template (autoescaped)
        template = env.get_template('email_template.html')
        html_body = template.render(name=clean_name, event=clean_event, tier=tier, cert_id=cert_id, cert_type=cert_type)

        # Read PDF from memory or disk
        if pdf_bytes is not None:
            pdf_data = pdf_bytes
        else:
            if not pdf_path or not os.path.exists(pdf_path):
                logger.error(f"PDF missing at {pdf_path}")
                return False, "PDF generation failed or file is missing."
            with open(pdf_path, 'rb') as f:
                pdf_data = f.read()

        last_err = None

        # Route 1: High-volume Transactional Email APIs (10k+/day native)
        if config.RESEND_API_KEY and not _is_exhausted_today("api:resend"):
            try:
                ok, err = _send_via_resend(to_email, subject, html_body, pdf_data, attachment_filename)
                if ok:
                    return True, "Success"
                last_err = err
                logger.warning(f"Resend dispatch failed: {err}")
            except Exception as e:
                last_err = f"Resend request error: {e}"
                logger.warning(last_err)

        if config.BREVO_API_KEY and not _is_exhausted_today("api:brevo"):
            try:
                ok, err = _send_via_brevo(to_email, clean_name, subject, html_body, pdf_data, attachment_filename)
                if ok:
                    return True, "Success"
                last_err = err
                logger.warning(f"Brevo dispatch failed: {err}")
            except Exception as e:
                last_err = f"Brevo request error: {e}"
                logger.warning(last_err)

        if config.MAILGUN_API_KEY and config.MAILGUN_DOMAIN and not _is_exhausted_today("api:mailgun"):
            try:
                ok, err = _send_via_mailgun(to_email, subject, html_body, pdf_data, attachment_filename)
                if ok:
                    return True, "Success"
                last_err = err
                logger.warning(f"Mailgun dispatch failed: {err}")
            except Exception as e:
                last_err = f"Mailgun request error: {e}"
                logger.warning(last_err)

        # Route 2: Google Apps Script Proxy Pool (if configured)
        if config.GAS_MAILER_URL:
            all_gas_urls = [u.strip() for u in config.GAS_MAILER_URL.split(",") if u.strip()]
            active_gas_urls = [u for u in all_gas_urls if not _is_exhausted_today(f"gas:{u}")]

            if active_gas_urls:
                encoded_pdf = base64.b64encode(pdf_data).decode('utf-8')
                payload = {
                    "to": to_email,
                    "subject": subject,
                    "html": html_body,
                    "attachment_base64": encoded_pdf,
                    "filename": attachment_filename
                }

                for gas_url in active_gas_urls:
                    try:
                        resp = _http_session.post(gas_url, json=payload, timeout=30)
                        try:
                            resp_json = resp.json()
                            if resp.status_code == 200 and resp_json.get('success'):
                                _increment_sent_count(f"gas:{gas_url}")
                                return True, "Success"
                            else:
                                err_detail = resp_json.get('error', resp.text)
                                last_err = err_detail
                                logger.warning(f"GAS Proxy Error from {gas_url[:35]}...: {err_detail}")

                                if any(k in str(err_detail).lower() for k in [
                                    "too many times for one day",
                                    "service invoked too many times",
                                    "quota",
                                    "limit exceeded"
                                ]):
                                    time.sleep(2.0)
                                    try:
                                        retry_resp = _http_session.post(gas_url, json=payload, timeout=30)
                                        retry_json = retry_resp.json()
                                        if retry_resp.status_code == 200 and retry_json.get('success'):
                                            _increment_sent_count(f"gas:{gas_url}")
                                            return True, "Success"
                                    except Exception:
                                        pass
                                    _mark_exhausted_today(f"gas:{gas_url}")
                                    continue
                                else:
                                    # Try next GAS URL instead of breaking out of pool
                                    continue
                        except ValueError:
                            if "Access Denied" in resp.text or "accounts.google.com" in resp.text:
                                last_err = "Google Apps Script Error: Access Denied. Ensure Web App is deployed with 'Who has access: Anyone'."
                            else:
                                snippet = resp.text.strip()[:160].replace('\n', ' ')
                                last_err = f"Google Apps Script Error (non-JSON): {snippet}"
                            logger.error(last_err)
                    except requests.Timeout:
                        last_err = "Google Apps Script timed out after 30 seconds."
                        logger.warning(last_err)
                    except Exception as gas_err:
                        last_err = f"GAS Proxy Request Failed: {gas_err}"
                        logger.warning(last_err)
            else:
                last_err = "All configured Google Apps Script Web App accounts have exhausted their daily quota."

        # Route 3: Direct SMTP Pool (primary if no API/GAS, or automatic fallback)
        smtp_accounts = _parse_smtp_accounts()
        if smtp_manager is not None or smtp_accounts:
            msg = EmailMessage()
            msg['Subject'] = subject
            primary_from = smtp_accounts[0]["email"] if smtp_accounts else config.SENDER_EMAIL
            msg['From'] = f"{config.SENDER_NAME} <{primary_from}>"
            msg['To'] = to_email
            msg.set_content("Please enable HTML to view this email.")
            msg.add_alternative(html_body, subtype='html')
            msg.add_attachment(pdf_data, maintype='application', subtype='pdf', filename=attachment_filename)

            if smtp_manager is not None:
                return smtp_manager.send_message(msg)

            with SMTPConnectionManager(timeout=20, delay_between_sends=0) as manager:
                return manager.send_message(msg)

        if last_err:
            if "too many times for one day" in str(last_err).lower() or "quota" in str(last_err).lower():
                return False, (
                    f"Daily email quota exceeded: {last_err}. "
                    "To send 10,000+/day, configure RESEND_API_KEY, BREVO_API_KEY, MAILGUN_API_KEY, "
                    "or multiple SMTP_ACCOUNTS / high-limit SMTP relay."
                )
            return False, f"Email Proxy Error: {last_err}"

        return False, "No email provider configured. Set RESEND_API_KEY, BREVO_API_KEY, SENDER_EMAIL/SENDER_PASS, or GAS_MAILER_URL."

    except Exception as e:
        logger.error(f"Unexpected error in send_certificate_email for {to_email}: {e}")
        return False, f"Unexpected Mail Error: {type(e).__name__} - {e}"
