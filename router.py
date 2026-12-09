"""HTTP adapter of the Meta WhatsApp plugin, mounted under /api/v1/plugins/meta_whatsapp."""

import logging
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.permissions import require_permission
from app.core.rate_limit import InMemoryRateLimiter
from app.core.security import safe_compare
from app.core.utils import utc_now
from app.db.session import get_db
from app.repositories.settings import SettingsRepository
from app.routes.web_common import get_optional_storefront_user
from app.schemas.user import UserInternal
from app.plugins.meta_whatsapp import runtime
from app.plugins.meta_whatsapp.cloud_client import WhatsAppApiError, WhatsAppCloudClient
from app.plugins.meta_whatsapp.config import MetaWhatsAppConfig
from app.plugins.meta_whatsapp.core_adapter import public_base_url, store_config
from app.plugins.meta_whatsapp.phone import mask_phone, normalize_phone
from app.plugins.meta_whatsapp.repository import (
    MessageRepository, OptinRepository, VerificationRepository, VerificationThrottled,
)
from app.plugins.meta_whatsapp.webhook import WebhookSignatureError, parse_update, verify_signature

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1/plugins/meta_whatsapp"
MANAGE_PERMISSION = "meta_whatsapp:manage"
TEST_TEMPLATE, TEST_LANGUAGE = "hello_world", "en_US"  # sample template every WhatsApp Business account has

# A code is a WhatsApp message to a number the customer typed: keep the volume per client low, and the guesses too.
optin_start_limiter = InMemoryRateLimiter(requests_limit=5, window_seconds=3600, name="meta_whatsapp_optin_start")
optin_verify_limiter = InMemoryRateLimiter(requests_limit=10, window_seconds=600, name="meta_whatsapp_optin_verify")

router = APIRouter(prefix="/meta_whatsapp", tags=["Plugin: Meta WhatsApp"])


def get_whatsapp_config(db: Session = Depends(get_db)) -> MetaWhatsAppConfig:
    return store_config(SettingsRepository(db).get_settings(1))


def get_whatsapp_client(config: MetaWhatsAppConfig = Depends(get_whatsapp_config)) -> WhatsAppCloudClient:
    return WhatsAppCloudClient(config)


def require_customer(user: Optional[UserInternal] = Depends(get_optional_storefront_user)) -> UserInternal:
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign in to manage WhatsApp updates.")
    return user


def webhook_url() -> str:
    return f"{public_base_url()}{API_PREFIX}/webhook"


def _iso_utc(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat() + "Z"


# ---------- customer consent ----------

class OptinRequest(BaseModel):
    phone: str = Field(..., min_length=4, max_length=32)
    source: str = Field("checkout", pattern="^(checkout|profile)$")


@router.get("/optin")
def optin_status(
    user: Optional[UserInternal] = Depends(get_optional_storefront_user),
    config: MetaWhatsAppConfig = Depends(get_whatsapp_config),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Whether the checkbox/switch is offered and the signed-in customer's current choice."""
    phone = OptinRepository(db).active_phone(user.id) if user is not None else None
    return {"offered": config.optin_offered, "opted_in": bool(phone), "phone": mask_phone(phone)}


@router.post("/optin", dependencies=[Depends(optin_start_limiter)])
def opt_in(
    payload: OptinRequest,
    user: UserInternal = Depends(require_customer),
    config: MetaWhatsAppConfig = Depends(get_whatsapp_config),
    client: WhatsAppCloudClient = Depends(get_whatsapp_client),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Step 1: send a one-time code to the number. Consent is recorded only when the code comes back (step 2)."""
    if not config.optin_offered:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="WhatsApp updates are not available.")
    phone = normalize_phone(payload.phone, config.default_country_code)
    if phone is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Enter a valid mobile number, e.g. +39 333 1234567.")
    optins, verifications = OptinRepository(db), VerificationRepository(db)
    if optins.active_phone(user.id) == phone:
        return {"opted_in": True, "phone": mask_phone(phone)}  # already verified: no new code
    code = f"{secrets.randbelow(10 ** 6):06d}"
    try:
        verifications.start(user.id, phone, payload.source, code, utc_now())
    except VerificationThrottled:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many codes requested. Try again later.")
    db.commit()
    try:
        client.send_template(phone, config.verification_template, config.language, [code])
    except WhatsAppApiError as exc:
        logger.warning("WhatsApp verification code not sent to %s: %s", mask_phone(phone), exc)
        verifications.discard(user.id)
        db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Could not send the verification code.")
    return {"verification_required": True, "phone": mask_phone(phone)}


class OptinVerifyRequest(BaseModel):
    code: str = Field(..., pattern=r"^\d{6}$")


@router.post("/optin/verify", dependencies=[Depends(optin_verify_limiter)])
def verify_optin(
    payload: OptinVerifyRequest,
    user: UserInternal = Depends(require_customer),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Step 2: the code received on WhatsApp proves the number is the customer's; only now consent is recorded."""
    now = utc_now()
    confirmed = VerificationRepository(db).confirm(user.id, payload.code, now)
    if confirmed is None:
        db.commit()  # the failed attempt (or the expiry) is kept
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="The code is not valid or has expired.")
    phone, source = confirmed
    OptinRepository(db).opt_in(user.id, phone, source, now)
    db.commit()
    return {"opted_in": True, "phone": mask_phone(phone)}


@router.delete("/optin")
def opt_out(user: UserInternal = Depends(require_customer), db: Session = Depends(get_db)) -> Dict[str, bool]:
    OptinRepository(db).opt_out(user.id, utc_now())
    VerificationRepository(db).discard(user.id)
    db.commit()
    return {"opted_in": False}


# ---------- webhook (server to server, no session cookies) ----------

@router.get("/webhook", response_class=PlainTextResponse)
def verify_webhook(
    mode: Optional[str] = Query(None, alias="hub.mode", max_length=20),
    token: Optional[str] = Query(None, alias="hub.verify_token", max_length=256),
    challenge: Optional[str] = Query(None, alias="hub.challenge", max_length=256),
    config: MetaWhatsAppConfig = Depends(get_whatsapp_config),
) -> str:
    """Subscription handshake: echo the challenge only for our verify token."""
    if mode != "subscribe" or not safe_compare(token, config.verify_token):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Verification failed.")
    if not challenge or not challenge.isdigit():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid challenge.")
    return challenge


@router.post("/webhook")
async def receive_webhook(request: Request, config: MetaWhatsAppConfig = Depends(get_whatsapp_config), db: Session = Depends(get_db)) -> Dict[str, bool]:
    raw = await request.body()
    try:
        payload = verify_signature(raw, request.headers.get("x-hub-signature-256"), config.app_secret)
    except WebhookSignatureError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid signature.") from exc
    update = parse_update(payload)
    messages, optins, now = MessageRepository(db), OptinRepository(db), utc_now()
    for delivery in update.statuses:
        messages.record_delivery(delivery.wa_message_id, delivery.status, delivery.error)
    for phone in update.opt_out_phones:
        if optins.opt_out_phone(phone, now):
            logger.info("WhatsApp opt-out received from %s", mask_phone(phone))
    db.commit()
    return {"ok": True}


# ---------- backoffice ----------

def _message_view(message: Any) -> Dict[str, Any]:
    return {
        "id": message.id,
        "notification": message.notification,
        "order_id": message.order_id,
        "phone": mask_phone(MessageRepository.phone_of(message)),
        "template": message.template,
        "status": message.status,
        "attempts": message.attempts,
        "last_error": message.last_error,
        "created_at": _iso_utc(message.created_at),
    }


@router.get("/admin/summary", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_summary(
    status_filter: Optional[str] = Query(None, alias="status", max_length=20),
    config: MetaWhatsAppConfig = Depends(get_whatsapp_config),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    messages = MessageRepository(db)
    return {
        "sending_ready": config.sending_ready,
        "webhook_ready": config.webhook_ready,
        "webhook_url": webhook_url(),
        "templates": config.templates,
        "optins": OptinRepository(db).active_count(),
        "counts": messages.counts(),
        "messages": [_message_view(m) for m in messages.recent(status=status_filter)],
    }


@router.post("/admin/messages/{pk}/retry", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_retry(pk: int, db: Session = Depends(get_db)) -> Dict[str, bool]:
    if not MessageRepository(db).retry_now(pk, utc_now()):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No pending or discarded message with this id.")
    db.commit()
    runtime.request_delivery()
    return {"queued": True}


@router.post("/admin/flush", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_flush() -> Dict[str, int]:
    stats = runtime.dispatcher().flush()
    if stats is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Set the phone number ID and the access token first.")
    return {"sent": stats.sent, "retried": stats.retried, "discarded": stats.discarded}


class TestMessageRequest(BaseModel):
    phone: str = Field(..., min_length=4, max_length=32)


@router.post("/admin/test-message", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_test_message(
    payload: TestMessageRequest,
    config: MetaWhatsAppConfig = Depends(get_whatsapp_config),
    client: WhatsAppCloudClient = Depends(get_whatsapp_client),
) -> Dict[str, str]:
    """Send Meta's sample "hello_world" template to a number of the staff, to check the connection."""
    if not config.sending_ready:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Set the phone number ID and the access token first.")
    phone = normalize_phone(payload.phone, config.default_country_code)
    if phone is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Enter a valid mobile number.")
    try:
        wa_id = client.send_template(phone, TEST_TEMPLATE, TEST_LANGUAGE, [])
    except WhatsAppApiError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"WhatsApp refused the message: {exc}") from exc
    return {"message_id": wa_id}
