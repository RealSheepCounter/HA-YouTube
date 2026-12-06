"""A real Chromium window for signing in to Google, shown in the web UI.

Google blocks sign-in inside other apps, so the add-on runs an ordinary
Chromium on a virtual screen (Xvfb), shares that screen over VNC (x11vnc,
localhost only), and the UI shows it with noVNC through HA ingress. When you
click Done, Chromium is closed and its cookies are read from the profile.

Each account keeps its own Chromium profile in /data/browser/<slot>, so the
Google session lives on there. Later the add-on re-opens that profile in the
background to refresh the cookies, the way an open browser tab would.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import signal
import sqlite3
import tempfile
from pathlib import Path

from .settings import DATA_DIR

_LOGGER = logging.getLogger(__name__)

PROFILE_DIR = DATA_DIR / "browser"
DISPLAY = ":99"
VNC_PORT = 5901
DEVTOOLS_PORT = 9223   # Chromium's DevTools, localhost only: used to read cookies live
SCREEN = "1280x800x24"
SIGNIN_URL = ("https://accounts.google.com/ServiceLogin?service=youtube"
              "&continue=https%3A%2F%2Fwww.youtube.com%2F")
CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser") or "chromium"


def available() -> bool:
    return all(shutil.which(b) for b in (CHROMIUM, "Xvfb", "x11vnc"))


def profile(slot: str):
    return PROFILE_DIR / slot


def cookie_db(slot: str) -> Path | None:
    """Chromium keeps cookies in Default/Network/Cookies (older: Default/Cookies)."""
    found = [p for p in (profile(slot) / "Default").glob("**/Cookies") if p.is_file()]
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def has_profile(slot: str) -> bool:
    return cookie_db(slot) is not None or (profile(slot) / "Default").is_dir()


def _key(password: bytes) -> bytes:
    # Chromium on Linux: PBKDF2-SHA1, salt "saltysalt", 1 iteration, 16 bytes
    return hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1, 16)


# --password-store=basic uses the fixed "peanuts" password (v10); newer
# Chromium versions write v11 with an empty password instead. Try both.
KEYS = (_key(b"peanuts"), _key(b""))


def decrypt_value(enc: bytes, hash_prefix: bool) -> str | None:
    from yt_dlp.aes import aes_cbc_decrypt_bytes

    if enc[:3] not in (b"v10", b"v11"):
        return None
    for key in KEYS:
        try:
            plain = aes_cbc_decrypt_bytes(enc[3:], key, b" " * 16)
        except Exception:  # noqa: BLE001
            continue
        pad = plain[-1] if plain else 0
        if not 1 <= pad <= 16 or plain[-pad:] != bytes([pad]) * pad:
            continue
        plain = plain[:-pad]
        if hash_prefix:
            plain = plain[32:]   # SHA-256 of the domain (cookie DB version >= 24)
        try:
            return plain.decode()
        except UnicodeDecodeError:
            continue
    return None


def read_profile_cookies(slot: str) -> tuple[list, dict]:
    """(cookies, stats) straight from the profile's SQLite database."""
    db = cookie_db(slot)
    stats = {"database": str(db) if db else None, "total": 0, "failed": 0}
    if not db:
        return [], stats
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "Cookies"
        shutil.copy(db, copy)   # Chromium may still hold a lock on the original
        con = sqlite3.connect(copy)
        try:
            try:
                meta = int(con.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0])
            except Exception:  # noqa: BLE001
                meta = 0
            cols = {r[1] for r in con.execute("PRAGMA table_info(cookies)")}
            secure = "is_secure" if "is_secure" in cols else "secure"
            rows = con.execute(
                f"SELECT host_key, name, value, encrypted_value, expires_utc, {secure} FROM cookies").fetchall()
        finally:
            con.close()
    for host, name, value, enc, expires, sec in rows:
        if not str(host).lstrip(".").endswith(("youtube.com", "google.com")):
            continue
        stats["total"] += 1
        if not value and enc:
            value = decrypt_value(bytes(enc), meta >= 24)
            if value is None:
                stats["failed"] += 1
                continue
        # Chromium time: microseconds since 1601-01-01
        exp = int(expires / 1_000_000 - 11644473600) if expires else 0
        out.append((host, name, value, bool(sec), max(exp, 0)))
    return out, stats


class BrowserSession:
    def __init__(self) -> None:
        self.slot: str | None = None
        self.interactive = False
        self._procs: list[asyncio.subprocess.Process] = []
        self._chromium: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return bool(self._chromium and self._chromium.returncode is None)

    async def _spawn(self, *args, env=None):
        proc = await asyncio.create_subprocess_exec(
            *args, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        self._procs.append(proc)
        return proc

    async def start(self, slot: str, url: str = SIGNIN_URL, interactive: bool = True) -> None:
        if not available():
            raise RuntimeError("The sign-in browser isn't installed in this build of the add-on.")
        await self.stop()
        prof = profile(slot)
        prof.mkdir(parents=True, exist_ok=True)
        for lock in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            try:
                (prof / lock).unlink()
            except FileNotFoundError:
                pass
        env = {**os.environ, "DISPLAY": DISPLAY}
        await self._spawn("Xvfb", DISPLAY, "-screen", "0", SCREEN, "-nolisten", "tcp")
        await asyncio.sleep(0.6)
        self._chromium = await self._spawn(
            CHROMIUM,
            f"--user-data-dir={prof}",
            "--password-store=basic",       # cookies readable without a keyring
            "--no-sandbox",                 # running as root in a container
            "--disable-dev-shm-usage",
            "--no-first-run", "--no-default-browser-check",
            "--disable-features=Translate,MediaRouter",
            "--window-position=0,0", "--window-size=1280,800", "--start-maximized",
            "--autoplay-policy=user-gesture-required",
            "--mute-audio",
            f"--remote-debugging-port={DEVTOOLS_PORT}",
            "--remote-allow-origins=http://127.0.0.1",
            url,
            env=env,
        )
        if interactive:
            await self._spawn("x11vnc", "-display", DISPLAY, "-rfbport", str(VNC_PORT),
                              "-localhost", "-nopw", "-forever", "-shared", "-quiet",
                              "-noxdamage", env=env)
            await asyncio.sleep(0.8)
        self.slot, self.interactive = slot, interactive
        _LOGGER.info("Sign-in browser started for %s account", slot)

    async def _devtools(self, method: str, params: dict | None = None):
        import aiohttp

        async with aiohttp.ClientSession() as s:
            async with s.get(f"http://127.0.0.1:{DEVTOOLS_PORT}/json/version",
                             timeout=aiohttp.ClientTimeout(total=5)) as r:
                ws_url = (await r.json(content_type=None))["webSocketDebuggerUrl"]
            async with s.ws_connect(ws_url, max_msg_size=0) as ws:
                await ws.send_json({"id": 1, "method": method, "params": params or {}})
                async for msg in ws:
                    data = msg.json()
                    if data.get("id") == 1:
                        if "error" in data:
                            raise RuntimeError(data["error"])
                        return data.get("result")
        return None

    async def stop(self) -> None:
        """Close Chromium the way its own window close does, so it saves the
        newest cookies to the profile. (A plain kill lost them; the next time
        the profile opened it sent Google outdated cookies, which Google
        treats as a stolen session and signs out.)"""
        if self._chromium and self._chromium.returncode is None:
            try:
                await asyncio.wait_for(self._devtools("Browser.close"), 5)
                await asyncio.wait_for(self._chromium.wait(), 20)
            except Exception:  # noqa: BLE001 - fall back to a signal
                pass
        if self._chromium and self._chromium.returncode is None:
            self._chromium.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(self._chromium.wait(), 15)
            except asyncio.TimeoutError:
                self._chromium.kill()
        for proc in self._procs:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except asyncio.TimeoutError:
                    proc.kill()
        self._procs, self._chromium, self.slot, self.interactive = [], None, None, False

    async def live_cookies(self) -> list[tuple[str, str, str, bool, int]] | None:
        """Cookies straight from the running Chromium (DevTools protocol).

        Chromium only writes cookies to disk now and then, and not always on
        shutdown inside a container, so the database can be empty right
        after sign-in. The running browser always has them."""
        import aiohttp

        if not self.running:
            return None
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(f"http://127.0.0.1:{DEVTOOLS_PORT}/json/version",
                                 timeout=aiohttp.ClientTimeout(total=5)) as r:
                    ws_url = (await r.json(content_type=None))["webSocketDebuggerUrl"]
                async with s.ws_connect(ws_url, max_msg_size=0,
                                        timeout=aiohttp.ClientWSTimeout(ws_close=5)) as ws:
                    await ws.send_json({"id": 1, "method": "Storage.getCookies"})
                    async for msg in ws:
                        data = msg.json()
                        if data.get("id") == 1:
                            if "error" in data:
                                raise RuntimeError(data["error"])
                            items = data["result"]["cookies"]
                            break
                    else:
                        return None
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Couldn't read cookies from the running browser: %s", exc)
            return None
        out = []
        for c in items:
            dom = c.get("domain", "")
            if dom.lstrip(".").endswith(("youtube.com", "google.com")):
                exp = c.get("expires") or 0
                out.append((dom, c["name"], c.get("value", ""), bool(c.get("secure")),
                            int(exp) if exp and exp > 0 else 0))
        _LOGGER.info("Read %d Google/YouTube cookies from the running browser", len(out))
        return out

    @staticmethod
    def read_cookies(slot: str) -> list[tuple[str, str, str, bool, int]]:
        """Cookies from the Chromium profile, in accounts.py's tuple format."""
        cookies, stats = read_profile_cookies(slot)
        _LOGGER.info("Read %d Google/YouTube cookies from %s (%d couldn't be decrypted)",
                     len(cookies), stats["database"], stats["failed"])
        return cookies

    @staticmethod
    def read_cookies_stats(slot: str) -> tuple[list, dict]:
        return read_profile_cookies(slot)

    async def visit_youtube(self, slot: str, seconds: int = 12) -> list | None:
        """Signed in to Google but not yet to YouTube (no YouTube cookies):
        open youtube.com once in the background so Google hands them over."""
        async with self._lock:
            live = None
            try:
                await self.start(slot, "https://www.youtube.com/", interactive=False)
                await asyncio.sleep(seconds)
                live = await self.live_cookies()
            finally:
                await self.stop()
            return live

    async def refresh(self, slot: str, seconds: int = 25) -> list | None:
        """Open youtube.com in the account's profile, unattended, so Google
        rotates the session; then read the fresh cookies."""
        async with self._lock:
            if self.running or not has_profile(slot):
                return None
            live = None
            try:
                await self.start(slot, "https://www.youtube.com/", interactive=False)
                await asyncio.sleep(seconds)
                live = await self.live_cookies()
            finally:
                await self.stop()
            if live:
                return live
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, self.read_cookies, slot)


async def bridge_vnc(ws) -> None:
    """Pipe a noVNC websocket to x11vnc's TCP port."""
    from aiohttp import WSMsgType

    reader, writer = await asyncio.open_connection("127.0.0.1", VNC_PORT)

    async def tcp_to_ws():
        while True:
            data = await reader.read(65536)
            if not data:
                break
            await ws.send_bytes(data)

    task = asyncio.get_running_loop().create_task(tcp_to_ws())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                writer.write(msg.data)
                await writer.drain()
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                break
    finally:
        task.cancel()
        writer.close()
