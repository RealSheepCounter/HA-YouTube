from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import YouTubeCastCoordinator


class YouTubeCastEntity(CoordinatorEntity[YouTubeCastCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: YouTubeCastCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "addon")},
            name="YouTube Cast",
            manufacturer="YouTube Cast add-on",
        )
