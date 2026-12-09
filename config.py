"""Plugin configuration read from the store ``extra_settings`` (SRP: parsing only, no I/O)."""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping

from app.core.security import decrypt_field

PHONE_NUMBER_ID_KEY = "meta_whatsapp_phone_number_id"
ACCESS_TOKEN_KEY = "meta_whatsapp_access_token"  # "access_token" / "secret" in the keys: stored encrypted, masked
APP_SECRET_KEY = "meta_whatsapp_app_secret"
VERIFY_TOKEN_KEY = "meta_whatsapp_webhook_secret"
COUNTRY_CODE_KEY = "meta_whatsapp_default_country_code"
LANGUAGE_KEY = "meta_whatsapp_template_language"
GRAPH_VERSION_KEY = "meta_whatsapp_graph_version"
# Approved template that carries the one-time code ({{1}}) sent to prove the customer owns the number.
VERIFICATION_TEMPLATE_KEY = "meta_whatsapp_template_verification"

# Notification -> setting holding the name of its approved template (empty: notification off).
ORDER_RECEIVED = "order_received"
PAYMENT_CONFIRMED = "payment_confirmed"
ORDER_SHIPPED = "order_shipped"
ORDER_CANCELLED = "order_cancelled"
TEMPLATE_KEYS = {
    ORDER_RECEIVED: "meta_whatsapp_template_order_received",
    PAYMENT_CONFIRMED: "meta_whatsapp_template_payment_confirmed",
    ORDER_SHIPPED: "meta_whatsapp_template_order_shipped",
    ORDER_CANCELLED: "meta_whatsapp_template_order_cancelled",
}

DEFAULT_GRAPH_VERSION = "v24.0"
FALLBACK_LANGUAGE = "en"  # used only when neither the setting nor the store gives a valid language
_TEMPLATE_NAME = re.compile(r"^[a-z0-9_]{1,512}$")
_LANGUAGE = re.compile(r"^[a-z]{2,3}(_[A-Z]{2})?$")


def _clean_version(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > 1 and text[0] == "v" and text[1:].replace(".", "", 1).isdigit():
        return text
    return DEFAULT_GRAPH_VERSION


def _secret(value: Any) -> str:
    return (decrypt_field(value or "") or "").strip()


def _clean_language(value: Any) -> str:
    """A template language code (``it``, ``en_US``) or "" when the value is not one."""
    language, _, region = str(value or "").strip().replace("-", "_").partition("_")
    code = f"{language.lower()}_{region.upper()}" if region else language.lower()
    return code if _LANGUAGE.fullmatch(code) else ""


def _clean_country_code(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits if 1 <= len(digits) <= 3 else ""


@dataclass(frozen=True)
class StoreDefaults:
    """What the shop already says about itself; used for the settings left empty."""

    country_code: str = ""  # international dialing prefix of the store country
    language: str = ""      # default store language


@dataclass(frozen=True)
class MetaWhatsAppConfig:
    phone_number_id: str = ""
    access_token: str = ""
    app_secret: str = ""
    verify_token: str = ""
    default_country_code: str = ""
    language: str = FALLBACK_LANGUAGE
    graph_version: str = DEFAULT_GRAPH_VERSION
    templates: Dict[str, str] = field(default_factory=dict)  # notification -> template name
    verification_template: str = ""

    @property
    def sending_ready(self) -> bool:
        return bool(self.phone_number_id and self.access_token)

    @property
    def webhook_ready(self) -> bool:
        return bool(self.app_secret and self.verify_token)

    @property
    def optin_offered(self) -> bool:
        """Customers are asked to opt in only once something can be sent AND the number can be verified."""
        return self.sending_ready and any(self.templates.values()) and bool(self.verification_template)

    def template_for(self, notification: str) -> str:
        return self.templates.get(notification, "")

    @classmethod
    def from_settings(cls, extra: Mapping[str, Any], defaults: StoreDefaults = StoreDefaults()) -> "MetaWhatsAppConfig":
        extra = extra or {}
        phone_number_id = str(extra.get(PHONE_NUMBER_ID_KEY) or "").strip()
        country = _clean_country_code(extra.get(COUNTRY_CODE_KEY)) or _clean_country_code(defaults.country_code)
        language = (
            _clean_language(extra.get(LANGUAGE_KEY)) or _clean_language(defaults.language) or FALLBACK_LANGUAGE
        )
        templates = {}
        for notification, key in TEMPLATE_KEYS.items():
            name = str(extra.get(key) or "").strip().lower()
            templates[notification] = name if _TEMPLATE_NAME.fullmatch(name) else ""
        verification = str(extra.get(VERIFICATION_TEMPLATE_KEY) or "").strip().lower()
        return cls(
            phone_number_id=phone_number_id if phone_number_id.isdigit() else "",
            access_token=_secret(extra.get(ACCESS_TOKEN_KEY)),
            app_secret=_secret(extra.get(APP_SECRET_KEY)),
            verify_token=_secret(extra.get(VERIFY_TOKEN_KEY)),
            default_country_code=country,
            language=language,
            graph_version=_clean_version(extra.get(GRAPH_VERSION_KEY)),
            templates=templates,
            verification_template=verification if _TEMPLATE_NAME.fullmatch(verification) else "",
        )
