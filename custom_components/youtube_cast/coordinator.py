from __future__ import annotations

import logging
from datetime import timedelta

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
TIMEOUT = aiohttp.ClientTimeout(total=30)


class YouTubeCastCoordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass: HomeAssistant, url: str) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(seconds=2))
        self.url = url.rstrip("/")
        self.session = async_get_clientsession(hass)
        self.updated_at = dt_util.utcnow()

    async def _async_update_data(self) -> dict:
        try:
            async with self.session.get(f"{self.url}/api/state",
                                        timeout=aiohttp.ClientTimeout(total=5)) as r:
                r.raise_for_status()
                data = await r.json()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"YouTube Cast add-on not reachable: {err}") from err
        self.updated_at = dt_util.utcnow()
        return data

    async def _post(self, path: str, body: dict) -> None:
        try:
            async with self.session.post(f"{self.url}{path}", json=body, timeout=TIMEOUT) as r:
                data = await r.json(content_type=None)
                if r.status >= 400:
                    raise HomeAssistantError(data.get("error", f"HTTP {r.status}"))
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"YouTube Cast add-on not reachable: {err}") from err
        await self.async_request_refresh()

    async def control(self, action: str, value=None) -> None:
        await self._post("/api/control", {"action": action, "value": value})

    async def play(self, url: str, mode: str = "now") -> None:
        await self._post("/api/play", {"url": url, "mode": mode})
