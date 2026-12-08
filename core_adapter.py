"""The only module of the plugin that touches ZenShop internals (unit of work, settings, orders)."""

from typing import Any, Optional

from app.core.collaborators import get_plugin_manager, order_details_for
from app.core.config import settings
from app.core.exceptions import EntityNotFoundError
from app.core.uow import SqlAlchemyUnitOfWork
from app.plugins.meta_whatsapp.config import MetaWhatsAppConfig, StoreDefaults
from app.plugins.meta_whatsapp.dialing import dialing_prefix
from app.services.tax.settings import tax_settings_of

PLUGIN_ID = "meta_whatsapp"


def public_base_url() -> str:
    return str(settings.PUBLIC_BASE_URL).rstrip("/")


def store_config(store: Any) -> MetaWhatsAppConfig:
    """Plugin configuration of ``store``: empty settings follow its tax country and default language."""
    defaults = StoreDefaults(
        country_code=dialing_prefix(tax_settings_of(store).base_country),
        language=str(getattr(store, "default_locale", None) or ""),
    )
    return MetaWhatsAppConfig.from_settings(getattr(store, "extra_settings", None) or {}, defaults)


class CoreWhatsAppGateway:
    """Implements ``IWhatsAppGateway`` on the core unit of work."""

    def unit_of_work(self) -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork()

    def enabled(self, uow: Any) -> bool:
        return get_plugin_manager().is_enabled(PLUGIN_ID, session=uow.session)

    def _store(self, uow: Any) -> Any:
        return uow.settings.get_settings(1)

    def config(self, uow: Any) -> MetaWhatsAppConfig:
        return store_config(self._store(uow))

    def store_currency(self, uow: Any) -> str:
        return str(getattr(self._store(uow), "currency", None) or "EUR")

    def order(self, uow: Any, order_id: int) -> Optional[Any]:
        try:
            return order_details_for(uow)(order_id)
        except EntityNotFoundError:
            return None
