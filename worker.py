"""Background sending thread: woken when a message is queued, and every few minutes for retries."""

import logging
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 300
BATCH_SIZE = 50


class BackgroundSender:
    def __init__(
        self,
        flush: Callable[[int], Any],
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        thread_factory: Callable[..., threading.Thread] = threading.Thread,
    ):
        self._flush = flush
        self._interval = interval_seconds
        self._thread_factory = thread_factory
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def kick(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = self._thread_factory(target=self._loop, name="meta-whatsapp-outbox", daemon=True)
                self._thread.start()
        self._wake.set()

    def _loop(self) -> None:
        while True:
            self.run_once()
            self._wake.wait(timeout=self._interval)
            self._wake.clear()

    def run_once(self) -> None:
        try:
            while True:
                stats = self._flush(BATCH_SIZE)
                handled = (stats.sent + stats.retried + stats.discarded) if stats else 0
                if handled < BATCH_SIZE:
                    return
        except Exception as exc:  # the thread must survive database or network errors
            logger.error("WhatsApp message delivery failed: %s", exc, exc_info=True)
