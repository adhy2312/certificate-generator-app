import os
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, declarative_base

# Use environment variable for the database URL, fallback to local sqlite for dev if missing
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./certops.db")

# Render/Supabase sometimes provide postgres:// but SQLAlchemy requires postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

IS_SQLITE = DATABASE_URL.startswith("sqlite")
connect_args = {"check_same_thread": False} if IS_SQLITE else {}

engine_kwargs = {
    "connect_args": connect_args,
    "pool_pre_ping": True,
    "pool_recycle": 300,
}
if not IS_SQLITE:
    engine_kwargs["pool_size"] = int(os.getenv("DB_POOL_SIZE", "10"))
    engine_kwargs["max_overflow"] = int(os.getenv("DB_MAX_OVERFLOW", "10"))

engine = create_engine(DATABASE_URL, **engine_kwargs)

if IS_SQLITE:
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA busy_timeout=15000;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """Safely creates missing tables and adds new non-destructive columns to existing tables."""
    import models  # noqa: F401 - register all ORM models on Base.metadata
    Base.metadata.create_all(bind=engine)

    # Non-destructive column additions for existing certificate_logs tables
    new_columns = [
        ("cert_type", "VARCHAR DEFAULT 'Certificate of Participation'"),
        ("error_message", "VARCHAR"),
        ("updated_at", "TIMESTAMP"),
        ("idempotency_key", "VARCHAR"),
        ("provider_name", "VARCHAR"),
        ("provider_message_id", "VARCHAR"),
        ("attempt_count", "INTEGER DEFAULT 0"),
        ("next_retry_at", "TIMESTAMP"),
        ("locked_by", "VARCHAR"),
        ("locked_at", "TIMESTAMP"),
        ("last_error_code", "VARCHAR"),
    ]
    with engine.begin() as conn:
        for col, col_type in new_columns:
            try:
                conn.execute(text(f"ALTER TABLE certificate_logs ADD COLUMN {col} {col_type}"))
            except Exception:
                pass

        # Safe index creations (idempotent)
        for idx_sql in [
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_certificate_logs_idempotency_key ON certificate_logs (idempotency_key)",
            "CREATE INDEX IF NOT EXISTS ix_certificate_logs_provider_message_id ON certificate_logs (provider_message_id)",
            "CREATE INDEX IF NOT EXISTS ix_certificate_logs_locked_by ON certificate_logs (locked_by)",
            "CREATE INDEX IF NOT EXISTS ix_cert_batch_status ON certificate_logs (batch_id, status)",
            "CREATE INDEX IF NOT EXISTS ix_cert_status_retry ON certificate_logs (status, next_retry_at)",
        ]:
            try:
                conn.execute(text(idx_sql))
            except Exception:
                pass


# Run database table & non-destructive column migration check on load
init_db()
