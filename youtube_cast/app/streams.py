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
import shutil
import tempfile
import time

import aiohttp

from .accounts import Accounts
from .settings import DATA_DIR, PORT, Settings
from .youtube import thumb

_LOGGER = logging.getLogger(__name__)

CHUNK = 10 * 1024 * 1024
CACHE_SECONDS = 3600
VIDEO = {
    "vp9": "bestvideo[vcodec~='^(vp9|vp09)'][height<={h}]",
    "av1": "bestvideo[vcodec^=av01][height<={h}]",
    "h264": "bestvideo[vcodec^=avc1][height<={h}]",
}
AUDIO = {"vp9": "bestaudio[acodec=opus]", "av1": "bestaudio[acodec=opus]", "h264": "bestaudio[ext=m4a]"}
FALLBACK_ORDER = {"vp9": ["vp9", "h264"], "av1": ["av1", "vp9", "h264"], "h264": ["h264", "vp9"]}


def format_string(quality: str, codec: str) -> str:
    """Preferred codec at the chosen height, then the fallbacks, then anything."""
    h = int(quality)
    parts = [f"{VIDEO[c].format(h=h)}+{AUDIO[c]}" for c in FALLBACK_ORDER[codec]]
    parts += [f"bestvideo[height<={h}]+bestaudio", f"best[height<={h}]", "best"]
    return "/".join(parts)


def short_codec(vcodec: str) -> str:
    v = (vcodec or "").lower()
    if v.startswith(("vp9", "vp09")):
        return "VP9"
    if v.startswith("av01"):
        return "AV1"
    if v.startswith("avc1"):
        return "H.264"
    return v.split(".")[0].upper() or "?"


AUTH_HINTS = ("sign in", "age-restricted", "confirm your age", "bot", "login",
              "members", "private")


def _private_copy(path: str) -> str:
    """A throwaway copy of an account's cookies for yt-dlp. yt-dlp saves the
    cookies it receives back into the file; doing that to the real one gave
    the session a second, diverging owner, and Google signed it out."""
    tmpdir = os.path.join(tempfile.gettempdir(), "ytc-cookies")
    os.makedirs(tmpdir, mode=0o700, exist_ok=True)
    now = time.time()
    for name in os.listdir(tmpdir):   # copies from earlier extractions
        old = os.path.join(tmpdir, name)
        try:
            if now - os.path.getmtime(old) > 600:
                os.remove(old)
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(suffix=".txt", dir=tmpdir)
    os.close(fd)
    shutil.copyfile(path, tmp)
    return tmp


class _YtdlpLog:
    """Send yt-dlp's warnings to the add-on log (they explain throttling,
    PO-token and signature problems)."""

    def __init__(self, collect: list | None = None):
        self.collect = collect

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            return

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        _LOGGER.warning("yt-dlp: %s", msg)
        if self.collect is not None:
            self.collect.append(msg)

    def error(self, msg: str) -> None:
        _LOGGER.error("yt-dlp: %s", msg)
        if self.collect is not None:
            self.collect.append(msg)


def _needs_auth(message: str) -> bool:
    m = message.lower()
    return any(h in m for h in AUTH_HINTS)


class Resolver:
    def __init__(self, settings: Settings, accounts: Accounts) -> None:
        self.settings = settings
        self.accounts = accounts
        self._cache: dict[tuple, tuple[float, dict]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def resolve(self, video_id: str, quality: str | None = None,
                      codec: str | None = None) -> dict:
        quality = quality or self.settings["quality"]
        codec = codec or self.settings.device()["codec"]
        key = (video_id, quality, codec)
        lock = self._locks.setdefault(video_id, asyncio.Lock())
        async with lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < CACHE_SECONDS:
                return hit[1]
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, self._extract, video_id, quality, codec)
            self._cache[key] = (time.time(), res)
            return res

    def forget(self, video_id: str) -> None:
        for key in [k for k in self._cache if k[0] == video_id]:
            del self._cache[key]

    def _extract(self, video_id: str, quality: str, codec: str) -> dict:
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
        best_low: dict | None = None
        for n, cookiefile in enumerate(attempts):
            try:
                res = self._run(video_id, cookiefile, quality, codec)
            except DownloadError as exc:
                error = exc
                if cookiefile is None and not _needs_auth(str(exc)):
                    break
                continue
            # Signed out, YouTube sometimes only hands out low-resolution
            # formats. If so, and a playback account exists, try it as well.
            low = (res.get("height") or 0) < min(int(quality), 720)
            if low and cookiefile is None and n + 1 < len(attempts):
                _LOGGER.warning("Only %sp available signed out for %s, trying the playback account",
                                res.get("height"), video_id)
                best_low = res
                continue
            if best_low and (best_low.get("height") or 0) >= (res.get("height") or 0):
                res = best_low
            name = self.accounts.info()["playback"].get("name") or "playback account"
            if cookiefile and n > 0:
                res["account_note"] = f"YouTube required a sign-in, so this played with {name}"
            elif cookiefile:
                res["account_note"] = f"Played with {name} (set to always use it)"
            elif cookie:
                res["account_note"] = "Played without an account (YouTube didn't ask for one)"
            else:
                res["account_note"] = "Played without an account (no playback account set up)"
            res["account_name"] = name if cookiefile else None
            return res
        if best_low:
            best_low["account_note"] = "Played without an account (low resolution was all YouTube offered)"
            best_low["account_name"] = None
            return best_low
        message = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)*", "", str(error or "Unknown error"))
        raise RuntimeError(message.split("\n")[0])

    def _opts(self, cookiefile: str | None, log: _YtdlpLog | None = None) -> dict:
        opts = {
            "quiet": True,
            "no_warnings": False,
            "logger": log or _YtdlpLog(),
            "skip_download": True,
            "noplaylist": True,
            "cachedir": str(DATA_DIR / "yt-dlp-cache"),
            "js_runtimes": {"node": {}},
        }
        pot_url = os.environ.get("BGUTIL_URL")
        if pot_url:
            opts["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [pot_url]}}
        if cookiefile:
            opts["cookiefile"] = _private_copy(cookiefile)
        return opts

    def diagnose(self, video_id: str = "aqz-KE-bpKQ") -> list[dict]:
        """What YouTube offers for one video, signed out and with the playback
        account: best height per codec, plus every yt-dlp warning."""
        from yt_dlp import YoutubeDL

        results = []
        modes = [("Signed out", None)]
        if self.accounts.has("playback"):
            name = self.accounts.info()["playback"].get("name") or "playback account"
            modes.append((f"Playback account ({name})", self.accounts.cookie_file("playback")))
        for label, cookiefile in modes:
            warnings: list[str] = []
            row = {"mode": label, "best": {}, "warnings": warnings, "error": None}
            t0 = time.monotonic()
            try:
                opts = self._opts(cookiefile, _YtdlpLog(warnings))
                opts["format"] = "best"
                with YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
                for f in info.get("formats") or []:
                    if not f.get("height") or (f.get("vcodec") or "none") == "none":
                        continue
                    c = short_codec(f.get("vcodec") or "")
                    if "m3u8" in (f.get("protocol") or ""):
                        c += " (HLS)"
                    row["best"][c] = max(row["best"].get(c, 0), f["height"])
            except Exception as exc:  # noqa: BLE001 - shown to the user
                row["error"] = str(exc).split("\n")[0]
            row["seconds"] = round(time.monotonic() - t0, 1)
            results.append(row)
        return results

    def _run(self, video_id: str, cookiefile: str | None, quality: str, codec: str) -> dict:
        from yt_dlp import YoutubeDL

        opts = {
            "quiet": True,
            "no_warnings": False,
            "logger": _YtdlpLog(),
            "skip_download": True,
            "noplaylist": True,
            "format": format_string(quality, codec),
            "cachedir": str(DATA_DIR / "yt-dlp-cache"),
            "js_runtimes": {"node": {}},
        }
        pot_url = os.environ.get("BGUTIL_URL")
        if pot_url:
            opts["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [pot_url]}}
        if cookiefile:
            opts["cookiefile"] = _private_copy(cookiefile)

        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)

        formats = info.get("requested_formats") or [info]
        if info.get("is_live"):
            # Live: one HLS playlist with video AND audio together (the TV
            # plays it directly). yt-dlp would otherwise pick separate
            # video-only and audio-only playlists.
            muxed = [f for f in info.get("formats") or []
                     if "m3u8" in (f.get("protocol") or "")
                     and (f.get("vcodec") or "none") != "none" and (f.get("acodec") or "none") != "none"]
            fit = [f for f in muxed if (f.get("height") or 0) <= int(quality)] or muxed
            if fit:
                formats = [max(fit, key=lambda f: ((f.get("height") or 0), f.get("fps") or 0,
                                                   f.get("tbr") or 0))]
        inputs = [{
            "url": f["url"],
            "headers": f.get("http_headers") or {},
            "size": f.get("filesize"),
            "protocol": f.get("protocol") or "https",
            "vcodec": f.get("vcodec"), "acodec": f.get("acodec"),
            "width": f.get("width"), "height": f.get("height"), "tbr": f.get("tbr"),
        } for f in formats]
        hls = any("m3u8" in i["protocol"] for i in inputs)
        vcodec = (formats[0].get("vcodec") or "").lower()
        acodec = (formats[-1].get("acodec") or "").lower()
        webm = not hls and vcodec.startswith(("vp9", "vp09", "av01")) and acodec.startswith("opus")
        kbps = sum(float(f.get("tbr") or 0) for f in formats)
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
            "fps": formats[0].get("fps"),
            "codec": short_codec(vcodec),
            "kbps": round(kbps) if kbps else None,
            "quality": quality,
            "requested_codec": codec,
            "used_account": bool(cookiefile),
        }


def ffmpeg_args(token: str, res: dict, start: float, audio_delay_ms: int = 0) -> list[str]:
    """audio_delay_ms > 0 plays audio later, < 0 plays it earlier (separate streams only)."""
    # NOTE: callers pass a `start` that is exactly a video keyframe (see
    # keyframe_before). Video can only start at a keyframe; if audio started
    # anywhere else, MP4/WebM would put them seconds apart.
    #
    # Audio delay is applied by starting the audio input earlier/later than
    # the video (fragmented MP4 drops -itsoffset, so that can't be used).
    # Only when audio would have to start before 0 is it padded instead.
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    two = len(res["inputs"]) > 1
    seekable = not res["live"] and not res["hls"]
    delay = audio_delay_ms / 1000 if two and seekable else 0.0
    vstart = start if start > 0 and not res["live"] else 0.0
    webm = res["ext"] == "webm"
    # WebM honours -itsoffset; seeking its audio separately is imprecise.
    astart = vstart if webm else vstart - delay
    pad = 0.0
    if astart < 0:
        pad, astart = -astart, 0.0
    for idx, inp in enumerate(res["inputs"]):
        if res["hls"]:
            hdrs = "".join(f"{k}: {v}\r\n" for k, v in inp["headers"].items())
            if hdrs:
                args += ["-headers", hdrs]
            src = inp["url"]
        else:
            src = f"http://127.0.0.1:{PORT}/raw/{token}/{idx}"
        at = astart if (two and idx == 1) else vstart
        if webm and delay and ((idx == 1 and delay > 0) or (idx == 0 and delay < 0)):
            args += ["-itsoffset", f"{abs(delay):.3f}"]
        if at > 0:
            args += ["-ss", f"{at:.3f}"]
        args += ["-i", src]
    if two:
        args += ["-map", "0:v:0", "-map", "1:a:0"]
    if two and pad and not webm:
        # MP4 can't start audio late with -c copy: pad it with silence.
        ms = int(round(pad * 1000))
        args += ["-c:v", "copy", "-af", f"adelay={ms}:all=1", "-c:a", "aac", "-b:a", "256k"]
    else:
        args += ["-c", "copy"]
    # never let one stream run ahead of the other in the output
    args += ["-max_interleave_delta", "0"]
    if webm:
        args += ["-f", "webm"]
    else:
        args += ["-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof"]
    return args + ["pipe:1"]


def keyframe_cmd(source: str, start: float, ffmpeg: str = "ffmpeg") -> list[str]:
    """ffmpeg command printing the first video packet after seeking to `start`,
    which is the keyframe at or before it."""
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-ss", f"{start:.3f}", "-i", source, "-map", "0:v:0", "-c", "copy",
            "-frames:v", "1", "-copyts", "-f", "framecrc", "-"]


def parse_keyframe(output: str) -> float | None:
    tb = None
    for line in output.splitlines():
        if line.startswith("#tb 0:"):
            n, d = line.split(":", 1)[1].strip().split("/")
            tb = int(n) / int(d)
        elif line[:1].isdigit() and tb:
            return int(line.split(",")[2]) * tb
    return None


async def keyframe_before(token: str, res: dict, start: float) -> float | None:
    """The video keyframe at or before `start`. Seeking audio AND video to
    exactly this point is what keeps them in sync after a seek."""
    if start <= 0 or res["hls"] or res["live"]:
        return None
    proc = await asyncio.create_subprocess_exec(
        *keyframe_cmd(f"http://127.0.0.1:{PORT}/raw/{token}/0", start),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 10)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    k = parse_keyframe(out.decode())
    return k if k is not None and start - 30 <= k <= start + 0.05 else None


async def probe_size(session: aiohttp.ClientSession, inp: dict) -> int | None:
    headers = {**inp["headers"], "Range": "bytes=0-0"}
    async with session.get(inp["url"], headers=headers) as r:
        m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
        return int(m.group(1)) if m else None
