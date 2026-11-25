"""The only module of the plugin that touches ZenShop internals (unit of work, settings, orders)."""

from typing import Any, Optional

from app.core.collaborators import get_plugin_manager, order_details_for
from app.core.config import settings
from app.core.exceptions import EntityNotFoundError
from app.core.uow import SqlAlchemyUnitOfWork
from app.plugins.meta_whatsapp.config import MetaWhatsAppConfig

PLUGIN_ID = "meta_whatsapp"


def public_base_url() -> str:
    return str(settings.PUBLIC_BASE_URL).rstrip("/")


class CoreWhatsAppGateway:
    """Implements ``IWhatsAppGateway`` on the core unit of work."""

    def unit_of_work(self) -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork()

    def enabled(self, uow: Any) -> bool:
        return get_plugin_manager().is_enabled(PLUGIN_ID, session=uow.session)

    def _store(self, uow: Any) -> Any:
        return uow.settings.get_settings(1)

    def config(self, uow: Any) -> MetaWhatsAppConfig:
        return MetaWhatsAppConfig.from_settings(getattr(self._store(uow), "extra_settings", None) or {})

    def store_currency(self, uow: Any) -> str:
        return str(getattr(self._store(uow), "currency", None) or "EUR")

    def order(self, uow: Any, order_id: int) -> Optional[Any]:
        try:
            return order_details_for(uow)(order_id)
        except EntityNotFoundError:
            return None
