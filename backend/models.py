from sqlalchemy import Column, Integer, String, DateTime
from database import Base
import datetime
import uuid

def generate_uuid():
    return str(uuid.uuid4())

class CertificateLog(Base):
    __tablename__ = "certificate_logs"

    id = Column(Integer, primary_key=True, index=True)
    cert_id = Column(String, unique=True, index=True, default=generate_uuid)
    cert_type = Column(String, default="Certificate of Participation")
    batch_id = Column(String, index=True, nullable=True)
    name = Column(String, index=True)
    email = Column(String)
    event = Column(String)
    tier = Column(String)
    date = Column(String)
    status = Column(String, default="PENDING", index=True)  # PENDING, SENT, GENERATED, FAILED, CANCELLED
    error_message = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)
