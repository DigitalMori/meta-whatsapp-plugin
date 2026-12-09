"""Meta WhatsApp plugin: numbers, consent, order notifications, Cloud API client, webhook and endpoints.

Run from a ZenShop checkout (it needs ZenShop's conftest and database fixtures):
install the plugin as app/plugins/meta_whatsapp, copy this file into ZenShop/tests/ and run pytest.
"""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest
from starlette.testclient import TestClient

from app.core.collaborators import get_password_hasher
from app.core.events import event_bus
from app.core.security import create_access_token
from app.db.models import OrderORM, RoleORM, UserORM
from app.main import app
from app.plugins.meta_whatsapp import runtime
from app.plugins.meta_whatsapp.cloud_client import WhatsAppApiError, WhatsAppCloudClient
from app.plugins.meta_whatsapp.config import (
    ACCESS_TOKEN_KEY,
    APP_SECRET_KEY,
    LANGUAGE_KEY,
    PHONE_NUMBER_ID_KEY,
    TEMPLATE_KEYS,
    VERIFICATION_TEMPLATE_KEY,
    VERIFY_TOKEN_KEY,
    MetaWhatsAppConfig,
)
from app.plugins.meta_whatsapp.core_adapter import store_config
from app.plugins.meta_whatsapp.dialing import dialing_prefix
from app.plugins.meta_whatsapp.dispatcher import MAX_AGE, MessageDispatcher
from app.plugins.meta_whatsapp.models import MetaWhatsAppMessageORM, MetaWhatsAppOptinORM, MetaWhatsAppVerificationORM
from app.plugins.meta_whatsapp.notifications import format_amount, message_key, template_parameters
from app.plugins.meta_whatsapp.phone import mask_phone, normalize_phone
from app.plugins.meta_whatsapp.plugin import MetaWhatsAppPlugin
from app.plugins.meta_whatsapp.repository import MAX_CODE_ATTEMPTS, MessageRepository, OptinRepository, VerificationRepository
from app.plugins.meta_whatsapp.webhook import WebhookSignatureError, parse_update, verify_signature
from tests.conftest import ADMIN_HEADERS, TestingSessionLocal

PHONE_NUMBER_ID = "112233445566"
TOKEN = "EAAB-whatsapp-token"
APP_SECRET = "wa-app-secret"
VERIFY = "verify-me-please"
API = "/api/v1/plugins/meta_whatsapp"
VERIFICATION_TEMPLATE = "verify_number_v1"
TEMPLATES = {"order_received": "order_received_v1", "payment_confirmed": "payment_ok", "order_shipped": "shipped_v2", "order_cancelled": "cancelled_v1"}


def _set_extra(values: Dict[str, Any]) -> None:
    from app.controllers.settings import SettingsController

    with TestingSessionLocal() as db:
        s = SettingsController(db=db).get_or_create_settings()
        extra = dict(s.extra_settings or {})
        for key, value in values.items():
            if value is None:
                extra.pop(key, None)
            else:
                extra[key] = value
        s.extra_settings = extra
        db.commit()


ALL_KEYS = [VERIFICATION_TEMPLATE_KEY, PHONE_NUMBER_ID_KEY, ACCESS_TOKEN_KEY, APP_SECRET_KEY, VERIFY_TOKEN_KEY, LANGUAGE_KEY, *TEMPLATE_KEYS.values()]


@pytest.fixture
def configured(monkeypatch):
    _set_extra({PHONE_NUMBER_ID_KEY: PHONE_NUMBER_ID, ACCESS_TOKEN_KEY: TOKEN, APP_SECRET_KEY: APP_SECRET, VERIFY_TOKEN_KEY: VERIFY,
                LANGUAGE_KEY: "it", VERIFICATION_TEMPLATE_KEY: VERIFICATION_TEMPLATE,
                **{TEMPLATE_KEYS[n]: name for n, name in TEMPLATES.items()}})
    kicks: List[int] = []
    monkeypatch.setattr(runtime, "request_delivery", lambda: kicks.append(1))
    with TestingSessionLocal() as db:
        db.query(MetaWhatsAppMessageORM).delete()
        db.commit()
    yield kicks
    _set_extra({key: None for key in ALL_KEYS})


# ---------- configuration and numbers ----------

def test_config():
    assert not MetaWhatsAppConfig.from_settings({}).optin_offered
    config = MetaWhatsAppConfig.from_settings({
        PHONE_NUMBER_ID_KEY: PHONE_NUMBER_ID, ACCESS_TOKEN_KEY: TOKEN,
        TEMPLATE_KEYS["order_shipped"]: " Shipped_V2 ", VERIFICATION_TEMPLATE_KEY: "verify_v1", TEMPLATE_KEYS["order_received"]: "bad name!",
        "meta_whatsapp_default_country_code": "+41", "meta_whatsapp_template_language": "en_US",
    })
    assert config.sending_ready and config.optin_offered and not config.webhook_ready
    assert config.template_for("order_shipped") == "shipped_v2" and config.template_for("order_received") == ""
    assert config.default_country_code == "41" and config.language == "en_US"


@pytest.mark.parametrize("raw,expected", [
    ("+39 333 123 4567", "393331234567"), ("0039 333-1234567", "393331234567"), ("333 1234567", "393331234567"),
    ("(+41) 79.123.45.67", "41791234567"), ("", None), ("+39 12", None), ("+39 333 abc", None), ("+0 333 1234567", None),
])
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw, "39") == expected


def test_mask_phone():
    assert mask_phone("393331234567") == "•" * 9 + "567" and mask_phone(None) == ""


def test_template_parameters():
    order = SimpleNamespace(customer_first_name=None, shipping_name="Ada Lovelace", order_number="ORD-9", total_amount=1234.5, base_currency=None)
    assert template_parameters(order, "EUR", "it") == ["Ada", "ORD-9", "1.234,50 EUR"]
    assert format_amount(59.9, "usd", "en_US") == "59.90 USD"
    anonymous = SimpleNamespace(customer_first_name="", shipping_name="", order_number="ORD-1", total_amount=1, base_currency="EUR")
    assert template_parameters(anonymous, "EUR", "it")[0] == "cliente"


# ---------- Cloud API client ----------

def _client(handler) -> WhatsAppCloudClient:
    config = MetaWhatsAppConfig(phone_number_id=PHONE_NUMBER_ID, access_token=TOKEN)
    return WhatsAppCloudClient(config, http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_send_template_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["auth"], seen["body"] = str(request.url), request.headers["authorization"], json.loads(request.read())
        return httpx.Response(200, json={"messages": [{"id": "wamid.ABC"}]})

    assert _client(handler).send_template("393331234567", "shipped_v2", "it", ["Ada", "ORD-1", "10,00 EUR"]) == "wamid.ABC"
    assert f"/{PHONE_NUMBER_ID}/messages" in seen["url"] and seen["auth"] == f"Bearer {TOKEN}" and TOKEN not in seen["url"]
    body = seen["body"]
    assert body["to"] == "393331234567" and body["template"]["name"] == "shipped_v2"
    assert body["template"]["language"] == {"code": "it"}
    assert [p["text"] for p in body["template"]["components"][0]["parameters"]] == ["Ada", "ORD-1", "10,00 EUR"]


@pytest.mark.parametrize("status,body,retryable", [
    (400, {"error": {"code": 132001, "message": "Template does not exist"}}, False),
    (400, {"error": {"code": 131026, "message": "Message undeliverable"}}, False),
    (400, {"error": {"code": 130429, "message": "Rate limit hit"}}, True),
    (503, {}, True),
    (200, {"messages": []}, True),
])
def test_client_errors(status, body, retryable):
    with pytest.raises(WhatsAppApiError) as info:
        _client(lambda r: httpx.Response(status, json=body)).send_template("393331234567", "t", "it", [])
    assert info.value.retryable is retryable and TOKEN not in str(info.value)


# ---------- webhook ----------

def _signed(payload: Dict[str, Any], secret: str = APP_SECRET) -> tuple:
    raw = json.dumps(payload).encode()
    return raw, "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _webhook(statuses=(), messages=()) -> Dict[str, Any]:
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"statuses": list(statuses), "messages": list(messages)}}]}]}


def test_signature_verification():
    raw, signature = _signed({"object": "x"})
    assert verify_signature(raw, signature, APP_SECRET) == {"object": "x"}
    for bad in (None, "sha1=abc", signature[:-2] + "00", _signed({"object": "x"}, "other")[1]):
        with pytest.raises(WebhookSignatureError):
            verify_signature(raw, bad, APP_SECRET)
    with pytest.raises(WebhookSignatureError):
        verify_signature(raw, signature, "")


def test_parse_update():
    update = parse_update(_webhook(
        statuses=[{"id": "wamid.1", "status": "delivered"}, {"id": "wamid.2", "status": "failed", "errors": [{"code": 131026, "title": "Undeliverable"}]}],
        messages=[{"from": "393331234567", "type": "text", "text": {"body": " Stop! "}}, {"from": "393339999999", "type": "text", "text": {"body": "hello"}}],
    ))
    assert [(s.wa_message_id, s.status, s.error) for s in update.statuses] == [("wamid.1", "delivered", ""), ("wamid.2", "failed", "131026 Undeliverable")]
    assert update.opt_out_phones == ["393331234567"]
    assert parse_update({"object": "page", "entry": []}).statuses == []


# ---------- consent storage ----------

def _customer(db, phone: Optional[str] = "393331234567") -> SimpleNamespace:
    role = db.query(RoleORM).filter_by(name="customer").first()
    user = UserORM(email=f"wa-{uuid.uuid4().hex[:8]}@example.com", first_name="Ada", last_name="Lovelace",
                   password=get_password_hasher().hash("Secret-Passw0rd!"), role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    if phone:
        OptinRepository(db).opt_in(user.id, phone, "checkout", datetime.now(timezone.utc))
        db.commit()
    return SimpleNamespace(id=user.id)  # plain values: usable after the session closes


def test_optin_is_encrypted_and_can_be_withdrawn():
    with TestingSessionLocal() as db:
        user = _customer(db, phone=f"39333{uuid.uuid4().int % 10**7:07d}")
        optins = OptinRepository(db)
        phone = optins.active_phone(user.id)
        row = db.query(MetaWhatsAppOptinORM).filter_by(user_id=user.id).one()
        assert phone and phone not in row.phone and phone not in row.phone_hash  # never stored in clear
        assert optins.opt_out_phone(phone, datetime.now(timezone.utc)) == 1
        db.commit()
        assert optins.active_phone(user.id) is None and not optins.opt_out(user.id, datetime.now(timezone.utc))


def test_delivery_statuses_only_move_forward():
    with TestingSessionLocal() as db:
        messages = MessageRepository(db)
        key = f"order-x-{uuid.uuid4().hex[:6]}"
        messages.enqueue(key, "order_shipped", "393331234567", "t", "it", [], order_id=None, user_id=None)
        row = db.query(MetaWhatsAppMessageORM).filter_by(message_key=key).one()
        messages.mark_accepted(row, f"wamid.{key}")
        db.commit()
        for status in ("read", "sent", "delivered"):
            messages.record_delivery(f"wamid.{key}", status)
        assert row.status == "read"
        assert not messages.record_delivery("wamid.unknown", "read") and not messages.record_delivery(f"wamid.{key}", "deleted")
        db.delete(row)
        db.commit()


# ---------- notifications on the real event bus ----------

def _order(db, user: Any, channel: str = "online") -> SimpleNamespace:
    order = OrderORM(order_number=f"ORD-WA-{uuid.uuid4().hex[:8]}", user_id=user.id, status="pending", total_amount=59.9,
                     shipping_address="Via Roma 1", shipping_name="Ada Lovelace", channel=channel)
    db.add(order)
    db.commit()
    return SimpleNamespace(id=order.id, order_number=order.order_number, user_id=order.user_id)


def _messages_for(order_id: int) -> List[MetaWhatsAppMessageORM]:
    with TestingSessionLocal() as db:
        return db.query(MetaWhatsAppMessageORM).filter_by(order_id=order_id).order_by(MetaWhatsAppMessageORM.id).all()


def test_order_lifecycle_messages_for_an_opted_in_customer(configured):
    with TestingSessionLocal() as db:
        order = _order(db, _customer(db))
    event_bus.publish("order.created", order_id=order.id, order_number=order.order_number, user_id=order.user_id, total_amount=59.9)
    for status in ("processing", "processing", "shipped", "completed", "cancelled"):
        event_bus.publish("order.status_changed", order_id=order.id, old_status="x", new_status=status)
    sent = _messages_for(order.id)
    assert [m.notification for m in sent] == ["order_received", "payment_confirmed", "order_shipped", "order_cancelled"]
    assert [m.template for m in sent] == ["order_received_v1", "payment_ok", "shipped_v2", "cancelled_v1"]
    assert sent[0].parameters == ["Ada", order.order_number, "59,90 EUR"] and sent[0].message_key == message_key(order.id, "order_received")
    assert len(configured) == 4


def test_no_message_without_consent_template_or_online_order(configured):
    with TestingSessionLocal() as db:
        silent = _order(db, _customer(db, phone=None))
        pos = _order(db, _customer(db), channel="pos")
        opted = _order(db, _customer(db))
    event_bus.publish("order.status_changed", order_id=silent.id, old_status="pending", new_status="shipped")
    event_bus.publish("order.status_changed", order_id=pos.id, old_status="pending", new_status="shipped")
    _set_extra({TEMPLATE_KEYS["order_shipped"]: ""})
    event_bus.publish("order.status_changed", order_id=opted.id, old_status="pending", new_status="shipped")
    assert _messages_for(silent.id) == [] and _messages_for(pos.id) == [] and _messages_for(opted.id) == []
    assert configured == []


def test_subscription_is_idempotent():
    MetaWhatsAppPlugin()
    MetaWhatsAppPlugin()
    assert event_bus._subscribers["order.created"].count(runtime.notifier().on_order_created) == 1
    assert event_bus._subscribers["order.status_changed"].count(runtime.notifier().on_order_status_changed) == 1


# ---------- sending ----------

class _FakeClient:
    def __init__(self, errors=()):
        self.errors = list(errors)
        self.sent: List[tuple] = []

    def send_template(self, to, template, language, parameters):
        error = self.errors.pop(0) if self.errors else None
        if error:
            raise error
        self.sent.append((to, template, language, parameters))
        return f"wamid.{len(self.sent)}"


def _flush(fake, now=None):
    return MessageDispatcher(runtime.gateway(), client_factory=lambda config: fake, clock=lambda: now or datetime.now(timezone.utc)).flush()


def test_dispatcher_sends_retries_and_discards(configured):
    with TestingSessionLocal() as db:
        user = _customer(db)
        order = _order(db, user)
    for status in ("processing", "shipped", "cancelled"):
        event_bus.publish("order.status_changed", order_id=order.id, old_status="x", new_status=status)
    fake = _FakeClient([None, WhatsAppApiError("busy", True), WhatsAppApiError("no template", False)])
    stats = _flush(fake)
    assert (stats.sent, stats.retried, stats.discarded) == (1, 1, 1)
    assert fake.sent[0][0] == "393331234567"
    statuses = {m.notification: (m.status, m.wa_message_id) for m in _messages_for(order.id)}
    assert statuses["payment_confirmed"] == ("accepted", "wamid.1")
    assert statuses["order_shipped"][0] == "pending" and statuses["order_cancelled"][0] == "discarded"


def test_withdrawn_consent_and_stale_messages_are_not_sent(configured):
    with TestingSessionLocal() as db:
        user = _customer(db)
        order = _order(db, user)
    event_bus.publish("order.status_changed", order_id=order.id, old_status="x", new_status="shipped")
    with TestingSessionLocal() as db:
        OptinRepository(db).opt_out(user.id, datetime.now(timezone.utc))
        db.commit()
    fake = _FakeClient()
    assert _flush(fake).discarded == 1 and fake.sent == []

    with TestingSessionLocal() as db:
        user2 = _customer(db)
        order2 = _order(db, user2)
    event_bus.publish("order.status_changed", order_id=order2.id, old_status="x", new_status="shipped")
    assert _flush(fake, now=datetime.now(timezone.utc) + MAX_AGE + timedelta(hours=1)).discarded == 1 and fake.sent == []


# ---------- HTTP endpoints ----------

def _as_customer(user: Any) -> TestClient:
    http = TestClient(app)
    http.headers["Authorization"] = "Bearer " + create_access_token({"sub": str(user.id), "role": "customer", "user_id": user.id})
    return http


@pytest.fixture
def wa_client(monkeypatch):
    """The WhatsApp client is replaced by a recorder: the tests read the code from what would have been sent."""
    from app.plugins.meta_whatsapp import router as wa_router

    fake = _FakeClient()
    app.dependency_overrides[wa_router.get_whatsapp_client] = lambda: fake
    monkeypatch.setattr(wa_router.optin_start_limiter, "requests_limit", 1000)
    monkeypatch.setattr(wa_router.optin_verify_limiter, "requests_limit", 1000)
    yield fake
    app.dependency_overrides.pop(wa_router.get_whatsapp_client, None)


def _sent_code(fake) -> str:
    return fake.sent[-1][3][0]


def test_optin_requires_a_verified_number(configured, wa_client):
    with TestingSessionLocal() as db:
        user = _customer(db, phone=None)
    assert TestClient(app).get(f"{API}/optin").json() == {"offered": True, "opted_in": False, "phone": ""}
    assert TestClient(app).post(f"{API}/optin", json={"phone": "3331234567"}).status_code == 401
    http = _as_customer(user)
    assert http.post(f"{API}/optin", json={"phone": "12"}).status_code == 422
    assert http.post(f"{API}/optin", json={"phone": "333 7654321", "source": "evil"}).status_code == 422

    started = http.post(f"{API}/optin", json={"phone": "333 7654321"}).json()
    assert started == {"verification_required": True, "phone": "•" * 9 + "321"}
    to, template, language, parameters = wa_client.sent[-1]
    assert (to, template, language) == ("393337654321", VERIFICATION_TEMPLATE, "it") and len(parameters) == 1
    code = _sent_code(wa_client)
    assert code.isdigit() and len(code) == 6
    assert http.get(f"{API}/optin").json()["opted_in"] is False      # typing a number is not consent

    with TestingSessionLocal() as db:
        row = db.query(MetaWhatsAppVerificationORM).filter_by(user_id=user.id).one()
        assert code not in (row.code_digest, row.phone) and "393337654321" not in row.phone  # nothing readable stored
    wrong = "000000" if code != "000000" else "111111"
    assert http.post(f"{API}/optin/verify", json={"code": wrong}).status_code == 422
    assert http.post(f"{API}/optin/verify", json={"code": "12ab"}).status_code == 422
    assert http.get(f"{API}/optin").json()["opted_in"] is False
    assert http.post(f"{API}/optin/verify", json={"code": code}).json() == {"opted_in": True, "phone": "•" * 9 + "321"}
    assert http.get(f"{API}/optin").json()["opted_in"] is True
    assert http.post(f"{API}/optin/verify", json={"code": code}).status_code == 422   # a code works once
    assert http.delete(f"{API}/optin").json() == {"opted_in": False}
    assert http.get(f"{API}/optin").json()["opted_in"] is False


def test_the_same_number_is_not_verified_twice(configured, wa_client):
    with TestingSessionLocal() as db:
        user = _customer(db, phone=None)
    http = _as_customer(user)
    http.post(f"{API}/optin", json={"phone": "333 7654321"})
    http.post(f"{API}/optin/verify", json={"code": _sent_code(wa_client)})
    sent = len(wa_client.sent)
    assert http.post(f"{API}/optin", json={"phone": "+39 333 765 4321"}).json()["opted_in"] is True
    assert len(wa_client.sent) == sent                                              # no new code


def test_codes_are_rate_limited_per_customer_and_per_number(configured, wa_client):
    with TestingSessionLocal() as db:
        first, second = _customer(db, phone=None), _customer(db, phone=None)
    http = _as_customer(first)
    assert http.post(f"{API}/optin", json={"phone": "333 1112222"}).status_code == 200
    assert http.post(f"{API}/optin", json={"phone": "333 1112222"}).status_code == 429   # resend cooldown
    # a third party's number cannot be flooded with codes from several accounts
    with TestingSessionLocal() as db:
        users = [_customer(db, phone=None) for _ in range(2)]  # with the first customer: 3 codes in the hour
        repo = VerificationRepository(db)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for user in users:
            repo.start(user.id, "393331112222", "checkout", "123456", now)
        db.commit()
    assert _as_customer(second).post(f"{API}/optin", json={"phone": "333 1112222"}).status_code == 429
    with TestingSessionLocal() as db:
        db.query(MetaWhatsAppVerificationORM).delete()
        db.commit()


def test_wrong_guesses_and_expiry_burn_the_code(configured, wa_client):
    with TestingSessionLocal() as db:
        user = _customer(db, phone=None)
    http = _as_customer(user)
    http.post(f"{API}/optin", json={"phone": "333 7654321"})
    code = _sent_code(wa_client)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(MAX_CODE_ATTEMPTS):
        assert http.post(f"{API}/optin/verify", json={"code": wrong}).status_code == 422
    assert http.post(f"{API}/optin/verify", json={"code": code}).status_code == 422   # too many misses: the right code is refused too
    assert http.get(f"{API}/optin").json()["opted_in"] is False

    wa_client.sent.clear()
    with TestingSessionLocal() as db:
        db.query(MetaWhatsAppVerificationORM).delete()
        db.commit()
    http.post(f"{API}/optin", json={"phone": "333 7654321"})
    with TestingSessionLocal() as db:
        row = db.query(MetaWhatsAppVerificationORM).filter_by(user_id=user.id).one()
        row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        db.commit()
    assert http.post(f"{API}/optin/verify", json={"code": _sent_code(wa_client)}).status_code == 422


def test_a_code_belongs_to_one_customer(configured, wa_client):
    with TestingSessionLocal() as db:
        owner, other = _customer(db, phone=None), _customer(db, phone=None)
    _as_customer(owner).post(f"{API}/optin", json={"phone": "333 7654321"})
    assert _as_customer(other).post(f"{API}/optin/verify", json={"code": _sent_code(wa_client)}).status_code == 422


def test_failed_delivery_of_the_code_leaves_nothing_pending(configured, wa_client):
    with TestingSessionLocal() as db:
        user = _customer(db, phone=None)
    wa_client.errors.append(WhatsAppApiError("template rejected", False))
    http = _as_customer(user)
    assert http.post(f"{API}/optin", json={"phone": "333 7654321"}).status_code == 502
    with TestingSessionLocal() as db:
        assert db.query(MetaWhatsAppVerificationORM).filter_by(user_id=user.id).count() == 0


def test_optin_is_not_offered_without_a_verification_template(configured):
    _set_extra({VERIFICATION_TEMPLATE_KEY: None})
    assert TestClient(app).get(f"{API}/optin").json()["offered"] is False


def test_webhook_handshake_with_non_ascii_token_is_refused_not_a_crash(configured):
    http = TestClient(app)
    response = http.get(f"{API}/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "é", "hub.challenge": "123"})
    assert response.status_code == 403
    assert http.post(f"{API}/webhook", content=b"{}", headers={"x-hub-signature-256": "sha256=é".encode("utf-8")}).status_code == 403


def test_optin_is_not_offered_until_configured():
    assert TestClient(app).get(f"{API}/optin").json()["offered"] is False


def test_webhook_handshake(configured):
    http = TestClient(app)
    ok = http.get(f"{API}/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "1158201444"})
    assert ok.status_code == 200 and ok.text == "1158201444"
    assert http.get(f"{API}/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "1"}).status_code == 403
    assert http.get(f"{API}/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "<script>"}).status_code == 400


def test_webhook_updates_statuses_and_honours_stop(configured):
    phone = f"39333{uuid.uuid4().int % 10**7:07d}"
    with TestingSessionLocal() as db:
        user = _customer(db, phone=phone)
        messages = MessageRepository(db)
        key = f"order-hook-{uuid.uuid4().hex[:6]}"
        messages.enqueue(key, "order_shipped", phone, "t", "it", [], order_id=None, user_id=user.id)
        row = db.query(MetaWhatsAppMessageORM).filter_by(message_key=key).one()
        messages.mark_accepted(row, "wamid.hook")
        db.commit()

    raw, signature = _signed(_webhook(statuses=[{"id": "wamid.hook", "status": "delivered"}],
                                      messages=[{"from": phone, "type": "text", "text": {"body": "STOP"}}]))
    http = TestClient(app)
    assert http.post(f"{API}/webhook", content=raw, headers={"X-Hub-Signature-256": "sha256=00", "Content-Type": "application/json"}).status_code == 403
    assert http.post(f"{API}/webhook", content=raw, headers={"X-Hub-Signature-256": signature, "Content-Type": "application/json"}).json() == {"ok": True}
    with TestingSessionLocal() as db:
        assert db.query(MetaWhatsAppMessageORM).filter_by(wa_message_id="wamid.hook").one().status == "delivered"
        assert OptinRepository(db).active_phone(user.id) is None


def test_admin_endpoints(configured, monkeypatch):
    http = TestClient(app)
    assert http.get(f"{API}/admin/summary").status_code in (401, 403)
    summary = http.get(f"{API}/admin/summary", headers=ADMIN_HEADERS).json()
    assert summary["sending_ready"] and summary["webhook_ready"] and summary["webhook_url"].endswith("/meta_whatsapp/webhook")
    assert TOKEN not in json.dumps(summary) and APP_SECRET not in json.dumps(summary)

    monkeypatch.setattr(WhatsAppCloudClient, "send_template", lambda self, to, template, language, parameters: f"wamid.test.{template}")
    assert http.post(f"{API}/admin/test-message", headers=ADMIN_HEADERS, json={"phone": "+39 333 1234567"}).json() == {"message_id": "wamid.test.hello_world"}
    assert http.post(f"{API}/admin/test-message", headers=ADMIN_HEADERS, json={"phone": "12"}).status_code == 422
    assert http.post(f"{API}/admin/flush", headers=ADMIN_HEADERS).status_code == 200


def test_pages_include_the_plugin(configured):
    with TestingSessionLocal() as db:
        user = _customer(db, phone=None)
    assert "zenshopWhatsAppOptin" in TestClient(app).get("/").text
    profile = _as_customer(user).get("/profile")
    assert profile.status_code == 200 and 'id="zenWhatsAppProfile"' in profile.text
    page = TestClient(app).get("/backoffice/plugins/meta_whatsapp/messages", headers=ADMIN_HEADERS)
    assert page.status_code == 200 and "metaWhatsAppAdmin" in page.text


def test_empty_settings_follow_the_store():
    store = SimpleNamespace(extra_settings={"tax": {"base_country": "GB"}}, default_locale="en")
    config = store_config(store)
    assert config.default_country_code == "44" and config.language == "en"
    store.extra_settings["meta_whatsapp_default_country_code"] = "+41"
    store.extra_settings["meta_whatsapp_template_language"] = "pt-br"
    config = store_config(store)
    assert config.default_country_code == "41" and config.language == "pt_BR"


@pytest.mark.parametrize("raw,prefix,expected", [
    ("07911 123456", "44", "447911123456"), ("06 12 34 56 78", "33", "33612345678"),
    ("06 6982 1234", "39", "390669821234"), ("612 345 678", "34", "34612345678"),
    ("3331234567", "", None), ("+44 7911 123456", "", "447911123456"),
])
def test_national_numbers_by_country(raw, prefix, expected):
    assert normalize_phone(raw, prefix) == expected


def test_unknown_country_has_no_prefix():
    assert dialing_prefix("zz") == "" and dialing_prefix("de") == "49"
