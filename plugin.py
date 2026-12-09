from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.core.i18n import N_
from app.core.plugin_contracts import STOREFRONT_PROFILE_HOOK
from app.core.plugins import BasePlugin
from app.plugins.meta_whatsapp import runtime
from app.plugins.meta_whatsapp.config import (
    ACCESS_TOKEN_KEY,
    APP_SECRET_KEY,
    COUNTRY_CODE_KEY,
    DEFAULT_GRAPH_VERSION,
    GRAPH_VERSION_KEY,
    LANGUAGE_KEY,
    ORDER_CANCELLED,
    ORDER_RECEIVED,
    ORDER_SHIPPED,
    PAYMENT_CONFIRMED,
    PHONE_NUMBER_ID_KEY,
    TEMPLATE_KEYS,
    VERIFICATION_TEMPLATE_KEY,
    VERIFY_TOKEN_KEY,
)
from app.plugins.meta_whatsapp.models import MetaWhatsAppMessageORM, MetaWhatsAppOptinORM, MetaWhatsAppVerificationORM
from app.plugins.meta_whatsapp.router import MANAGE_PERMISSION
from app.plugins.meta_whatsapp.router import router as meta_whatsapp_router

CHECKOUT_SCRIPT = "meta_whatsapp/templates/storefront.jinja2"
PROFILE_TEMPLATE = "meta_whatsapp/templates/profile_hook.jinja2"
ADMIN_TEMPLATE = "meta_whatsapp/templates/admin.jinja2"
TEMPLATE_PARAMS_HELP = N_("Name of the approved template (empty: not sent). Body variables: {{1}} first name, {{2}} order number, {{3}} total.")
_TEMPLATE_LABELS = {
    ORDER_RECEIVED: N_("Template: order received"),
    PAYMENT_CONFIRMED: N_("Template: payment confirmed"),
    ORDER_SHIPPED: N_("Template: order shipped"),
    ORDER_CANCELLED: N_("Template: order cancelled"),
}


class MetaWhatsAppPlugin(BasePlugin):
    """Order updates on WhatsApp (Business Cloud API) for customers who opt in at checkout."""

    id = "meta_whatsapp"
    name = "Meta WhatsApp"
    version = "1.1.0"
    description = "Sends order updates on WhatsApp to customers who ask for them at checkout."
    author = "ZenShop Team"

    def __init__(self) -> None:
        runtime.subscribe()
        runtime.start_if_configured()

    def on_enable(self, session: Session) -> None:
        runtime.start_if_configured()

    def on_uninstall(self, session: Session) -> None:
        runtime.unsubscribe()

    def get_permissions(self) -> List[Dict[str, str]]:
        return [{"code": MANAGE_PERMISSION, "description": N_("Monitor and retry WhatsApp order messages")}]

    def get_models(self) -> List[Any]:
        return [MetaWhatsAppOptinORM, MetaWhatsAppMessageORM, MetaWhatsAppVerificationORM]

    def get_api_router(self) -> Optional[APIRouter]:
        return meta_whatsapp_router

    def get_storefront_scripts(self) -> List[str]:
        return [CHECKOUT_SCRIPT]

    def get_storefront_hooks(self) -> Dict[str, List[str]]:
        return {"storefront_scripts": [CHECKOUT_SCRIPT], STOREFRONT_PROFILE_HOOK: [PROFILE_TEMPLATE]}

    def get_navigation_items(self) -> List[Dict[str, Any]]:
        return [{
            "url": "/backoffice/plugins/meta_whatsapp/messages",
            "title": N_("WhatsApp messages"),
            "icon": "ti ti-brand-whatsapp",
            "active_view": "meta_whatsapp",
            "permission": MANAGE_PERMISSION,
        }]

    def get_backoffice_pages(self) -> List[Dict[str, Any]]:
        return [{"slug": "messages", "template": ADMIN_TEMPLATE, "permission": MANAGE_PERMISSION, "active_view": "meta_whatsapp"}]

    def get_extra_settings_schema(self) -> List[Dict[str, Any]]:
        fields: List[Dict[str, Any]] = [
            {
                "key": PHONE_NUMBER_ID_KEY,
                "label": N_("WhatsApp phone number ID"),
                "type": "text",
                "default": "",
                "description": N_("From WhatsApp Manager > API setup (the ID of the sending number, not the number itself)."),
            },
            {
                "key": ACCESS_TOKEN_KEY,
                "label": N_("WhatsApp access token"),
                "type": "text",
                "default": "",
                "description": N_("Permanent system user token with whatsapp_business_messaging. Stored encrypted."),
            },
            {
                "key": APP_SECRET_KEY,
                "label": N_("Meta app secret"),
                "type": "text",
                "default": "",
                "description": N_("Verifies that webhook calls come from Meta. Stored encrypted."),
            },
            {
                "key": VERIFY_TOKEN_KEY,
                "label": N_("Webhook verify token"),
                "type": "text",
                "default": "",
                "description": N_("Any long random text: enter the same value in the Meta app with the callback URL /api/v1/plugins/meta_whatsapp/webhook (field: messages). Stored encrypted."),
            },
            {
                "key": COUNTRY_CODE_KEY,
                "label": N_("Default country code"),
                "type": "text",
                "default": "",
                "description": N_("Added to numbers entered without an international prefix (e.g. 44). Empty: the prefix of the store's tax country."),
            },
            {
                "key": LANGUAGE_KEY,
                "label": N_("Template language"),
                "type": "text",
                "default": "",
                "description": N_("Language code of the approved templates, e.g. it or en_US. Empty: the default store language."),
            },
        ]
        for notification, key in TEMPLATE_KEYS.items():
            fields.append({
                "key": key,
                "label": _TEMPLATE_LABELS[notification],
                "type": "text",
                "default": "",
                "description": TEMPLATE_PARAMS_HELP,
            })
        fields.append({
            "key": VERIFICATION_TEMPLATE_KEY,
            "label": N_("Template: number verification"),
            "type": "text",
            "default": "",
            "description": N_("Name of the approved template that carries the one-time code in its first body variable {{1}}. Required: without it customers cannot turn WhatsApp updates on, because their number is verified first."),
        })
        fields.append({
            "key": GRAPH_VERSION_KEY,
            "label": N_("Graph API version"),
            "type": "text",
            "default": DEFAULT_GRAPH_VERSION,
            "description": N_("Graph API version used for WhatsApp, e.g. v24.0."),
        })
        return fields
