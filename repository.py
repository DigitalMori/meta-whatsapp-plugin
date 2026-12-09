"""Persistence of opt-ins and of the message outbox (no commits: the caller owns the transaction)."""

import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import decrypt_field, derive_cryptographic_key, encrypt_field, safe_compare
from app.core.utils import utc_now
from app.plugins.meta_whatsapp.models import MetaWhatsAppMessageORM, MetaWhatsAppOptinORM, MetaWhatsAppVerificationORM

PENDING, SENDING, ACCEPTED, DISCARDED = "pending", "sending", "accepted", "discarded"
DELIVERY_STATUSES = ("sent", "delivered", "read", "failed")
STATUSES = (PENDING, SENDING, ACCEPTED, *DELIVERY_STATUSES, DISCARDED)
_STATUS_RANK = {ACCEPTED: 0, "sent": 1, "delivered": 2, "read": 3, "failed": 4}
CLAIM_LEASE = timedelta(minutes=10)


def phone_lookup_hash(phone: str) -> str:
    """Keyed hash of a number: finds a customer from an inbound message without storing it in clear."""
    key = derive_cryptographic_key("meta-whatsapp-phone-lookup")
    return hmac.new(key, phone.encode("utf-8"), hashlib.sha256).hexdigest()


CODE_TTL = timedelta(minutes=10)
RESEND_COOLDOWN = timedelta(seconds=60)
MAX_CODE_ATTEMPTS = 5
MAX_CODES_PER_NUMBER_PER_HOUR = 3  # across customers: nobody can flood a third party's phone with codes


class VerificationThrottled(Exception):
    """Too many codes were requested (for this customer or for this number)."""


def code_digest(user_id: int, phone: str, code: str) -> str:
    """Keyed hash binding a code to one customer and one number."""
    key = derive_cryptographic_key("meta-whatsapp-otp")
    return hmac.new(key, f"{user_id}:{phone}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()


def _utc_naive(moment: datetime) -> datetime:
    """The database keeps naive UTC datetimes (SQLite returns them without tzinfo): compare like with like."""
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


class VerificationRepository:
    """One pending code per customer. No commits: the caller owns the transaction."""

    def __init__(self, session: Session):
        self._session = session

    def _row(self, user_id: int) -> Optional[MetaWhatsAppVerificationORM]:
        return self._session.query(MetaWhatsAppVerificationORM).filter_by(user_id=user_id).first()

    def start(self, user_id: int, phone: str, source: str, code: str, now: datetime) -> None:
        now = _utc_naive(now)
        row = self._row(user_id)
        if row is not None and now - row.sent_at < RESEND_COOLDOWN:
            raise VerificationThrottled("wait before asking for another code")
        number_hash = phone_lookup_hash(phone)
        sent_to_number = self._session.query(func.count(MetaWhatsAppVerificationORM.id)).filter(
            MetaWhatsAppVerificationORM.phone_hash == number_hash,
            MetaWhatsAppVerificationORM.user_id != user_id,
            MetaWhatsAppVerificationORM.sent_at >= now - timedelta(hours=1),
        ).scalar() or 0
        if sent_to_number >= MAX_CODES_PER_NUMBER_PER_HOUR:
            raise VerificationThrottled("too many codes for this number")
        if row is None:
            row = MetaWhatsAppVerificationORM(user_id=user_id)
            self._session.add(row)
        row.phone, row.phone_hash = encrypt_field(phone), number_hash
        row.code_digest, row.source, row.attempts = code_digest(user_id, phone, code), source[:30], 0
        row.sent_at, row.expires_at = now, now + CODE_TTL
        self._session.flush()

    def discard(self, user_id: int) -> None:
        self._session.query(MetaWhatsAppVerificationORM).filter_by(user_id=user_id).delete(synchronize_session=False)

    def confirm(self, user_id: int, code: str, now: datetime) -> Optional[Tuple[str, str]]:
        """``(phone, source)`` when ``code`` is the pending one; None otherwise. Every miss counts as an attempt."""
        now = _utc_naive(now)
        row = self._row(user_id)
        if row is None:
            return None
        if now >= row.expires_at or row.attempts >= MAX_CODE_ATTEMPTS:
            self._session.delete(row)
            return None
        phone = decrypt_field(row.phone) or ""
        if not phone or not safe_compare(code_digest(user_id, phone, code), row.code_digest):
            row.attempts += 1
            return None
        source = row.source
        self._session.delete(row)
        return phone, source


class OptinRepository:
    def __init__(self, session: Session):
        self._session = session

    def _row(self, user_id: int) -> Optional[MetaWhatsAppOptinORM]:
        return self._session.query(MetaWhatsAppOptinORM).filter_by(user_id=user_id).first()

    def active_phone(self, user_id: int) -> Optional[str]:
        row = self._row(user_id)
        if row is None or row.opted_out_at is not None:
            return None
        return decrypt_field(row.phone) or None

    def opt_in(self, user_id: int, phone: str, source: str, now: datetime) -> None:
        row = self._row(user_id)
        if row is None:
            row = MetaWhatsAppOptinORM(user_id=user_id)
            self._session.add(row)
        row.phone, row.phone_hash = encrypt_field(phone), phone_lookup_hash(phone)
        row.opted_in_at, row.opted_out_at, row.source = now, None, source[:30]
        self._session.flush()

    def opt_out(self, user_id: int, now: datetime) -> bool:
        row = self._row(user_id)
        if row is None or row.opted_out_at is not None:
            return False
        row.opted_out_at = now
        return True

    def opt_out_phone(self, phone: str, now: datetime) -> int:
        rows = self._session.query(MetaWhatsAppOptinORM).filter(
            MetaWhatsAppOptinORM.phone_hash == phone_lookup_hash(phone), MetaWhatsAppOptinORM.opted_out_at.is_(None)
        ).all()
        for row in rows:
            row.opted_out_at = now
        return len(rows)

    def active_count(self) -> int:
        return self._session.query(func.count(MetaWhatsAppOptinORM.id)).filter(MetaWhatsAppOptinORM.opted_out_at.is_(None)).scalar() or 0


class MessageRepository:
    def __init__(self, session: Session):
        self._session = session

    def enqueue(self, message_key: str, notification: str, phone: str, template: str, language: str,
                parameters: List[str], order_id: Optional[int], user_id: Optional[int]) -> bool:
        """Queue a message once per ``message_key`` (idempotent)."""
        if self._session.query(MetaWhatsAppMessageORM.id).filter_by(message_key=message_key).first():
            return False
        try:
            with self._session.begin_nested():
                self._session.add(MetaWhatsAppMessageORM(
                    message_key=message_key, notification=notification, order_id=order_id, user_id=user_id,
                    phone=encrypt_field(phone), template=template, language=language, parameters=parameters,
                    status=PENDING, attempts=0, next_attempt_at=utc_now(),
                ))
        except IntegrityError:
            return False
        return True

    def claim_due(self, now: datetime, limit: int) -> List[MetaWhatsAppMessageORM]:
        candidates = (
            self._session.query(MetaWhatsAppMessageORM.id)
            .filter(MetaWhatsAppMessageORM.status.in_((PENDING, SENDING)), MetaWhatsAppMessageORM.next_attempt_at <= now)
            .order_by(MetaWhatsAppMessageORM.next_attempt_at, MetaWhatsAppMessageORM.id)
            .limit(limit)
            .all()
        )
        claimed: List[MetaWhatsAppMessageORM] = []
        for (pk,) in candidates:
            taken = (
                self._session.query(MetaWhatsAppMessageORM)
                .filter(MetaWhatsAppMessageORM.id == pk, MetaWhatsAppMessageORM.status.in_((PENDING, SENDING)),
                        MetaWhatsAppMessageORM.next_attempt_at <= now)
                .update({"status": SENDING, "next_attempt_at": now + CLAIM_LEASE}, synchronize_session=False)
            )
            if taken:
                claimed.append(self._session.get(MetaWhatsAppMessageORM, pk, populate_existing=True))
        return claimed

    @staticmethod
    def phone_of(message: MetaWhatsAppMessageORM) -> str:
        return decrypt_field(message.phone) or ""

    def mark_accepted(self, message: MetaWhatsAppMessageORM, wa_message_id: str) -> None:
        message.status, message.wa_message_id, message.last_error = ACCEPTED, wa_message_id[:255] or None, None
        message.attempts = (message.attempts or 0) + 1

    def mark_retry(self, message: MetaWhatsAppMessageORM, error: str, next_attempt_at: datetime) -> None:
        message.status, message.next_attempt_at, message.last_error = PENDING, next_attempt_at, error[:500]
        message.attempts = (message.attempts or 0) + 1

    def mark_discarded(self, message: MetaWhatsAppMessageORM, error: str) -> None:
        message.status, message.last_error = DISCARDED, error[:500]
        message.attempts = (message.attempts or 0) + 1

    def record_delivery(self, wa_message_id: str, status: str, error: str = "") -> bool:
        """Webhook status; statuses only move forward (a late "sent" never overwrites "read")."""
        if status not in DELIVERY_STATUSES:
            return False
        message = self._session.query(MetaWhatsAppMessageORM).filter_by(wa_message_id=wa_message_id).first()
        if message is None:
            return False
        if _STATUS_RANK.get(status, -1) > _STATUS_RANK.get(message.status, -1):
            message.status = status
        if error:
            message.last_error = error[:500]
        return True

    def retry_now(self, pk: int, now: datetime) -> bool:
        return bool(
            self._session.query(MetaWhatsAppMessageORM)
            .filter(MetaWhatsAppMessageORM.id == pk, MetaWhatsAppMessageORM.status.in_((PENDING, DISCARDED)))
            .update({"status": PENDING, "next_attempt_at": now, "attempts": 0}, synchronize_session=False)
        )

    def recent(self, status: Optional[str] = None, limit: int = 50) -> List[MetaWhatsAppMessageORM]:
        query = self._session.query(MetaWhatsAppMessageORM)
        if status in STATUSES:
            query = query.filter(MetaWhatsAppMessageORM.status == status)
        return query.order_by(MetaWhatsAppMessageORM.id.desc()).limit(max(1, min(limit, 200))).all()

    def counts(self) -> Dict[str, int]:
        rows = self._session.query(MetaWhatsAppMessageORM.status, func.count()).group_by(MetaWhatsAppMessageORM.status).all()
        result = {status: 0 for status in STATUSES}
        result.update({status: int(count) for status, count in rows})
        return result


__all__ = ["OptinRepository", "MessageRepository", "VerificationRepository", "VerificationThrottled", "phone_lookup_hash", "STATUSES"]
