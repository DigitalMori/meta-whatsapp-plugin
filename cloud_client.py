"""WhatsApp Business Cloud API client (template messages: POST /{phone_number_id}/messages)."""

from typing import List, Optional, Protocol

import httpx

from app.plugins.meta_whatsapp.config import MetaWhatsAppConfig

GRAPH_BASE_URL = "https://graph.facebook.com"
TIMEOUT_SECONDS = 15.0
# Throttling and temporary failures: try again later. Anything else (unknown template, number not on
# WhatsApp, bad token...) will not get better by retrying.
_TRANSIENT_CODES = {1, 2, 4, 17, 32, 341, 613, 80007, 130429, 131000, 131016, 131056, 133004}


class WhatsAppApiError(Exception):
    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


class IWhatsAppClient(Protocol):
    def send_template(self, to: str, template: str, language: str, parameters: List[str]) -> str: ...


class WhatsAppCloudClient:
    def __init__(self, config: MetaWhatsAppConfig, http: Optional[httpx.Client] = None):
        self._config = config
        self._http = http or httpx.Client(timeout=TIMEOUT_SECONDS)

    def send_template(self, to: str, template: str, language: str, parameters: List[str]) -> str:
        """Send an approved template; returns the WhatsApp message id (wamid)."""
        if not self._config.sending_ready:
            raise WhatsAppApiError("WhatsApp is not configured", retryable=False)
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "template",
            "template": {"name": template, "language": {"code": language}},
        }
        if parameters:
            payload["template"]["components"] = [{
                "type": "body",
                "parameters": [{"type": "text", "text": str(p)[:1024]} for p in parameters],
            }]
        url = f"{GRAPH_BASE_URL}/{self._config.graph_version}/{self._config.phone_number_id}/messages"
        try:
            response = self._http.post(url, headers={"Authorization": f"Bearer {self._config.access_token}"}, json=payload)
        except httpx.HTTPError as exc:
            raise WhatsAppApiError(f"WhatsApp API unreachable: {exc.__class__.__name__}", retryable=True) from exc
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code >= 400 or (isinstance(body, dict) and "error" in body):
            error = body.get("error", {}) if isinstance(body, dict) else {}
            code = error.get("code") if isinstance(error, dict) else None
            message = str(error.get("message") or "")[:200] if isinstance(error, dict) else ""
            retryable = response.status_code >= 500 or response.status_code == 429 or code in _TRANSIENT_CODES
            raise WhatsAppApiError(f"HTTP {response.status_code}, code {code}: {message}", retryable=retryable)
        messages = body.get("messages") if isinstance(body, dict) else None
        if not messages or not isinstance(messages, list) or not messages[0].get("id"):
            raise WhatsAppApiError("WhatsApp API answered without a message id", retryable=True)
        return str(messages[0]["id"])
