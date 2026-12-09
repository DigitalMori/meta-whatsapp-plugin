"""WhatsApp webhook: signature check and the parts the plugin uses (delivery statuses, opt-out replies)."""

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.core.security import safe_compare

# Replies that withdraw consent (WhatsApp Business policy: opting out must be easy).
OPT_OUT_KEYWORDS = frozenset({"stop", "annulla", "cancella", "disiscrivi", "unsubscribe", "arret", "arrêt", "baja"})
MAX_BODY_BYTES = 1_000_000


class WebhookSignatureError(ValueError):
    """The request was not signed by Meta with the app secret."""


def verify_signature(raw_body: bytes, header: Optional[str], app_secret: str) -> Dict[str, Any]:
    """Check ``X-Hub-Signature-256`` (``sha256=<hex HMAC of the raw body>``) and return the JSON body."""
    if not app_secret:
        raise WebhookSignatureError("app secret not configured")
    if not header or not header.startswith("sha256=") or len(raw_body) > MAX_BODY_BYTES:
        raise WebhookSignatureError("missing or malformed signature")
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not safe_compare(header[len("sha256="):].strip().lower(), expected):
        raise WebhookSignatureError("signature mismatch")
    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        raise WebhookSignatureError("body is not JSON") from exc
    if not isinstance(payload, dict):
        raise WebhookSignatureError("body is not an object")
    return payload


@dataclass(frozen=True)
class DeliveryStatus:
    wa_message_id: str
    status: str
    error: str = ""


@dataclass
class WebhookUpdate:
    statuses: List[DeliveryStatus] = field(default_factory=list)
    opt_out_phones: List[str] = field(default_factory=list)


def _error_text(entry: Dict[str, Any]) -> str:
    errors = entry.get("errors") or []
    if errors and isinstance(errors[0], dict):
        first = errors[0]
        return f"{first.get('code', '')} {first.get('title') or first.get('message') or ''}".strip()
    return ""


def parse_update(payload: Dict[str, Any]) -> WebhookUpdate:
    """Delivery statuses of our messages and the numbers that replied with an opt-out keyword."""
    update = WebhookUpdate()
    if payload.get("object") != "whatsapp_business_account":
        return update
    for entry in payload.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            value = (change or {}).get("value") or {}
            for status in value.get("statuses") or []:
                if isinstance(status, dict) and status.get("id") and status.get("status"):
                    update.statuses.append(DeliveryStatus(str(status["id"]), str(status["status"]), _error_text(status)))
            for message in value.get("messages") or []:
                if not isinstance(message, dict) or not message.get("from"):
                    continue
                text = ""
                if message.get("type") == "text":
                    text = str((message.get("text") or {}).get("body") or "")
                elif message.get("type") == "button":
                    text = str((message.get("button") or {}).get("text") or "")
                if text.strip().lower().strip(".!") in OPT_OUT_KEYWORDS:
                    update.opt_out_phones.append(str(message["from"]))
    return update
