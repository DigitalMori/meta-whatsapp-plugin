"""Plugin tables (created by the plugin synchronizer, never part of the core models)."""

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String, Text

from app.core.utils import utc_now
from app.db.base import Base


class MetaWhatsAppOptinORM(Base):
    """A customer's consent to receive order updates on WhatsApp, for one phone number."""

    __tablename__ = "meta_whatsapp_optins"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    phone = Column(Text, nullable=False)  # encrypted PII (international digits)
    phone_hash = Column(String(64), nullable=False, index=True)  # to find the customer of an inbound "STOP"
    opted_in_at = Column(DateTime, nullable=False, default=utc_now)
    opted_out_at = Column(DateTime, nullable=True)  # set: consent withdrawn
    source = Column(String(30), nullable=False, default="checkout")


class MetaWhatsAppMessageORM(Base):
    """Outbox of template messages, then their delivery status as reported by the webhook."""

    __tablename__ = "meta_whatsapp_messages"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    message_key = Column(String(100), unique=True, nullable=False, index=True)  # e.g. order-12-order_shipped
    notification = Column(String(30), nullable=False)
    order_id = Column(Integer, nullable=True, index=True)
    user_id = Column(Integer, nullable=True, index=True)
    phone = Column(Text, nullable=False)  # encrypted PII
    template = Column(String(512), nullable=False)
    language = Column(String(10), nullable=False)
    parameters = Column(JSON, nullable=False)
    # pending, sending, accepted (by Meta), sent, delivered, read, failed (reported by the webhook), discarded
    status = Column(String(20), nullable=False, default="pending", index=True)
    wa_message_id = Column(String(255), nullable=True, unique=True, index=True)
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, default=utc_now, index=True)
    last_error = Column(String(500), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)


class MetaWhatsAppVerificationORM(Base):
    """A one-time code sent to a number, until the customer types it back (then the opt-in is recorded)."""

    __tablename__ = "meta_whatsapp_verifications"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    phone = Column(Text, nullable=False)  # encrypted PII (international digits)
    phone_hash = Column(String(64), nullable=False, index=True)  # throttles codes sent to the same number
    code_digest = Column(String(64), nullable=False)  # keyed hash: the code itself is never stored
    source = Column(String(30), nullable=False, default="checkout")
    attempts = Column(Integer, nullable=False, default=0)
    sent_at = Column(DateTime, nullable=False, default=utc_now)
    expires_at = Column(DateTime, nullable=False)
