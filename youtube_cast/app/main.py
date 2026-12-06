"""YouTube Cast server: web UI (via HA ingress), JSON API, and stream server."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import deque
from pathlib import Path

import aiohttp
import yarl
from aiohttp import web

from . import browser
from .accounts import SLOTS, Accounts, CookieError, parse_cookies
from .cast import CastManager
from .player import Player, item_from_id
from .settings import DATA_DIR, PORT, SPONSOR_CATEGORIES, Settings
from .streams import Resolver, ffmpeg_args, probe_size
from .youtube import NeedsAccount, YouTube, make_item

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
_LOGGER = logging.getLogger("youtube_cast")

STATIC = Path(__file__).parent / "static"
INGRESS_IP = "172.30.32.2"   # Home Assistant's ingress proxy
LOOPBACK = {"127.0.0.1", "::1"}
DEV = os.environ.get("DEV") == "1"


def _load_admins() -> set[str]:
    """Home Assistant users allowed to change Settings (add-on Configuration
    tab, `admin_users`). Empty = everyone who can open the panel."""
    import json
    try:
        users = json.loads((DATA_DIR / "options.json").read_text()).get("admin_users") or []
    except (OSError, ValueError):
        users = []
    return {str(u).strip().lower() for u in users if str(u).strip()}


ADMINS = _load_admins()
# Paths (and methods) that change accounts, the TV or settings.
LOCKED = (("POST", "/api/devices/"), ("POST", "/api/accounts/"), ("DELETE", "/api/accounts/"),
          ("POST", "/api/signin/"), ("GET", "/vnc/"), ("GET", "/api/diagnostics"))
# Settings anyone may change: hiding categories and channels from their feed.
OPEN_SETTINGS = {"hidden_sections", "hidden_channels"}


def can_edit(request: web.Request) -> bool:
    if not ADMINS:
        return True
    uid = request.headers.get("X-Remote-User-Id")
    if not uid:
        # No HA user: a request from Home Assistant itself (the integration).
        return request.remote in LOOPBACK
    names = {uid, request.headers.get("X-Remote-User-Name", ""),
             request.headers.get("X-Remote-User-Display-Name", "")}
    return bool({n.strip().lower() for n in names if n} & ADMINS)
CHUNK = 2 * 1024 * 1024   # bytes per request to YouTube
PARALLEL = 6              # requests in flight per stream (read-ahead)
VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|live/|embed/)([\w-]{11})|^([\w-]{11})$")


NOVNC = Path("/usr/share/novnc")


def cookie_map(cookies) -> dict[str, str]:
    out: dict[str, str] = {}
    for domain, name, value, _s, _e in cookies:
        if domain.lstrip(".").endswith("youtube.com") or name not in out:
            out[name] = value
    return out


def browser_cookie_text(cookies) -> str:
    from .accounts import to_netscape
    return to_netscape(cookies)


def video_id_from(text: str) -> str | None:
    m = VIDEO_ID_RE.search(text.strip())
    return (m.group(1) or m.group(2)) if m else None


@web.middleware
async def guard(request: web.Request, handler):
    """The UI/API is only reachable through HA ingress (which handles login)
    or from HA itself on this machine. Streams are open on the LAN for the TV,
    but each URL carries a random per-video token."""
    path = request.path
    remote = request.remote or ""
    if path.startswith(("/stream/", "/hls/")):
        return await handler(request)
    if path.startswith("/raw/"):
        if remote not in LOOPBACK:
            raise web.HTTPForbidden()
        return await handler(request)
    if not DEV and remote != INGRESS_IP and remote not in LOOPBACK:
        raise web.HTTPForbidden(text="Open YouTube Cast from the Home Assistant sidebar.")
    if any(request.method == m and path.startswith(p) for m, p in LOCKED) and not can_edit(request):
        return web.json_response({"error": "Only the admins chosen in the add-on's "
                                           "configuration can change this."}, status=403)
    try:
        return await handler(request)
    except NeedsAccount as exc:
        return web.json_response({"error": str(exc), "needs_account": True}, status=401)
    except (ValueError, RuntimeError, CookieError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except aiohttp.ClientError as exc:
        return web.json_response({"error": f"Network error: {exc}"}, status=502)


class App:
    def __init__(self) -> None:
        self.settings = Settings()
        self.accounts = Accounts()
        self.session: aiohttp.ClientSession | None = None
        self.yt: YouTube | None = None
        self.resolver = Resolver(self.settings, self.accounts)
        self.player: Player | None = None
        self.cast: CastManager | None = None
        self.procs: dict[tuple[str, float], set] = {}
        self.browser = browser.BrowserSession()
        self._speed: float | None = None
        self._speed_at = 0.0

    def filter(self, page: dict) -> dict:
        hidden_channels = {c["id"] for c in self.settings["hidden_channels"]}
        hidden_sections = set(self.settings["hidden_sections"])

        def keep(item: dict) -> bool:
            if self.settings["hide_shorts"] and item["is_short"]:
                return False
            return item.get("channel_id") not in hidden_channels

        page["items"] = [i for i in page["items"] if keep(i)]
        if "blocks" in page:
            blocks = []
            for b in page["blocks"]:
                items = [i for i in b["items"] if keep(i)]
                if items:
                    blocks.append({**b, "items": items,
                                   "hidden": b.get("title", "").lower() in hidden_sections})
            page["blocks"] = blocks
        return page

    # ---- lifecycle ---------------------------------------------------------
    async def startup(self, app: web.Application) -> None:
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30))
        self.yt = YouTube(self.session, self.accounts)
        self.player = Player(self.settings, self.resolver, self.yt, self.session)
        self.player.download_mbps = self.download_mbps
        loop = asyncio.get_running_loop()
        self.cast = CastManager(loop, self.player.on_media_status, self.player.on_load_failed)
        self.player.cast = self.cast
        await loop.run_in_executor(None, self.cast.start)
        self.player.start()
        loop.create_task(self._keep_accounts_alive())
        if self.settings["device_uuid"]:
            loop.create_task(self._connect_saved())

    async def _connect_saved(self) -> None:
        try:
            await self.cast.connect(self.settings["device_uuid"], wait=30)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Saved TV not reachable yet: %s", exc)

    async def _keep_accounts_alive(self) -> None:
        """Every 30 min: re-check each sign-in.

        Browser sign-ins: the account's own Chromium profile is the only thing
        that ever renews the session (it opens youtube.com in the background
        every 3 h, or right away if the sign-in stops working). Nothing else
        may rotate those cookies: two owners of one Google session make
        Google sign it out. Pasted cookies have no browser, so for them the
        add-on rotates the cookies itself."""
        await asyncio.sleep(60)
        while True:
            for slot in SLOTS:
                if not self.accounts.has(slot):
                    continue
                try:
                    meta = self.accounts.meta(slot)
                    by_browser = meta.get("method") == "browser" and browser.has_profile(slot)
                    stale = time.time() - meta.get("refreshed", meta.get("added", 0)) > 3 * 3600
                    if by_browser:
                        ok = await self.yt.check(slot)
                        if stale or not ok:
                            await self._refresh_from_browser(slot)
                            await self.yt.check(slot)
                        continue
                    await self.yt.rotate(slot)
                    await self.yt.check(slot)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Account keep-alive failed for %s", slot)
            await asyncio.sleep(30 * 60)

    async def _refresh_from_browser(self, slot: str) -> None:
        cookies = await self.browser.refresh(slot)
        if not cookies:
            return
        try:
            cookies = parse_cookies(browser_cookie_text(cookies))
        except CookieError:
            return
        profile = await self.yt.whoami(cookie_map(cookies))
        self.accounts.save(slot, cookies, {**profile, "refreshed": int(time.time())}, method="browser")
        _LOGGER.info("Refreshed %s account sign-in from its browser profile", slot)

    async def cleanup(self, app: web.Application) -> None:
        await self.browser.stop()
        if self.cast:
            await asyncio.get_running_loop().run_in_executor(None, self.cast.stop)
        if self.session:
            await self.session.close()

    # ---- UI ------------------------------------------------------------------
    async def index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    # ---- browsing ------------------------------------------------------------
    async def feed(self, request: web.Request) -> web.Response:
        page = await self.yt.feed(request.match_info["name"], request.query.get("continuation"))
        return web.json_response(self.filter(page))

    async def search(self, request: web.Request) -> web.Response:
        q = request.query.get("q", "").strip()
        cont = request.query.get("continuation")
        if not q and not cont:
            return web.json_response({"items": [], "continuation": None})
        vid = video_id_from(q) if q and not cont else None
        if vid and ("/" in q or "." in q):
            res = await self.resolver.resolve(vid)
            item = make_item(vid, res["title"], res["channel"], res["channel_id"])
            item["seconds"] = int(res["duration"])
            return web.json_response({"items": [item], "continuation": None, "link": True})
        return web.json_response(self.filter(await self.yt.search(q, cont)))

    async def channel(self, request: web.Request) -> web.Response:
        cid = request.match_info["cid"]
        if not re.fullmatch(r"UC[\w-]{22}", cid):
            raise ValueError("Bad channel id")
        page = await self.yt.channel(cid, request.query.get("continuation"))
        return web.json_response(self.filter(page))

    async def related(self, request: web.Request) -> web.Response:
        data = await self.yt.related(request.match_info["vid"], self.settings["personalize_up_next"])
        return web.json_response(self.filter({"items": data["items"], "continuation": None}))

    # ---- playback ------------------------------------------------------------
    async def state(self, request: web.Request) -> web.Response:
        return web.json_response(self.player.state())

    async def play(self, request: web.Request) -> web.Response:
        body = await request.json()
        item = body.get("item")
        if not item:
            vid = video_id_from(body.get("url") or body.get("id") or "")
            if not vid:
                raise ValueError("That doesn't look like a YouTube link.")
            item = item_from_id(vid)
        elif not video_id_from(item.get("id", "")):
            raise ValueError("Bad video id")
        item = {**item_from_id(item["id"]), **item}
        mode = body.get("mode", "now")
        if mode == "next":
            await self.player.play_next(item)
        elif mode == "queue":
            await self.player.enqueue(item)
        else:
            await self.player.play_now(item)
        return web.json_response(self.player.state())

    async def control(self, request: web.Request) -> web.Response:
        body = await request.json()
        action, value = body.get("action"), body.get("value")
        p = self.player
        if action == "pause":
            await p.pause()
        elif action == "resume":
            await p.resume()
        elif action == "toggle":
            await (p.pause() if p.player_state() == "playing" else p.resume())
        elif action == "stop":
            await p.stop()
        elif action == "next":
            await p.next()
        elif action == "previous":
            await p.previous()
        elif action == "seek":
            await p.seek(float(value))
        elif action == "volume":
            await p.set_volume(float(value))
        elif action == "autoplay":
            p.autoplay = bool(value)
            if not p.autoplay:
                p._cancel_countdown()
        elif action == "quality":
            self.settings.update({"quality": str(value)})
            await p.reload()
        elif action == "cancel_countdown":
            p.cancel_countdown()
        elif action == "jump":
            await p.jump(int(value))
        elif action == "remove":
            p.remove(int(value))
        elif action == "clear":
            p.clear_upcoming()
        else:
            raise ValueError("Unknown action")
        return web.json_response(p.state())

    # ---- settings ------------------------------------------------------------
    async def get_settings(self, request: web.Request) -> web.Response:
        return web.json_response({
            "settings": self.settings.data,
            "accounts": self.accounts.info(),
            "browser_signin": browser.available(),
            "sponsor_categories": SPONSOR_CATEGORIES,
            "can_edit": can_edit(request),
        })

    async def save_settings(self, request: web.Request) -> web.Response:
        changes = await request.json()
        if not can_edit(request) and not set(changes) <= OPEN_SETTINGS:
            return web.json_response({"error": "Only the admins chosen in the add-on's "
                                               "configuration can change settings."}, status=403)
        changes.pop("device_uuid", None)
        changes.pop("device_name", None)
        self.settings.update(changes)
        if "autoplay" in changes:
            self.player.autoplay = changes["autoplay"]
        return await self.get_settings(request)

    async def devices(self, request: web.Request) -> web.Response:
        return web.json_response({
            "devices": [{**d, "prefs": self.settings.device(d["uuid"])} for d in self.cast.devices()],
            "selected": self.settings["device_uuid"],
            "connected": self.cast.connected,
        })

    async def select_device(self, request: web.Request) -> web.Response:
        body = await request.json()
        uuid = body.get("uuid")
        if not uuid:
            await self.player.stop()
            await self.cast.disconnect()
            self.settings.update({"device_uuid": None, "device_name": None})
            return await self.devices(request)
        dev = next((d for d in self.cast.devices() if d["uuid"] == uuid), None)
        if not dev:
            raise ValueError("That TV isn't on the network right now.")
        if self.player._ours():
            await self.player.stop()
        await self.cast.connect(uuid)
        self.settings.update({"device_uuid": uuid, "device_name": dev["name"]})
        return await self.devices(request)

    async def device_prefs(self, request: web.Request) -> web.Response:
        body = await request.json()
        uuid = body.pop("uuid", None) or self.settings["device_uuid"]
        if not uuid:
            raise ValueError("No TV selected")
        changes = {k: body[k] for k in ("codec", "audio_delay_ms") if k in body}
        if "audio_delay_ms" in changes:
            changes["audio_delay_ms"] = int(changes["audio_delay_ms"])
        prefs = self.settings.update_device(uuid, changes)
        if uuid == self.settings["device_uuid"] and self.player.player_state() in ("playing", "paused"):
            await self.player.reload()
        return web.json_response({"uuid": uuid, "prefs": prefs})

    async def save_account(self, request: web.Request) -> web.Response:
        slot = request.match_info["slot"]
        if slot not in SLOTS:
            raise ValueError("Unknown account")
        body = await request.json()
        cookies = parse_cookies(body.get("cookies", ""))
        cookie_map = {}
        for domain, name, value, _s, _e in cookies:
            if domain.lstrip(".").endswith("youtube.com") or name not in cookie_map:
                cookie_map[name] = value
        profile = await self.yt.whoami(cookie_map)
        return await self._finish_account(slot, cookies, profile, "cookies")

    async def _finish_account(self, slot: str, cookies, profile: dict, method: str) -> web.Response:
        other = "playback" if slot == "browse" else "browse"
        other_info = self.accounts.info()[other]
        warning = None
        if other_info.get("signed_in") and other_info.get("handle") == profile.get("handle"):
            warning = ("This is the same account as your other slot. Use a separate "
                       "account for playback to keep your main account safe.")
        self.accounts.save(slot, cookies, {**profile, "refreshed": int(time.time())}, method)
        return web.json_response({"accounts": self.accounts.info(), "warning": warning})

    # ---- built-in sign-in browser -------------------------------------------------
    async def signin_start(self, request: web.Request) -> web.Response:
        slot = request.match_info["slot"]
        if slot not in SLOTS:
            raise ValueError("Unknown account")
        await self.browser.start(slot)
        return web.json_response({"ok": True})

    async def signin_finish(self, request: web.Request) -> web.Response:
        slot = request.match_info["slot"]
        if slot not in SLOTS or self.browser.slot != slot:
            raise ValueError("The sign-in window isn't open. Start again.")
        live = await self.browser.live_cookies()   # read while the window is still open
        await self.browser.stop()
        loop = asyncio.get_running_loop()
        raw, stats = await loop.run_in_executor(None, self.browser.read_cookies_stats, slot)
        if live:
            raw, stats = live, {"database": "running browser", "total": len(live), "failed": 0}

        def signed_in(cookies, site):
            return any(c[0].lstrip(".").endswith(site) and c[1] in ("SAPISID", "__Secure-3PAPISID")
                       for c in cookies)

        if signed_in(raw, "google.com") and not signed_in(raw, "youtube.com"):
            # Signed in to Google, but YouTube never got its cookies yet.
            _LOGGER.info("Signed in to Google but not YouTube yet; opening youtube.com once")
            live = await self.browser.visit_youtube(slot)
            if live:
                raw, stats = live, {"database": "running browser", "total": len(live), "failed": 0}
            else:
                raw, stats = await loop.run_in_executor(None, self.browser.read_cookies_stats, slot)
        _LOGGER.info("Sign-in (%s): %d cookies, %d undecryptable, google signed in: %s, "
                     "youtube signed in: %s, database: %s", slot, len(raw), stats["failed"],
                     signed_in(raw, "google.com"), signed_in(raw, "youtube.com"), stats["database"])
        try:
            cookies = parse_cookies(browser_cookie_text(raw))
        except CookieError:
            if stats["failed"] and stats["failed"] >= stats["total"] // 2:
                raise ValueError(
                    f"The browser's cookies couldn't be decrypted ({stats['failed']} of "
                    f"{stats['total']}). Please send the add-on log to the developer; meanwhile "
                    "use Advanced → cookie import.")
            if not raw:
                raise ValueError("No Google cookies were saved by the sign-in window. Click Sign in "
                                 "again and finish signing in before clicking Done.")
            raise ValueError("That window wasn't signed in to YouTube yet. Click Sign in again, "
                             "finish signing in until YouTube's home page shows, then click Done.")
        profile = await self.yt.whoami(cookie_map(cookies))
        return await self._finish_account(slot, cookies, profile, "browser")

    async def signin_cancel(self, request: web.Request) -> web.Response:
        await self.browser.stop()
        return web.json_response({"ok": True})

    async def vnc_ws(self, request: web.Request) -> web.StreamResponse:
        if not (self.browser.running and self.browser.interactive):
            raise web.HTTPNotFound()
        ws = web.WebSocketResponse(protocols=("binary",), max_msg_size=0)
        await ws.prepare(request)
        try:
            await browser.bridge_vnc(ws)
        except OSError:
            pass
        return ws

    async def remove_account(self, request: web.Request) -> web.Response:
        slot = request.match_info["slot"]
        if slot not in SLOTS:
            raise ValueError("Unknown account")
        self.accounts.remove(slot)
        if browser.profile(slot).exists():
            import shutil
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: shutil.rmtree(browser.profile(slot), ignore_errors=True))
        return web.json_response({"accounts": self.accounts.info()})

    # ---- streaming ------------------------------------------------------------
    def _register_proc(self, token: str, start: float, proc) -> None:
        """The TV plays one stream at a time: when it opens a new one, stop the
        ffmpeg processes feeding older videos (or an older seek position)."""
        for (tok, st), procs in list(self.procs.items()):
            if (tok, st) != (token, start):
                for old in procs:
                    if old.returncode is None:
                        old.kill()
        self.procs.setdefault((token, start), set()).add(proc)

    async def stream(self, request: web.Request) -> web.StreamResponse:
        token, ext = request.match_info["token"], request.match_info["ext"]
        res = self.player.streams.get(token)
        if not res or res["ext"] != ext:
            raise web.HTTPNotFound()
        headers = {
            "Content-Type": f"video/{ext}",
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-store",
        }
        if request.method == "HEAD":
            return web.Response(headers=headers)
        try:
            start = float(request.query.get("start", "0"))
        except ValueError:
            start = 0.0
        proc = await asyncio.create_subprocess_exec(
            *ffmpeg_args(token, res, start, self.settings.device()["audio_delay_ms"]),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self._register_proc(token, start, proc)
        errors: list[bytes] = []

        async def read_err():
            async for line in proc.stderr:
                if len(errors) < 20:
                    errors.append(line)

        err_task = asyncio.get_running_loop().create_task(read_err())
        resp = web.StreamResponse(headers=headers)
        resp.enable_chunked_encoding()
        await resp.prepare(request)
        try:
            while True:
                chunk = await proc.stdout.read(256 * 1024)
                if not chunk:
                    break
                await resp.write(chunk)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            await err_task
            procs = self.procs.get((token, start))
            if procs:
                procs.discard(proc)
                if not procs:
                    self.procs.pop((token, start), None)
            if errors and proc.returncode not in (0, -9):
                _LOGGER.warning("ffmpeg: %s", b"".join(errors).decode(errors="replace").strip())
        return resp

    async def _fetch_range(self, inp: dict, start: int, end: int) -> bytes:
        """One range request to YouTube, with retries. Records download speed."""
        last: Exception | None = None
        for attempt in range(4):
            t0 = time.monotonic()
            try:
                async with self.session.get(
                    inp["url"], headers={**inp["headers"], "Range": f"bytes={start}-{end}"},
                    timeout=aiohttp.ClientTimeout(total=60, sock_read=20),
                ) as up:
                    if up.status not in (200, 206):
                        raise RuntimeError(f"YouTube returned HTTP {up.status}")
                    data = await up.read()
                self._record_speed(len(data), time.monotonic() - t0)
                if len(data) >= end - start + 1 or not data:
                    return data
                # Short read: fetch the rest.
                return data + await self._fetch_range(inp, start + len(data), end)
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                last = exc
                await asyncio.sleep(0.5 * (attempt + 1))
        raise RuntimeError(f"Stream download failed: {last}")

    def _record_speed(self, nbytes: int, seconds: float) -> None:
        if seconds <= 0 or nbytes < 256 * 1024:
            return
        mbps = nbytes * 8 / seconds / 1e6
        self._speed = mbps if self._speed is None else self._speed * 0.7 + mbps * 0.3
        self._speed_at = time.monotonic()

    async def diagnostics(self, request: web.Request) -> web.Response:
        """Everything that decides which resolutions YouTube hands out."""
        out: dict = {}

        async def cmd(*args: str) -> str:
            try:
                p = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                o, _ = await asyncio.wait_for(p.communicate(), 15)
                return o.decode(errors="replace").strip().splitlines()[0] if o else "?"
            except Exception as exc:  # noqa: BLE001
                return f"not available ({exc.__class__.__name__})"

        try:
            from importlib.metadata import version
            out["yt_dlp"] = version("yt-dlp")
        except Exception:  # noqa: BLE001
            out["yt_dlp"] = "?"
        try:
            from importlib.metadata import version
            out["yt_dlp_ejs"] = version("yt-dlp-ejs")
        except Exception:  # noqa: BLE001
            out["yt_dlp_ejs"] = "missing (YouTube's JS challenges can't be solved)"
        out["node"] = await cmd("node", "--version")
        out["ffmpeg"] = await cmd("ffmpeg", "-version")
        base = os.environ.get("BGUTIL_URL", "http://127.0.0.1:4416")
        try:
            async with self.session.get(f"{base}/ping", timeout=aiohttp.ClientTimeout(total=5)) as r:
                out["po_tokens"] = f"running ({(await r.json()).get('version', 'ok')})"
        except Exception as exc:  # noqa: BLE001
            out["po_tokens"] = f"not reachable ({exc.__class__.__name__})"
        out["extraction"] = await asyncio.get_running_loop().run_in_executor(
            None, self.resolver.diagnose)
        mbps = self.download_mbps()
        out["download_mbps"] = round(mbps) if mbps else None
        out["quality"] = self.settings.data.get("quality")
        return web.json_response(out)

    def download_mbps(self) -> float | None:
        if self._speed is None or time.monotonic() - self._speed_at > 30:
            return None
        return round(self._speed, 1)

    # ---- live streams: YouTube's HLS, relayed to the TV ---------------------------
    @staticmethod
    def _hls_allowed(url: str) -> bool:
        from urllib.parse import urlsplit
        u = urlsplit(url)
        host = (u.hostname or "").lower()
        return u.scheme == "https" and host.endswith(("googlevideo.com", "youtube.com"))

    def rewrite_playlist(self, token: str, base: str, text: str) -> str:
        """Point every playlist/segment URL in an HLS playlist at this add-on,
        so the TV fetches through it (YouTube's URLs are tied to this
        machine's requests and send no CORS headers)."""
        import base64
        from urllib.parse import urljoin

        def wrap(url: str, playlist: bool) -> str:
            enc = base64.urlsafe_b64encode(urljoin(base, url).encode()).decode()
            return f"/hls/{token}/{'p.m3u8' if playlist else 's.ts'}?u={enc}"

        # A URL line is a playlist only right after #EXT-X-STREAM-INF; after
        # #EXTINF it's a segment (YouTube's segment URLs contain ".m3u8" too).
        out, next_is_variant = [], False
        for line in text.splitlines():
            s = line.strip()
            if not s:
                out.append(line)
                continue
            if s.startswith("#"):
                if s.startswith("#EXT-X-STREAM-INF"):
                    next_is_variant = True
                if 'URI="' in s:
                    head, rest = s.split('URI="', 1)
                    uri, tail = rest.split('"', 1)
                    is_pl = s.startswith(("#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF"))
                    s = f'{head}URI="{wrap(uri, is_pl)}"{tail}'
                out.append(s)
                continue
            out.append(wrap(s, next_is_variant))
            next_is_variant = False
        return "\n".join(out) + "\n"

    def _hls_target(self, request: web.Request):
        import base64
        res = self.player.streams.get(request.match_info["token"])
        if not res or not res.get("hls"):
            raise web.HTTPNotFound()
        inp = res["inputs"][0]
        u = request.query.get("u")
        if u:
            try:
                url = base64.urlsafe_b64decode(u.encode()).decode()
            except Exception:  # noqa: BLE001
                raise web.HTTPBadRequest()
        else:
            url = inp["url"]
        if not self._hls_allowed(url):
            raise web.HTTPForbidden()
        return res, inp, url

    def master_playlist(self, token: str, res: dict) -> str:
        """Live streams often come as separate video and audio playlists:
        tie them together in one master playlist for the TV."""
        v, a = res["inputs"][0], res["inputs"][1]
        def wrap(u):
            import base64
            return f"/hls/{token}/p.m3u8?u={base64.urlsafe_b64encode(u.encode()).decode()}"
        codecs = ",".join(c for c in (v.get("vcodec"), a.get("acodec") or "mp4a.40.2")
                          if c and c != "none")
        bw = int(((v.get("tbr") or 4000) + (a.get("tbr") or 128)) * 1000)
        res_attr = f",RESOLUTION={v['width']}x{v['height']}" if v.get("width") and v.get("height") else ""
        return ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n"
                f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Audio",DEFAULT=YES,AUTOSELECT=YES,URI="{wrap(a["url"])}"\n'
                f'#EXT-X-STREAM-INF:BANDWIDTH={bw},CODECS="{codecs}"{res_attr},AUDIO="aud"\n'
                f"{wrap(v['url'])}\n")

    async def hls_playlist(self, request: web.Request) -> web.Response:
        res, inp, url = self._hls_target(request)
        if not request.query.get("u") and len(res["inputs"]) > 1:
            return web.Response(text=self.master_playlist(request.match_info["token"], res), headers={
                "Content-Type": "application/vnd.apple.mpegurl",
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-store",
            })
        last = None
        for attempt in range(3):
            try:
                async with self.session.get(yarl.URL(url, encoded=True), headers=inp.get("headers") or {},
                                            timeout=aiohttp.ClientTimeout(total=15)) as r:
                    if r.status != 200:
                        last = f"HTTP {r.status}"
                        await asyncio.sleep(0.5)
                        continue
                    text = await r.text()
                    final = str(r.url)
                    break
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last = str(exc)
                await asyncio.sleep(0.5)
        else:
            _LOGGER.warning("Live playlist failed: %s", last)
            raise web.HTTPBadGateway()
        body = self.rewrite_playlist(request.match_info["token"], final, text)
        return web.Response(text=body, headers={
            "Content-Type": "application/vnd.apple.mpegurl",
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-store",
        })

    async def hls_segment(self, request: web.Request) -> web.StreamResponse:
        res, inp, url = self._hls_target(request)
        headers = dict(inp.get("headers") or {})
        if request.headers.get("Range"):
            headers["Range"] = request.headers["Range"]
        for attempt in range(3):
            try:
                # encoded=True: keep YouTube's URL byte-for-byte (its signature covers it)
                r = await self.session.get(yarl.URL(url, encoded=True), headers=headers,
                                           timeout=aiohttp.ClientTimeout(total=30, sock_read=20))
            except (aiohttp.ClientError, asyncio.TimeoutError):
                await asyncio.sleep(0.4)
                continue
            if r.status >= 400 and attempt < 2:
                r.release()
                await asyncio.sleep(0.4)
                continue
            break
        else:
            raise web.HTTPBadGateway()
        try:
            resp = web.StreamResponse(status=r.status, headers={
                "Content-Type": r.headers.get("Content-Type", "video/mp2t"),
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-store",
                **({"Content-Length": r.headers["Content-Length"]} if "Content-Length" in r.headers else {}),
                **({"Content-Range": r.headers["Content-Range"]} if "Content-Range" in r.headers else {}),
            })
            await resp.prepare(request)
            started = time.monotonic()
            total = 0
            async for chunk in r.content.iter_chunked(256 * 1024):
                total += len(chunk)
                await resp.write(chunk)
            self._record_speed(total, time.monotonic() - started)
            return resp
        except (ConnectionResetError, aiohttp.ClientError, asyncio.TimeoutError):
            return resp
        finally:
            r.release()

    async def hls_options(self, request: web.Request) -> web.Response:
        return web.Response(headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": "Range, Content-Type",
        })

    async def raw(self, request: web.Request) -> web.StreamResponse:
        """Range-capable proxy of one YouTube stream for ffmpeg. Reads ahead
        with several requests in flight so the TV never waits on YouTube."""
        res = self.player.streams.get(request.match_info["token"])
        idx = int(request.match_info["idx"])
        if not res or idx >= len(res["inputs"]):
            raise web.HTTPNotFound()
        inp = res["inputs"][idx]
        if not inp.get("size"):
            inp["size"] = await probe_size(self.session, inp)
        size = inp["size"]
        if not size:
            raise web.HTTPBadGateway(text="Could not read stream size")
        start, end = 0, size - 1
        rng = request.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                start = int(m.group(1) or 0)
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            if start >= size:
                raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
        headers = {
            "Content-Type": "application/octet-stream",
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
        }
        if rng:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        resp = web.StreamResponse(status=206 if rng else 200, headers=headers)
        await resp.prepare(request)
        if request.method == "HEAD":
            return resp

        loop = asyncio.get_running_loop()
        pending: deque[asyncio.Task] = deque()
        next_fetch = start
        try:
            while pending or next_fetch <= end:
                while len(pending) < PARALLEL and next_fetch <= end:
                    chunk_end = min(next_fetch + CHUNK - 1, end)
                    pending.append(loop.create_task(self._fetch_range(inp, next_fetch, chunk_end)))
                    next_fetch = chunk_end + 1
                data = await pending.popleft()
                await resp.write(data)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        except RuntimeError as exc:
            _LOGGER.warning("%s", exc)
        finally:
            for task in pending:
                task.cancel()
        return resp


def build_app() -> web.Application:
    a = App()
    app = web.Application(middlewares=[guard])
    app.on_startup.append(a.startup)
    app.on_cleanup.append(a.cleanup)
    r = app.router
    r.add_get("/", a.index)
    r.add_static("/static", STATIC)
    r.add_get("/api/feed/{name}", a.feed)
    r.add_get("/api/search", a.search)
    r.add_get("/api/channel/{cid}", a.channel)
    r.add_get("/api/related/{vid}", a.related)
    r.add_get("/api/state", a.state)
    r.add_post("/api/play", a.play)
    r.add_post("/api/control", a.control)
    r.add_get("/api/settings", a.get_settings)
    r.add_post("/api/settings", a.save_settings)
    r.add_get("/api/diagnostics", a.diagnostics)
    r.add_get("/api/devices", a.devices)
    r.add_post("/api/devices/select", a.select_device)
    r.add_post("/api/devices/prefs", a.device_prefs)
    r.add_post("/api/accounts/{slot}", a.save_account)
    r.add_delete("/api/accounts/{slot}", a.remove_account)
    r.add_post("/api/signin/{slot}/start", a.signin_start)
    r.add_post("/api/signin/{slot}/finish", a.signin_finish)
    r.add_post("/api/signin/cancel", a.signin_cancel)
    r.add_get("/vnc/ws", a.vnc_ws)
    if NOVNC.is_dir():
        r.add_static("/novnc", NOVNC, follow_symlinks=True)
    r.add_get(r"/stream/{token}.{ext:mp4|webm}", a.stream)
    r.add_get("/raw/{token}/{idx:\\d+}", a.raw)
    r.add_get("/hls/{token}/p.m3u8", a.hls_playlist)
    r.add_get("/hls/{token}/s.ts", a.hls_segment)
    r.add_route("OPTIONS", "/hls/{token}/{rest:.*}", a.hls_options)
    return app


if __name__ == "__main__":
    web.run_app(build_app(), host="0.0.0.0", port=PORT, access_log=None)
