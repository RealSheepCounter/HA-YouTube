from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import YouTubeCastEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([AutoplaySwitch(entry.runtime_data)])


class AutoplaySwitch(YouTubeCastEntity, SwitchEntity):
    _attr_name = "Autoplay"
    _attr_unique_id = "youtube_cast_autoplay"
    _attr_icon = "mdi:play-box-multiple"

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("autoplay"))

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.control("autoplay", True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.control("autoplay", False)
