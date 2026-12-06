"""YouTube Cast server: web UI (via HA ingress), JSON API, and stream server."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

import aiohttp
from aiohttp import web

from .accounts import SLOTS, Accounts, CookieError, parse_cookies
from .cast import CastManager
from .player import Player, item_from_id
from .settings import PORT, SPONSOR_CATEGORIES, Settings
from .streams import CHUNK, Resolver, ffmpeg_args, probe_size
from .youtube import NeedsAccount, YouTube, make_item

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
_LOGGER = logging.getLogger("youtube_cast")

STATIC = Path(__file__).parent / "static"
INGRESS_IP = "172.30.32.2"   # Home Assistant's ingress proxy
LOOPBACK = {"127.0.0.1", "::1"}
DEV = os.environ.get("DEV") == "1"
VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|live/|embed/)([\w-]{11})|^([\w-]{11})$")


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
    if path.startswith("/stream/"):
        return await handler(request)
    if path.startswith("/raw/"):
        if remote not in LOOPBACK:
            raise web.HTTPForbidden()
        return await handler(request)
    if not DEV and remote != INGRESS_IP and remote not in LOOPBACK:
        raise web.HTTPForbidden(text="Open YouTube Cast from the Home Assistant sidebar.")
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
        loop = asyncio.get_running_loop()
        self.cast = CastManager(loop, self.player.on_media_status, self.player.on_load_failed)
        self.player.cast = self.cast
        await loop.run_in_executor(None, self.cast.start)
        self.player.start()
        if self.settings["device_uuid"]:
            loop.create_task(self._connect_saved())

    async def _connect_saved(self) -> None:
        try:
            await self.cast.connect(self.settings["device_uuid"], wait=30)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Saved TV not reachable yet: %s", exc)

    async def cleanup(self, app: web.Application) -> None:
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
            "sponsor_categories": SPONSOR_CATEGORIES,
        })

    async def save_settings(self, request: web.Request) -> web.Response:
        changes = await request.json()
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
        other = "playback" if slot == "browse" else "browse"
        other_info = self.accounts.info()[other]
        warning = None
        if other_info.get("signed_in") and other_info.get("handle") == profile.get("handle"):
            warning = ("This is the same account as your other slot. Use a separate "
                       "account for playback to keep your main account safe.")
        self.accounts.save(slot, cookies, profile)
        return web.json_response({"accounts": self.accounts.info(), "warning": warning})

    async def remove_account(self, request: web.Request) -> web.Response:
        slot = request.match_info["slot"]
        if slot not in SLOTS:
            raise ValueError("Unknown account")
        self.accounts.remove(slot)
        return web.json_response({"accounts": self.accounts.info()})

    # ---- streaming ------------------------------------------------------------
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
            if errors and proc.returncode not in (0, -9):
                _LOGGER.warning("ffmpeg: %s", b"".join(errors).decode(errors="replace").strip())
        return resp

    async def raw(self, request: web.Request) -> web.StreamResponse:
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
        pos = start
        retries = 0
        try:
            while pos <= end and retries < 5:
                chunk_end = min(pos + CHUNK - 1, end)
                async with self.session.get(
                    inp["url"], headers={**inp["headers"], "Range": f"bytes={pos}-{chunk_end}"},
                ) as up:
                    if up.status not in (200, 206):
                        _LOGGER.warning("YouTube refused stream chunk: HTTP %s", up.status)
                        break
                    async for data in up.content.iter_chunked(64 * 1024):
                        await resp.write(data)
                        pos += len(data)
                    if pos <= chunk_end:  # upstream closed early, retry from pos
                        retries += 1
                    else:
                        retries = 0
        except (ConnectionResetError, asyncio.CancelledError):
            pass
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
    r.add_get("/api/devices", a.devices)
    r.add_post("/api/devices/select", a.select_device)
    r.add_post("/api/devices/prefs", a.device_prefs)
    r.add_post("/api/accounts/{slot}", a.save_account)
    r.add_delete("/api/accounts/{slot}", a.remove_account)
    r.add_get(r"/stream/{token}.{ext:mp4|webm}", a.stream)
    r.add_get("/raw/{token}/{idx:\\d+}", a.raw)
    return app


if __name__ == "__main__":
    web.run_app(build_app(), host="0.0.0.0", port=PORT, access_log=None)
