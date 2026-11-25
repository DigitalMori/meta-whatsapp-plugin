"""Composition root of the plugin: one notifier and one sending thread per process."""

from functools import lru_cache
from typing import Any, Optional

from app.core.collaborators import get_event_bus
from app.plugins.meta_whatsapp.cloud_client import WhatsAppCloudClient
from app.plugins.meta_whatsapp.core_adapter import CoreWhatsAppGateway
from app.plugins.meta_whatsapp.dispatcher import MessageDispatcher
from app.plugins.meta_whatsapp.notifications import OrderNotifier
from app.plugins.meta_whatsapp.worker import BackgroundSender


@lru_cache(maxsize=1)
def gateway() -> CoreWhatsAppGateway:
    return CoreWhatsAppGateway()


@lru_cache(maxsize=1)
def dispatcher() -> MessageDispatcher:
    return MessageDispatcher(gateway(), client_factory=WhatsAppCloudClient)


@lru_cache(maxsize=1)
def sender() -> BackgroundSender:
    return BackgroundSender(flush=lambda limit: dispatcher().flush(limit))


def request_delivery() -> None:
    sender().kick()


@lru_cache(maxsize=1)
def notifier() -> OrderNotifier:
    return OrderNotifier(gateway(), on_enqueued=lambda: request_delivery())


def _handlers():
    return (("order.created", notifier().on_order_created), ("order.status_changed", notifier().on_order_status_changed))


def subscribe(bus: Optional[Any] = None) -> None:
    """Listen to order events. Idempotent (the bus ignores duplicate handlers)."""
    target = bus or get_event_bus()
    for name, handler in _handlers():
        target.subscribe(name, handler)


def unsubscribe(bus: Optional[Any] = None) -> None:
    target = bus or get_event_bus()
    for name, handler in _handlers():
        target.unsubscribe(name, handler)


def start_if_configured() -> None:
    """At startup: resume messages left pending by a restart, only when WhatsApp is connected."""
    try:
        with gateway().unit_of_work() as uow:
            ready = gateway().enabled(uow) and gateway().config(uow).sending_ready
    except Exception:
        return
    if ready:
        request_delivery()
