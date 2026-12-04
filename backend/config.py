import os

# Centralized Configuration & State
# GATEKEEPER_PASSWORD must be set as an env var in production (Render dashboard).
# Admin routes fail closed (503/401) until configured.
GATEKEEPER_PASSWORD = os.getenv("GATEKEEPER_PASSWORD", "")

# Directory Constants (absolute paths relative to backend directory)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")

# Ensure required directories exist on boot
os.makedirs(TEMPLATES_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# Email Provider & Deliverability Configuration
# ---------------------------------------------------------------------------
SENDER_NAME = os.getenv("SENDER_NAME", "ISTE MBCET")
SENDER_EMAIL = os.getenv("SENDER_EMAIL", "")
VERIFIED_SENDING_DOMAIN = os.getenv("VERIFIED_SENDING_DOMAIN", "")

# Explicit primary & optional secondary provider ('resend', 'brevo', 'mailgun', 'smtp', 'gas_legacy')
# If blank, auto-selected from configured transactional APIs -> SMTP -> legacy GAS (if enabled).
PRIMARY_MAIL_PROVIDER = os.getenv("PRIMARY_MAIL_PROVIDER", "").strip().lower()
SECONDARY_MAIL_PROVIDER = os.getenv("SECONDARY_MAIL_PROVIDER", "").strip().lower()
ALLOW_LEGACY_GAS = os.getenv("ALLOW_LEGACY_GAS", "false").lower() == "true"

# Resend
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "")
RESEND_WEBHOOK_SECRET = os.getenv("RESEND_WEBHOOK_SECRET", "")
RESEND_DAILY_LIMIT = int(os.getenv("RESEND_DAILY_LIMIT", "100"))
RESEND_APPROVED_DAILY_LIMIT = int(os.getenv("RESEND_APPROVED_DAILY_LIMIT", "0"))  # 0 = unverified/unknown
RESEND_RATE_LIMIT_PER_SEC = float(os.getenv("RESEND_RATE_LIMIT_PER_SEC", "2.0"))
RESEND_QUOTA_RESET_TYPE = os.getenv("RESEND_QUOTA_RESET_TYPE", "utc_midnight")

# Brevo
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "")
BREVO_WEBHOOK_SECRET = os.getenv("BREVO_WEBHOOK_SECRET", "")
BREVO_DAILY_LIMIT = int(os.getenv("BREVO_DAILY_LIMIT", "300"))
BREVO_APPROVED_DAILY_LIMIT = int(os.getenv("BREVO_APPROVED_DAILY_LIMIT", "0"))
BREVO_RATE_LIMIT_PER_SEC = float(os.getenv("BREVO_RATE_LIMIT_PER_SEC", "5.0"))
BREVO_QUOTA_RESET_TYPE = os.getenv("BREVO_QUOTA_RESET_TYPE", "utc_midnight")

# Mailgun
MAILGUN_API_KEY = os.getenv("MAILGUN_API_KEY", "")
MAILGUN_DOMAIN = os.getenv("MAILGUN_DOMAIN", "")
MAILGUN_WEBHOOK_SIGNING_KEY = os.getenv("MAILGUN_WEBHOOK_SIGNING_KEY", "")
MAILGUN_DAILY_LIMIT = int(os.getenv("MAILGUN_DAILY_LIMIT", "100"))
MAILGUN_APPROVED_DAILY_LIMIT = int(os.getenv("MAILGUN_APPROVED_DAILY_LIMIT", "0"))
MAILGUN_RATE_LIMIT_PER_SEC = float(os.getenv("MAILGUN_RATE_LIMIT_PER_SEC", "5.0"))
MAILGUN_QUOTA_RESET_TYPE = os.getenv("MAILGUN_QUOTA_RESET_TYPE", "rolling_24h")

# Direct SMTP (Single or Relay; do not abuse multiple personal Gmail accounts)
SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", 587))
SENDER_PASS = os.getenv("SENDER_PASS", "")
SMTP_ACCOUNTS = os.getenv("SMTP_ACCOUNTS", "")
SMTP_DAILY_LIMIT = int(os.getenv("SMTP_DAILY_LIMIT", "500"))
SMTP_APPROVED_DAILY_LIMIT = int(os.getenv("SMTP_APPROVED_DAILY_LIMIT", "0"))
SMTP_RATE_LIMIT_PER_SEC = float(os.getenv("SMTP_RATE_LIMIT_PER_SEC", "1.0"))
SMTP_QUOTA_RESET_TYPE = os.getenv("SMTP_QUOTA_RESET_TYPE", "rolling_24h")

# Legacy Google Apps Script Proxy (disabled unless explicitly enabled or set with ALLOW_LEGACY_GAS=true)
GAS_MAILER_URL = os.getenv("GAS_MAILER_URL", "")
GAS_DAILY_LIMIT = int(os.getenv("GAS_DAILY_LIMIT", "100"))

# ---------------------------------------------------------------------------
# Durable Batch & Worker Configuration
# ---------------------------------------------------------------------------
MAX_BATCH_RECORDS = int(os.getenv("MAX_BATCH_RECORDS", "10000"))
MAX_CONCURRENT_MAILERS = max(1, min(10, int(os.getenv("MAX_CONCURRENT_MAILERS", "3"))))
MAIL_DELAY_SECONDS = max(0.0, float(os.getenv("MAIL_DELAY_SECONDS", "0.05")))
MAX_ATTACHMENT_BYTES = int(os.getenv("MAX_ATTACHMENT_BYTES", str(10 * 1024 * 1024)))
DELETE_PDF_AFTER_SEND = os.getenv("DELETE_PDF_AFTER_SEND", "true").lower() == "true"

# Embedded worker runs inside API process for single-service dev/Render;
# set ENABLE_EMBEDDED_WORKER=false when running dedicated worker_runner.py.
ENABLE_EMBEDDED_WORKER = os.getenv("ENABLE_EMBEDDED_WORKER", "true").lower() == "true"
WORKER_POLL_INTERVAL = float(os.getenv("WORKER_POLL_INTERVAL", "2.0"))
WORKER_LEASE_SECONDS = int(os.getenv("WORKER_LEASE_SECONDS", "120"))
WORKER_CHUNK_SIZE = max(1, min(200, int(os.getenv("WORKER_CHUNK_SIZE", "25"))))
MAX_RETRY_ATTEMPTS = int(os.getenv("MAX_RETRY_ATTEMPTS", "3"))

# Certificate Stamping Coordinates (Percentages)
COORD_X = 0.50

CERT_COORDS = {
    "DEFAULT": {
        "name_y": 0.490,
        "event_y": 0.616,
        "date_y": 0.721,
        "prize_y": 0.561
    },
    "Certificate Of  Merit.png": {
        "name_y": 0.490,
        "event_y": 0.616,
        "date_y": 0.721,
        "prize_y": 0.561,
        "prize_x": 0.55
    },
    "CERT TEMPLATE.png": {
        "name_y": 0.499,
        "event_y": 0.608,
        "date_y": 0.693
    },
    "Certificate Of  Appreciation.png": {
        "name_y": 0.490,
        "event_y": 0.616,
        "date_y": 0.721
    },
    "Certificate Of  Recognition.png": {
        "name_y": 0.490,
        "event_y": 0.616,
        "date_y": 0.721
    },
    "Certificate Of  Volunteering.png": {
        "name_y": 0.490,
        "event_y": 0.616,
        "date_y": 0.721
    }
}
