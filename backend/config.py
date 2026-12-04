import os

# Centralized Configuration & State
# GATEKEEPER_PASSWORD must be set as an env var in production (Render dashboard).
# Defaults to empty string — admin routes return 401 until the env var is configured.
GATEKEEPER_PASSWORD = os.getenv("GATEKEEPER_PASSWORD", "")

# Directory Constants (absolute paths relative to backend directory)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")

# Email Dispatch Configuration (SMTP / Transactional API / GAS Pool)
SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", 587))
SENDER_EMAIL = os.getenv("SENDER_EMAIL", "")
SENDER_PASS = os.getenv("SENDER_PASS", "")
SENDER_NAME = os.getenv("SENDER_NAME", "ISTE MBCET")
GAS_MAILER_URL = os.getenv("GAS_MAILER_URL", "")

# High-Volume (10k+/day) Transactional Email APIs & Multi-Account Pools
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "")
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "")
MAILGUN_API_KEY = os.getenv("MAILGUN_API_KEY", "")
MAILGUN_DOMAIN = os.getenv("MAILGUN_DOMAIN", "")
# Optional JSON list or comma-separated "email:pass" pairs for multi-account SMTP rotation
SMTP_ACCOUNTS = os.getenv("SMTP_ACCOUNTS", "")
SMTP_DAILY_LIMIT = int(os.getenv("SMTP_DAILY_LIMIT", "1800"))
GAS_DAILY_LIMIT = int(os.getenv("GAS_DAILY_LIMIT", "100"))

# Batch & Concurrency Tuning (supports 10,000+ certificates/day)
MAX_BATCH_RECORDS = int(os.getenv("MAX_BATCH_RECORDS", "10000"))
MAX_CONCURRENT_MAILERS = max(1, min(20, int(os.getenv("MAX_CONCURRENT_MAILERS", "5"))))
MAIL_DELAY_SECONDS = max(0.0, float(os.getenv("MAIL_DELAY_SECONDS", "0.1")))
DELETE_PDF_AFTER_SEND = os.getenv("DELETE_PDF_AFTER_SEND", "true").lower() == "true"

# Ensure required directories exist on boot
os.makedirs(TEMPLATES_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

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
