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
import logging
import os
import shutil
import signal

from .settings import DATA_DIR

_LOGGER = logging.getLogger(__name__)

PROFILE_DIR = DATA_DIR / "browser"
DISPLAY = ":99"
VNC_PORT = 5901
SCREEN = "1280x800x24"
SIGNIN_URL = ("https://accounts.google.com/ServiceLogin?service=youtube"
              "&continue=https%3A%2F%2Fwww.youtube.com%2F")
CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser") or "chromium"


def available() -> bool:
    return all(shutil.which(b) for b in (CHROMIUM, "Xvfb", "x11vnc"))


def profile(slot: str):
    return PROFILE_DIR / slot


def has_profile(slot: str) -> bool:
    return (profile(slot) / "Default" / "Cookies").exists()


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

    async def stop(self) -> None:
        """Close Chromium gracefully (so it writes cookies to disk), then the rest."""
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

    @staticmethod
    def read_cookies(slot: str) -> list[tuple[str, str, str, bool, int]]:
        """Cookies from the Chromium profile, in accounts.py's tuple format."""
        from yt_dlp.cookies import extract_cookies_from_browser

        jar = extract_cookies_from_browser(
            "chromium", str(profile(slot) / "Default"), keyring="BASICTEXT")
        out = []
        for c in jar:
            if c.domain.lstrip(".").endswith(("youtube.com", "google.com")):
                out.append((c.domain, c.name, c.value, bool(c.secure), int(c.expires or 0)))
        return out

    async def refresh(self, slot: str, seconds: int = 25) -> list | None:
        """Open youtube.com in the account's profile, unattended, so Google
        rotates the session; then read the fresh cookies."""
        async with self._lock:
            if self.running or not has_profile(slot):
                return None
            try:
                await self.start(slot, "https://www.youtube.com/", interactive=False)
                await asyncio.sleep(seconds)
            finally:
                await self.stop()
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
