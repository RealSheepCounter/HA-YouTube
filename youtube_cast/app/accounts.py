"""The two YouTube identities.

- "browse": your main account. Only ever used to READ lists of videos
  (recommendations, subscriptions, Watch Later). Never passed to yt-dlp.
- "playback": an optional burner account, used by yt-dlp to fetch streams
  when YouTube refuses an anonymous request (age-restricted, bot checks).

Google does not let third-party apps sign in to the YouTube home feed, so
"signing in" means importing the cookies of a browser session.
"""
from __future__ import annotations

import json
import time

from .settings import DATA_DIR

SLOTS = ("browse", "playback")
ACCOUNT_DIR = DATA_DIR / "accounts"
ACCOUNT_DIR.mkdir(parents=True, exist_ok=True)
FAR_FUTURE = 2147483647


class CookieError(ValueError):
    pass


def parse_cookies(text: str) -> list[tuple[str, str, str, bool, int]]:
    """Accept a Netscape cookies.txt or a raw `Cookie:` header.

    Returns (domain, name, value, secure, expiry) tuples.
    """
    text = text.strip()
    cookies: list[tuple[str, str, str, bool, int]] = []
    for raw in text.splitlines():
        line = raw.strip("\r")
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#") or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, _path, secure, expiry, name = parts[:6]
        value = "\t".join(parts[6:])
        try:
            exp = int(float(expiry))
        except ValueError:
            exp = 0
        cookies.append((domain, name, value, secure.upper() == "TRUE", exp))

    if not cookies:  # maybe a Cookie header
        header = text[7:] if text.lower().startswith("cookie:") else text
        for pair in header.split(";"):
            if "=" in pair:
                name, value = pair.strip().split("=", 1)
                cookies.append((".youtube.com", name, value, True, 0))

    cookies = [c for c in cookies if c[0].lstrip(".").endswith(("youtube.com", "google.com"))]
    names = {c[1] for c in cookies if c[0].lstrip(".").endswith("youtube.com")}
    if not cookies:
        raise CookieError("No YouTube cookies found in what you pasted.")
    if not names & {"SAPISID", "__Secure-3PAPISID"}:
        raise CookieError(
            "These cookies aren't from a signed-in YouTube session "
            "(SAPISID is missing). Sign in to youtube.com first, then export."
        )
    return cookies


def to_netscape(cookies) -> str:
    lines = ["# Netscape HTTP Cookie File"]
    for domain, name, value, secure, exp in cookies:
        sub = "TRUE" if domain.startswith(".") else "FALSE"
        lines.append("\t".join([
            domain, sub, "/", "TRUE" if secure else "FALSE",
            str(exp or FAR_FUTURE), name, value,
        ]))
    return "\n".join(lines) + "\n"


class Accounts:
    def cookie_file(self, slot: str):
        return ACCOUNT_DIR / f"{slot}.txt"

    def _meta_file(self, slot: str):
        return ACCOUNT_DIR / f"{slot}.json"

    def has(self, slot: str) -> bool:
        return self.cookie_file(slot).exists()

    def cookie_dict(self, slot: str) -> dict[str, str]:
        """Cookies to send to www.youtube.com (youtube.com domain wins)."""
        path = self.cookie_file(slot)
        if not path.exists():
            return {}
        out: dict[str, str] = {}
        for domain, name, value, _s, _e in parse_cookies(path.read_text()):
            if domain.lstrip(".").endswith("youtube.com") or name not in out:
                out[name] = value
        return out

    def info(self) -> dict:
        result = {}
        for slot in SLOTS:
            meta = {}
            if self._meta_file(slot).exists():
                try:
                    meta = json.loads(self._meta_file(slot).read_text())
                except ValueError:
                    meta = {}
            result[slot] = {"signed_in": self.has(slot), **meta}
        return result

    def save(self, slot: str, cookies, profile: dict, method: str = "cookies") -> None:
        self.cookie_file(slot).write_text(to_netscape(cookies))
        self.cookie_file(slot).chmod(0o600)
        now = int(time.time())
        self._meta_file(slot).write_text(json.dumps({
            **profile, "added": now, "checked": now, "status": "ok", "method": method,
        }))

    def update_cookies(self, slot: str, updates: dict[str, str]) -> None:
        """Store refreshed cookie values YouTube sent back (Set-Cookie), so the
        session keeps rotating like it does in a real browser."""
        path = self.cookie_file(slot)
        updates = {k: v for k, v in updates.items() if v and v != "EXPIRED"}
        if not path.exists() or not updates:
            return
        cookies = parse_cookies(path.read_text())
        seen: set[str] = set()
        changed = False
        out = []
        for domain, name, value, secure, exp in cookies:
            if name in updates and domain.lstrip(".").endswith("youtube.com"):
                seen.add(name)
                if updates[name] != value:
                    value, changed = updates[name], True
            out.append((domain, name, value, secure, exp))
        for name, value in updates.items():
            if name not in seen:
                out.append((".youtube.com", name, value, True, 0))
                changed = True
        if changed:
            path.write_text(to_netscape(out))

    def set_status(self, slot: str, ok: bool, note: str = "") -> None:
        meta_file = self._meta_file(slot)
        if not meta_file.exists():
            return
        try:
            meta = json.loads(meta_file.read_text())
        except ValueError:
            meta = {}
        meta.update({"status": "ok" if ok else "expired", "checked": int(time.time()), "note": note})
        meta_file.write_text(json.dumps(meta))

    def meta(self, slot: str) -> dict:
        try:
            return json.loads(self._meta_file(slot).read_text())
        except (OSError, ValueError):
            return {}

    def remove(self, slot: str) -> None:
        for p in (self.cookie_file(slot), self._meta_file(slot)):
            if p.exists():
                p.unlink()
