"""Order events -> queued WhatsApp template messages (application service, ports injected).

Every template receives the same body parameters, in this order:
  {{1}} customer first name, {{2}} order number, {{3}} order total (e.g. "59,90 EUR").
Messages go only to customers with an active opt-in, to the number they opted in with.
"""

from typing import Any, Callable, ContextManager, List, Optional, Protocol

from app.plugins.meta_whatsapp.config import (
    ORDER_CANCELLED,
    ORDER_RECEIVED,
    ORDER_SHIPPED,
    PAYMENT_CONFIRMED,
    MetaWhatsAppConfig,
)
from app.plugins.meta_whatsapp.repository import MessageRepository, OptinRepository

STATUS_NOTIFICATIONS = {"processing": PAYMENT_CONFIRMED, "shipped": ORDER_SHIPPED, "cancelled": ORDER_CANCELLED}
_FALLBACK_NAME = {"it": "cliente", "es": "cliente", "fr": "client", "de": "Kunde"}
_DECIMAL_COMMA = ("it", "es", "fr", "de", "pt", "nl")


class IWhatsAppGateway(Protocol):
    def unit_of_work(self) -> ContextManager[Any]: ...

    def enabled(self, uow: Any) -> bool: ...

    def config(self, uow: Any) -> MetaWhatsAppConfig: ...

    def store_currency(self, uow: Any) -> str: ...

    def order(self, uow: Any, order_id: int) -> Optional[Any]: ...


def format_amount(value: float, currency: str, language: str) -> str:
    text = f"{value:,.2f}"
    if language.split("_")[0] in _DECIMAL_COMMA:
        text = text.replace(",", "§").replace(".", ",").replace("§", ".")
    return f"{text} {currency.upper()}"


def template_parameters(order: Any, currency: str, language: str) -> List[str]:
    first = (getattr(order, "customer_first_name", None) or "").strip()
    if not first:
        first = (str(getattr(order, "shipping_name", None) or "").strip().split() or [""])[0]
    first = first or _FALLBACK_NAME.get(language.split("_")[0], "customer")
    total = float(getattr(order, "total_amount", 0.0) or 0.0)
    return [first[:60], str(order.order_number), format_amount(total, getattr(order, "base_currency", None) or currency, language)]


def message_key(order_id: int, notification: str) -> str:
    return f"order-{order_id}-{notification}"


class OrderNotifier:
    def __init__(self, gateway: IWhatsAppGateway, on_enqueued: Callable[[], None]):
        self._gateway = gateway
        self._on_enqueued = on_enqueued

    def on_order_created(self, order_id: int, **_: Any) -> None:
        self._notify(order_id, ORDER_RECEIVED)

    def on_order_status_changed(self, order_id: int, new_status: str, **_: Any) -> None:
        notification = STATUS_NOTIFICATIONS.get(new_status)
        if notification:
            self._notify(order_id, notification)

    def _notify(self, order_id: int, notification: str) -> None:
        if self._enqueue(order_id, notification):
            self._on_enqueued()

    def _enqueue(self, order_id: int, notification: str) -> bool:
        with self._gateway.unit_of_work() as uow:
            if not self._gateway.enabled(uow):
                return False
            config = self._gateway.config(uow)
            template = config.template_for(notification)
            if not config.sending_ready or not template:
                return False
            order = self._gateway.order(uow, order_id)
            if order is None or (getattr(order, "channel", "online") or "online") != "online" or not order.user_id:
                return False
            phone = OptinRepository(uow.session).active_phone(order.user_id)
            if not phone:
                return False  # no consent: never message this customer
            created = MessageRepository(uow.session).enqueue(
                message_key(order.id, notification), notification, phone, template, config.language,
                template_parameters(order, self._gateway.store_currency(uow), config.language),
                order_id=order.id, user_id=order.user_id,
            )
            uow.commit()
            return created
