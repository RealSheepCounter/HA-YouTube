from __future__ import annotations

from homeassistant.components.media_player import (
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import YouTubeCastEntity

STATES = {
    "playing": MediaPlayerState.PLAYING,
    "paused": MediaPlayerState.PAUSED,
    "buffering": MediaPlayerState.BUFFERING,
    "loading": MediaPlayerState.BUFFERING,
    "countdown": MediaPlayerState.IDLE,
    "idle": MediaPlayerState.IDLE,
}
MODES = {
    MediaPlayerEnqueue.ADD: "queue",
    MediaPlayerEnqueue.NEXT: "next",
    MediaPlayerEnqueue.PLAY: "now",
    MediaPlayerEnqueue.REPLACE: "now",
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([YouTubeCastPlayer(entry.runtime_data)])


class YouTubeCastPlayer(YouTubeCastEntity, MediaPlayerEntity):
    _attr_name = None
    _attr_unique_id = "youtube_cast_player"
    _attr_media_content_type = MediaType.VIDEO
    _attr_media_image_remotely_accessible = True
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.MEDIA_ENQUEUE
    )

    @property
    def _d(self) -> dict:
        return self.coordinator.data or {}

    @property
    def _cur(self) -> dict:
        return self._d.get("current") or {}

    @property
    def state(self) -> MediaPlayerState:
        if not self._d.get("device", {}).get("uuid"):
            return MediaPlayerState.OFF
        return STATES.get(self._d.get("status"), MediaPlayerState.IDLE)

    @property
    def media_content_id(self):
        return self._cur.get("id")

    @property
    def media_title(self):
        return self._cur.get("title")

    @property
    def media_artist(self):
        return self._cur.get("channel")

    @property
    def media_image_url(self):
        vid = self._cur.get("id")
        return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else None

    @property
    def media_duration(self):
        return int(self._d.get("duration") or 0) or None

    @property
    def media_position(self):
        return int(self._d.get("position") or 0) if self._cur else None

    @property
    def media_position_updated_at(self):
        return self.coordinator.updated_at if self._cur else None

    @property
    def volume_level(self):
        return self._d.get("volume")

    @property
    def extra_state_attributes(self) -> dict:
        nxt = self._d.get("up_next") or {}
        return {
            "tv": self._d.get("device", {}).get("name"),
            "autoplay": self._d.get("autoplay"),
            "up_next": nxt.get("title"),
            "queue_length": len(self._d.get("queue") or []),
        }

    async def async_media_play(self) -> None:
        await self.coordinator.control("resume")

    async def async_media_pause(self) -> None:
        await self.coordinator.control("pause")

    async def async_media_stop(self) -> None:
        await self.coordinator.control("stop")

    async def async_media_next_track(self) -> None:
        await self.coordinator.control("next")

    async def async_media_previous_track(self) -> None:
        await self.coordinator.control("previous")

    async def async_media_seek(self, position: float) -> None:
        await self.coordinator.control("seek", position)

    async def async_set_volume_level(self, volume: float) -> None:
        await self.coordinator.control("volume", volume)

    async def async_play_media(self, media_type, media_id: str,
                               enqueue: MediaPlayerEnqueue | None = None, **kwargs) -> None:
        await self.coordinator.play(media_id, MODES.get(enqueue, "now"))
