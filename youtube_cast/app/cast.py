"""Google Cast discovery and control, built in (no Home Assistant entities)."""
from __future__ import annotations

import asyncio
import logging
import socket
from typing import Callable

import pychromecast
import zeroconf
from pychromecast.controllers.media import MediaStatusListener
from pychromecast.controllers.receiver import CastStatusListener
from pychromecast.discovery import CastBrowser, SimpleCastListener

_LOGGER = logging.getLogger(__name__)


class _MediaListener(MediaStatusListener):
    def __init__(self, mgr: "CastManager") -> None:
        self.mgr = mgr

    def new_media_status(self, status) -> None:
        self.mgr.loop.call_soon_threadsafe(self.mgr._media_status, status)

    def load_media_failed(self, queue_item_id, error_code) -> None:
        self.mgr.loop.call_soon_threadsafe(self.mgr._load_failed, error_code)


class _CastListener(CastStatusListener):
    def __init__(self, mgr: "CastManager") -> None:
        self.mgr = mgr

    def new_cast_status(self, status) -> None:
        self.mgr.volume = status.volume_level
        self.mgr.muted = status.volume_muted


class CastManager:
    def __init__(self, loop: asyncio.AbstractEventLoop,
                 on_media_status: Callable, on_load_failed: Callable) -> None:
        self.loop = loop
        self._on_media_status = on_media_status
        self._on_load_failed = on_load_failed
        self.zconf: zeroconf.Zeroconf | None = None
        self.browser: CastBrowser | None = None
        self.cast: pychromecast.Chromecast | None = None
        self.uuid: str | None = None
        self.volume: float | None = None
        self.muted = False
        self._connect_lock = asyncio.Lock()

    def start(self) -> None:
        self.zconf = zeroconf.Zeroconf()
        noop = lambda *a: None  # noqa: E731
        self.browser = CastBrowser(SimpleCastListener(noop, noop, noop), self.zconf)
        self.browser.start_discovery()

    def stop(self) -> None:
        if self.browser:
            self.browser.stop_discovery()
        if self.cast:
            self.cast.disconnect(timeout=2)

    def _info(self, uuid: str):
        for key, info in (self.browser.devices if self.browser else {}).items():
            if str(key) == uuid:
                return info
        return None

    def devices(self) -> list[dict]:
        out = []
        for info in (self.browser.devices if self.browser else {}).values():
            out.append({
                "uuid": str(info.uuid),
                "name": info.friendly_name,
                "model": info.model_name,
                "manufacturer": info.manufacturer,
                "host": info.host,
                "type": info.cast_type,
            })
        return sorted(out, key=lambda d: (d["type"] != "cast", d["name"].lower()))

    @property
    def connected(self) -> bool:
        return bool(self.cast and self.cast.socket_client.is_connected)

    @property
    def host(self) -> str | None:
        return self.cast.cast_info.host if self.cast else None

    async def connect(self, uuid: str, wait: float = 15) -> None:
        async with self._connect_lock:
            if self.cast and self.uuid == uuid:
                return
            info = None
            for _ in range(int(wait * 2)):
                info = self._info(uuid)
                if info:
                    break
                await asyncio.sleep(0.5)
            if not info:
                raise RuntimeError("That TV wasn't found on the network. Is it on?")

            def _connect():
                cc = pychromecast.get_chromecast_from_cast_info(info, self.zconf)
                cc.wait(timeout=15)
                return cc

            cc = await self.loop.run_in_executor(None, _connect)
            cc.media_controller.register_status_listener(_MediaListener(self))
            cc.register_status_listener(_CastListener(self))
            old, self.cast, self.uuid = self.cast, cc, uuid
            if old:
                await self.loop.run_in_executor(None, lambda: old.disconnect(timeout=2))
            _LOGGER.info("Connected to %s", info.friendly_name)

    async def disconnect(self) -> None:
        if self.cast:
            old, self.cast, self.uuid = self.cast, None, None
            await self.loop.run_in_executor(None, lambda: old.disconnect(timeout=2))

    def local_ip_for_tv(self) -> str:
        """The IP of this machine on the route to the TV."""
        target = self.host or "8.8.8.8"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target, 8009))
            return s.getsockname()[0]

    # -- media control -----------------------------------------------------
    def _media_status(self, status) -> None:
        self._on_media_status(status)

    def _load_failed(self, error_code) -> None:
        self._on_load_failed(error_code)

    async def _run(self, fn) -> None:
        if not self.cast:
            raise RuntimeError("No TV connected")
        await self.loop.run_in_executor(None, fn)

    async def play(self, url: str, content_type: str, title: str, subtitle: str,
                   image: str, duration: float, live: bool) -> None:
        mc = self.cast.media_controller if self.cast else None
        if not mc:
            raise RuntimeError("No TV connected")
        metadata = {
            "metadataType": 0,
            "title": title,
            "subtitle": subtitle,
            "images": [{"url": image}],
        }
        media_info = {"duration": duration} if duration and not live else {}
        if "mpegurl" in content_type.lower():
            # YouTube's live HLS uses MPEG-TS segments
            media_info.update({"hlsSegmentFormat": "ts_aac", "hlsVideoSegmentFormat": "mpeg2_ts"})
        media_info = media_info or None
        await self._run(lambda: mc.play_media(
            url, content_type, title=title, thumb=image,
            stream_type="LIVE" if live else "BUFFERED",
            metadata=metadata, media_info=media_info,
        ))

    async def pause(self) -> None:
        await self._run(lambda: self.cast.media_controller.pause())

    async def resume(self) -> None:
        await self._run(lambda: self.cast.media_controller.play())

    async def stop_media(self) -> None:
        await self._run(lambda: self.cast.media_controller.stop())

    async def set_volume(self, level: float) -> None:
        await self._run(lambda: self.cast.set_volume(max(0.0, min(1.0, level))))
