"""Turning a video ID into something a Cast TV can play, with no ads.

1. yt-dlp finds the raw video + audio streams on YouTube's servers.
2. /raw/<token>/<n> proxies each stream with Range support, fetching from
   YouTube in 10 MB chunks (big unchunked requests get throttled).
3. /stream/<token>.<ext> runs ffmpeg to join video + audio into one
   fragmented MP4/WebM without re-encoding, which the Cast player plays.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time

import aiohttp

from .accounts import Accounts
from .settings import DATA_DIR, PORT, Settings
from .youtube import thumb

_LOGGER = logging.getLogger(__name__)

CHUNK = 10 * 1024 * 1024
CACHE_SECONDS = 3600
VP9 = "[vcodec~='^(vp9|vp09)']"
FORMATS = {
    "720": "bestvideo[vcodec^=avc1][height<=720]+bestaudio[ext=m4a]/best[height<=720]/best",
    "1080": "bestvideo[vcodec^=avc1][height<=1080]+bestaudio[ext=m4a]/best[height<=1080]/best",
    "1440": (f"bestvideo{VP9}[height<=1440]+bestaudio[acodec=opus]"
             "/bestvideo[vcodec^=avc1][height<=1080]+bestaudio[ext=m4a]/best"),
    "2160": (f"bestvideo{VP9}[height<=2160]+bestaudio[acodec=opus]"
             "/bestvideo[vcodec^=avc1][height<=1080]+bestaudio[ext=m4a]/best"),
}
AUTH_HINTS = ("sign in", "age", "bot", "login", "members", "private")


def _needs_auth(message: str) -> bool:
    m = message.lower()
    return any(h in m for h in AUTH_HINTS)


class Resolver:
    def __init__(self, settings: Settings, accounts: Accounts) -> None:
        self.settings = settings
        self.accounts = accounts
        self._cache: dict[tuple[str, str], tuple[float, dict]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def resolve(self, video_id: str) -> dict:
        key = (video_id, self.settings["quality"])
        lock = self._locks.setdefault(video_id, asyncio.Lock())
        async with lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < CACHE_SECONDS:
                return hit[1]
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, self._extract, video_id)
            self._cache[key] = (time.time(), res)
            return res

    def forget(self, video_id: str) -> None:
        for key in [k for k in self._cache if k[0] == video_id]:
            del self._cache[key]

    def _extract(self, video_id: str) -> dict:
        from yt_dlp.utils import DownloadError

        mode = self.settings["playback_account_mode"]
        cookie = str(self.accounts.cookie_file("playback")) if self.accounts.has("playback") else None
        if mode == "always" and cookie:
            attempts = [cookie]
        elif mode == "never" or not cookie:
            attempts = [None]
        else:
            attempts = [None, cookie]

        error: Exception | None = None
        for cookiefile in attempts:
            try:
                return self._run(video_id, cookiefile)
            except DownloadError as exc:
                error = exc
                if cookiefile is None and not _needs_auth(str(exc)):
                    break
        message = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)*", "", str(error or "Unknown error"))
        raise RuntimeError(message.split("\n")[0])

    def _run(self, video_id: str, cookiefile: str | None) -> dict:
        from yt_dlp import YoutubeDL

        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "format": FORMATS[self.settings["quality"]],
            "cachedir": str(DATA_DIR / "yt-dlp-cache"),
            "js_runtimes": {"node": {}},
        }
        pot_url = os.environ.get("BGUTIL_URL")
        if pot_url:
            opts["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [pot_url]}}
        if cookiefile:
            opts["cookiefile"] = cookiefile

        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)

        formats = info.get("requested_formats") or [info]
        inputs = [{
            "url": f["url"],
            "headers": f.get("http_headers") or {},
            "size": f.get("filesize"),
            "protocol": f.get("protocol") or "https",
        } for f in formats]
        hls = any("m3u8" in i["protocol"] for i in inputs)
        vcodec = (formats[0].get("vcodec") or "").lower()
        acodec = (formats[-1].get("acodec") or "").lower()
        webm = not hls and vcodec.startswith(("vp9", "vp09")) and acodec.startswith("opus")
        return {
            "id": video_id,
            "title": info.get("title") or video_id,
            "channel": info.get("channel") or info.get("uploader") or "",
            "channel_id": info.get("channel_id") or "",
            "duration": float(info.get("duration") or 0),
            "thumb": thumb(video_id, "hqdefault"),
            "live": bool(info.get("is_live")),
            "inputs": inputs,
            "hls": hls,
            "ext": "webm" if webm else "mp4",
            "height": formats[0].get("height"),
            "used_account": bool(cookiefile),
        }


def ffmpeg_args(token: str, res: dict, start: float) -> list[str]:
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    for idx, inp in enumerate(res["inputs"]):
        if res["hls"]:
            hdrs = "".join(f"{k}: {v}\r\n" for k, v in inp["headers"].items())
            if hdrs:
                args += ["-headers", hdrs]
            src = inp["url"]
        else:
            src = f"http://127.0.0.1:{PORT}/raw/{token}/{idx}"
        if start > 0 and not res["live"]:
            args += ["-ss", f"{start:.2f}"]
        args += ["-i", src]
    if len(res["inputs"]) > 1:
        args += ["-map", "0:v:0", "-map", "1:a:0"]
    args += ["-c", "copy"]
    if res["ext"] == "webm":
        args += ["-f", "webm"]
    else:
        args += ["-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof"]
    return args + ["pipe:1"]


async def probe_size(session: aiohttp.ClientSession, inp: dict) -> int | None:
    headers = {**inp["headers"], "Range": "bytes=0-0"}
    async with session.get(inp["url"], headers=headers) as r:
        m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
        return int(m.group(1)) if m else None
