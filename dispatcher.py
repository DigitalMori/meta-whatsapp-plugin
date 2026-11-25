"""Sends the queued messages with exponential backoff, in its own unit of work per pass."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from app.core.utils import utc_now
from app.plugins.meta_whatsapp.cloud_client import IWhatsAppClient, WhatsAppApiError
from app.plugins.meta_whatsapp.config import MetaWhatsAppConfig
from app.plugins.meta_whatsapp.repository import MessageRepository, OptinRepository

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 8
MAX_DELAY = timedelta(hours=6)
# An order update older than this is no longer useful: it is dropped instead of sent late.
MAX_AGE = timedelta(days=2)


def retry_delay(attempts: int) -> timedelta:
    return min(timedelta(minutes=1) * (2 ** max(attempts - 1, 0)), MAX_DELAY)


@dataclass
class SendStats:
    sent: int = 0
    retried: int = 0
    discarded: int = 0


def _naive_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo else value


class MessageDispatcher:
    def __init__(
        self,
        gateway: Any,  # IWhatsAppGateway
        client_factory: Callable[[MetaWhatsAppConfig], IWhatsAppClient],
        clock: Callable[[], datetime] = utc_now,
        max_attempts: int = MAX_ATTEMPTS,
    ):
        self._gateway = gateway
        self._client_factory = client_factory
        self._clock = clock
        self._max_attempts = max_attempts

    def flush(self, limit: int = 50) -> Optional[SendStats]:
        with self._gateway.unit_of_work() as uow:
            if not self._gateway.enabled(uow):
                return None
            config = self._gateway.config(uow)
            if not config.sending_ready:
                return None
            client = self._client_factory(config)
            messages, optins = MessageRepository(uow.session), OptinRepository(uow.session)
            now = self._clock()
            claimed = messages.claim_due(now, limit)
            uow.commit()
            stats = SendStats()
            for message in claimed:
                outcome = self._deliver(message, messages, optins, client, now)
                setattr(stats, outcome, getattr(stats, outcome) + 1)
                uow.commit()
            return stats

    def _deliver(self, message: Any, messages: MessageRepository, optins: OptinRepository, client: IWhatsAppClient, now: datetime) -> str:
        if message.user_id and not optins.active_phone(message.user_id):
            messages.mark_discarded(message, "opt-in withdrawn before sending")
            return "discarded"
        if message.created_at and _naive_utc(now) - _naive_utc(message.created_at) > MAX_AGE:
            messages.mark_discarded(message, "too old to be useful")
            return "discarded"
        try:
            wa_id = client.send_template(messages.phone_of(message), message.template, message.language, list(message.parameters or []))
        except WhatsAppApiError as exc:
            attempts = (message.attempts or 0) + 1
            if not exc.retryable or attempts >= self._max_attempts:
                logger.warning("WhatsApp message %s discarded after %s attempt(s): %s", message.message_key, attempts, exc)
                messages.mark_discarded(message, str(exc))
                return "discarded"
            messages.mark_retry(message, str(exc), now + retry_delay(attempts))
            return "retried"
        messages.mark_accepted(message, wa_id)
        return "sent"
