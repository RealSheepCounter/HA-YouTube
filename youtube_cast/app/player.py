"""Queue, autoplay, seeking and SponsorBlock."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time

import aiohttp

from .cast import CastManager
from .settings import PORT, Settings
from .streams import Resolver
from .youtube import YouTube, make_item, thumb

_LOGGER = logging.getLogger(__name__)
SPONSORBLOCK = "https://sponsor.ajay.app/api/skipSegments"
LABELS = {
    "sponsor": "sponsor", "selfpromo": "self-promotion", "interaction": "subscribe reminder",
    "intro": "intro", "outro": "outro", "preview": "preview",
    "music_offtopic": "non-music section", "filler": "filler",
}


class Player:
    def __init__(self, settings: Settings, resolver: Resolver, yt: YouTube,
                 session: aiohttp.ClientSession) -> None:
        self.settings = settings
        self.resolver = resolver
        self.yt = yt
        self.session = session
        self.cast: CastManager | None = None

        self.queue: list[dict] = []
        self.index = -1
        self.streams: dict[str, dict] = {}  # token -> resolved stream
        self.token: str | None = None
        self.current: dict | None = None    # resolved info for the playing video
        self.content_id: str | None = None  # the exact URL we last loaded
        self.offset = 0.0                   # where the loaded stream starts
        self.status = None
        self.last_pos = 0.0
        self.loading = False
        self.error: str | None = None
        self.toast: tuple[float, str] | None = None
        self.up_next: dict | None = None
        self.segments: list[dict] = []
        self.skipped: set[str] = set()
        self.played: set[str] = set()
        self.countdown_until: float | None = None
        self.countdown_item: dict | None = None
        self.autoplay = settings["autoplay"]
        self._advance_task: asyncio.Task | None = None
        self._resume_attempts = 0
        self._fallback_tried = False
        self._tick_task: asyncio.Task | None = None

    def start(self) -> None:
        self._tick_task = asyncio.get_running_loop().create_task(self._tick())

    # ---- helpers -------------------------------------------------------------
    def say(self, message: str) -> None:
        self.toast = (time.time(), message)

    def _ours(self, status=None) -> bool:
        status = status or self.status
        return bool(status and self.token and status.content_id
                    and self.token in status.content_id)

    def position(self) -> float:
        if not self._ours():
            return self.last_pos
        st = self.status
        t = getattr(st, "adjusted_current_time", None)
        if t is None:
            t = st.current_time or 0
        return self.offset + (t or 0)

    def player_state(self) -> str:
        if self.loading:
            return "loading"
        if self.countdown_until:
            return "countdown"
        if not self._ours():
            return "idle"
        return {"PLAYING": "playing", "PAUSED": "paused",
                "BUFFERING": "buffering"}.get(self.status.player_state, "idle")

    def _stream_host(self) -> str:
        return self.settings["stream_host"] or self.cast.local_ip_for_tv()

    async def _ensure_tv(self) -> None:
        uuid = self.settings["device_uuid"]
        if not uuid:
            raise RuntimeError("Pick your TV in Settings first.")
        await self.cast.connect(uuid)

    # ---- playback --------------------------------------------------------------
    async def _load(self, index: int, start: float = 0.0, new: bool = True) -> None:
        self._cancel_countdown()
        self.index = index
        item = self.queue[index]
        self.loading = True
        self.error = None
        try:
            await self._ensure_tv()
            res = await self.resolver.resolve(item["id"])
            item.update({k: res[k] for k in ("title", "channel", "channel_id")})
            if res["duration"]:
                item["seconds"] = int(res["duration"])
            if new or not self.token:
                self.token = secrets.token_urlsafe(12)
                self.streams = {k: v for k, v in list(self.streams.items())[-2:]}
                self.streams[self.token] = res
                self.current = res
                if new:
                    self.segments, self.skipped, self.up_next = [], set(), None
                    self._resume_attempts = 0
                    self._fallback_tried = False
            self.offset = 0.0 if res["live"] else max(0.0, start)
            self.last_pos = self.offset
            url = (f"http://{self._stream_host()}:{PORT}/stream/{self.token}.{res['ext']}"
                   f"?start={self.offset:.1f}&n={secrets.token_hex(3)}")
            self.content_id = url
            await self.cast.play(
                url, f"video/{res['ext']}", res["title"], res["channel"], res["thumb"],
                max(0.0, res["duration"] - self.offset), res["live"],
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.exception("Could not play %s", item.get("id"))
            self.error = str(exc)
            self.say(f"Couldn't play: {exc}")
            return
        finally:
            self.loading = False
        if new:
            self.played.add(item["id"])
            loop = asyncio.get_running_loop()
            loop.create_task(self._load_segments(item["id"]))
            loop.create_task(self._compute_up_next())

    def _insert_at(self) -> int:
        return self.index + 1 if self.index >= 0 else len(self.queue)

    async def play_now(self, item: dict) -> None:
        pos = self._insert_at()
        self.queue.insert(pos, item)
        await self._load(pos)

    async def play_next(self, item: dict) -> None:
        self.queue.insert(self._insert_at(), item)
        self.say(f"Playing next: {item.get('title') or item['id']}")
        if self.player_state() == "idle" and not self.loading:
            await self._load(self.index + 1 if self.index >= 0 else 0)

    async def enqueue(self, item: dict) -> None:
        self.queue.append(item)
        self.say(f"Added to queue: {item.get('title') or item['id']}")
        if self.player_state() == "idle" and not self.loading and self.index < 0:
            await self._load(len(self.queue) - 1)

    async def next(self) -> None:
        if self.index + 1 < len(self.queue):
            await self._load(self.index + 1)
        else:
            nxt = self.up_next or await self._compute_up_next()
            if nxt:
                self.queue.append(nxt)
                await self._load(len(self.queue) - 1)

    async def previous(self) -> None:
        if self.position() > 5 or self.index <= 0:
            await self.seek(0)
        else:
            await self._load(self.index - 1)

    async def jump(self, index: int) -> None:
        if 0 <= index < len(self.queue):
            await self._load(index)

    def remove(self, index: int) -> None:
        if 0 <= index < len(self.queue) and index != self.index:
            self.queue.pop(index)
            if index < self.index:
                self.index -= 1

    def clear_upcoming(self) -> None:
        self.queue = self.queue[: self.index + 1]

    async def seek(self, seconds: float) -> None:
        if self.index < 0 or not self.current or self.current["live"]:
            return
        dur = self.current["duration"]
        target = max(0.0, min(seconds, dur - 2 if dur else seconds))
        await self._load(self.index, start=target, new=False)

    async def reload(self) -> None:
        """Restart the current video at the same spot with new quality/codec/delay."""
        if self.index < 0 or not self.current:
            return
        pos = 0.0 if self.current["live"] else self.position()
        self.token = None  # forces a fresh lookup with the new settings
        await self._load(self.index, start=pos, new=False)

    def _try_codec_fallback(self) -> bool:
        """If the TV can't play VP9/AV1, switch this TV to H.264 once and retry."""
        cur = self.current
        if (not cur or self._fallback_tried or cur["codec"] == "H.264"
                or self.last_pos > self.offset + 5 or not self.settings["device_uuid"]):
            return False
        self._fallback_tried = True
        self.settings.update_device(self.settings["device_uuid"], {"codec": "h264"})
        self.say(f"Your TV couldn't play {cur['codec']}, switched it to H.264")
        asyncio.get_running_loop().create_task(self.reload())
        return True

    async def pause(self) -> None:
        await self.cast.pause()

    async def resume(self) -> None:
        if self._ours():
            await self.cast.resume()
        elif self.index >= 0:
            await self._load(self.index, start=self.last_pos, new=False)

    async def stop(self) -> None:
        self._cancel_countdown()
        if self._ours():
            await self.cast.stop_media()

    async def set_volume(self, level: float) -> None:
        await self.cast.set_volume(level)

    # ---- Cast events -------------------------------------------------------------
    def on_media_status(self, status) -> None:
        self.status = status
        if not self._ours(status) or status.content_id != self.content_id:
            return
        if status.player_state == "PLAYING":
            self._resume_attempts = 0
        if status.player_state != "IDLE" or self.loading:
            return
        reason = status.idle_reason
        dur = self.current["duration"] if self.current else 0
        live = self.current["live"] if self.current else False
        ended_early = dur and not live and self.last_pos < dur - 20
        if reason in ("FINISHED", "ERROR") and ended_early and self._resume_attempts < 3:
            # The stream dropped mid-video. Pick up where it stopped.
            self._resume_attempts += 1
            _LOGGER.warning("Stream ended early at %.0fs, resuming", self.last_pos)
            if self._resume_attempts == 2:
                self.resolver.forget(self.current["id"])
                self.token = None  # force a fresh stream URL
            asyncio.get_running_loop().create_task(
                self._load(self.index, start=self.last_pos, new=False))
        elif reason == "FINISHED":
            self._schedule_advance()
        elif reason == "ERROR" and self._try_codec_fallback():
            pass
        elif reason == "ERROR":
            self.error = "The TV couldn't play this video."
            self.say(self.error)

    def on_load_failed(self, error_code) -> None:
        if self._try_codec_fallback():
            return
        self.error = f"The TV refused the stream (error {error_code})."
        self.say(self.error)

    # ---- autoplay ----------------------------------------------------------------
    def _schedule_advance(self) -> None:
        if self._advance_task and not self._advance_task.done():
            return
        self._advance_task = asyncio.get_running_loop().create_task(self._advance())

    def _cancel_countdown(self) -> None:
        task = self._advance_task
        if self.countdown_until and task and not task.done() and task is not asyncio.current_task():
            task.cancel()
        self.countdown_until = None
        self.countdown_item = None

    def cancel_countdown(self) -> None:
        self._cancel_countdown()
        self.say("Autoplay cancelled")

    async def _advance(self) -> None:
        if self.index + 1 < len(self.queue):
            await self._load(self.index + 1)
            return
        if not self.autoplay:
            return
        nxt = self.up_next or await self._compute_up_next()
        if not nxt:
            return
        secs = self.settings["countdown"]
        if secs:
            self.countdown_until = time.time() + secs
            self.countdown_item = nxt
            try:
                await asyncio.sleep(secs)
            except asyncio.CancelledError:
                return
            finally:
                self.countdown_until = None
                self.countdown_item = None
        self.queue.append(nxt)
        await self._load(len(self.queue) - 1)

    async def _compute_up_next(self) -> dict | None:
        if self.index < 0:
            return None
        current_id = self.queue[self.index]["id"]
        try:
            data = await self.yt.related(current_id, self.settings["personalize_up_next"])
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Up next lookup failed: %s", exc)
            return None
        if self.index < 0 or self.queue[self.index]["id"] != current_id:
            return None  # something else started meanwhile
        queued = {q["id"] for q in self.queue}
        items = [i for i in data["items"] if not i["is_short"] and not i["is_live"]]
        pick = None
        if data["autoplay"] and data["autoplay"] not in self.played | queued:
            pick = next((i for i in items if i["id"] == data["autoplay"]), None) \
                or make_item(data["autoplay"], "Up next")
        if not pick:
            pick = next((i for i in items if i["id"] not in self.played | queued), None)
        self.up_next = dict(pick) if pick else None
        if self.up_next:
            # Warm the stream cache so the next video starts fast.
            asyncio.get_running_loop().create_task(self._prefetch(self.up_next["id"]))
        return self.up_next

    async def _prefetch(self, video_id: str) -> None:
        try:
            await self.resolver.resolve(video_id)
        except Exception:  # noqa: BLE001
            pass

    # ---- SponsorBlock ------------------------------------------------------------
    async def _load_segments(self, video_id: str) -> None:
        cats = self.settings["sponsorblock"]
        if not cats:
            return
        prefix = hashlib.sha256(video_id.encode()).hexdigest()[:4]  # private lookup
        try:
            async with self.session.get(
                f"{SPONSORBLOCK}/{prefix}",
                params={"categories": json.dumps(cats), "actionTypes": '["skip"]'},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as r:
                if r.status != 200:
                    return
                data = await r.json()
        except Exception:  # noqa: BLE001
            return
        for entry in data:
            if entry.get("videoID") == video_id and self.current and self.current["id"] == video_id:
                self.segments = [
                    {"start": s["segment"][0], "end": s["segment"][1],
                     "category": s["category"], "uuid": s["UUID"]}
                    for s in entry.get("segments", [])
                ]

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(1)
            try:
                if self.player_state() != "playing":
                    continue
                pos = self.position()
                self.last_pos = pos
                for seg in self.segments:
                    if seg["uuid"] in self.skipped:
                        continue
                    if seg["start"] <= pos < seg["end"] - 1:
                        self.skipped.add(seg["uuid"])
                        self.say(f"Skipped {LABELS.get(seg['category'], seg['category'])}")
                        dur = self.current["duration"] if self.current else 0
                        if dur and seg["end"] >= dur - 3:
                            await self.stop()
                            self._schedule_advance()
                        else:
                            await self.seek(seg["end"])
                        break
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Tick failed")

    # ---- state for the UI ---------------------------------------------------------
    def state(self) -> dict:
        cur = self.queue[self.index] if 0 <= self.index < len(self.queue) else None
        upcoming = self.queue[self.index + 1] if self.index + 1 < len(self.queue) else None
        toast = self.toast[1] if self.toast and time.time() - self.toast[0] < 5 else None
        return {
            "status": self.player_state(),
            "device": {
                "uuid": self.settings["device_uuid"],
                "name": self.settings["device_name"],
                "connected": bool(self.cast and self.cast.connected),
            },
            "current": cur,
            "position": round(self.position(), 1),
            "duration": self.current["duration"] if self.current and cur else 0,
            "live": bool(self.current and self.current["live"]),
            "height": self.current.get("height") if self.current else None,
            "stream": ({k: self.current.get(k) for k in ("height", "fps", "codec", "kbps")}
                       if self.current and cur else None),
            "quality": self.settings["quality"],
            "volume": self.cast.volume if self.cast else None,
            "queue": self.queue,
            "index": self.index,
            "autoplay": self.autoplay,
            "up_next": upcoming or (self.up_next if self.autoplay else None),
            "countdown": ({
                "seconds": max(0, round(self.countdown_until - time.time())),
                "item": self.countdown_item,
            } if self.countdown_until else None),
            "segments": self.segments,
            "toast": toast,
            "error": self.error,
        }


def item_from_id(video_id: str) -> dict:
    item = make_item(video_id, "")
    item["thumb"] = thumb(video_id)
    return item
