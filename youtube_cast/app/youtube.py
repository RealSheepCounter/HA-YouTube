"""Browsing YouTube: home feed, subscriptions, library, search, up next.

Uses YouTube's internal web API (the one youtube.com itself calls). Responses
change shape often, so parsing walks the JSON looking for any known video
renderer instead of relying on fixed paths.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time

import aiohttp

from .accounts import Accounts
from .settings import DATA_DIR

YT = "https://www.youtube.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
FALLBACK_VERSION = "2.20251201.01.00"
DURATION_RE = re.compile(r"^\d{1,2}(:\d{2}){1,2}$")

FEEDS = {
    "home": "FEwhat_to_watch",
    "subscriptions": "FEsubscriptions",
    "watch_later": "VLWL",
    "liked": "VLLL",
}


class NeedsAccount(Exception):
    pass


def thumb(video_id: str, size: str = "mqdefault") -> str:
    return f"https://i.ytimg.com/vi/{video_id}/{size}.jpg"


def text(node) -> str:
    if not node:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if "simpleText" in node:
            return node["simpleText"]
        if "runs" in node:
            return "".join(r.get("text", "") for r in node["runs"])
        if "content" in node:
            return node["content"]
    return ""


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def walk_strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from walk_strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk_strings(v)


def find_channel_id(node) -> str:
    for d in walk(node):
        bid = d.get("browseId")
        if isinstance(bid, str) and bid.startswith("UC"):
            return bid
    return ""


def find_duration(node) -> str:
    for s in walk_strings(node):
        if DURATION_RE.match(s):
            return s
    return ""


def seconds(duration: str) -> int:
    if not duration or not DURATION_RE.match(duration):
        return 0
    total = 0
    for part in duration.split(":"):
        total = total * 60 + int(part)
    return total


def make_item(vid, title, channel="", channel_id="", duration="", meta="",
              is_short=False, is_live=False) -> dict:
    return {
        "id": vid, "title": title, "channel": channel, "channel_id": channel_id,
        "duration": duration, "seconds": seconds(duration), "meta": meta,
        "thumb": thumb(vid), "is_short": is_short, "is_live": is_live,
    }


def _parse_video_renderer(r: dict) -> dict | None:
    vid = r.get("videoId")
    if not vid:
        return None
    owner = r.get("ownerText") or r.get("shortBylineText") or r.get("longBylineText")
    duration = text(r.get("lengthText")) or find_duration(r.get("thumbnailOverlays"))
    badges = " ".join(walk_strings(r.get("badges") or [])).upper()
    views = text(r.get("shortViewCountText") or r.get("viewCountText"))
    published = text(r.get("publishedTimeText"))
    live = "LIVE" in badges or (not duration and "watching" in views)
    return make_item(
        vid, text(r.get("title")), text(owner), find_channel_id(owner),
        duration, " • ".join(x for x in (views, published) if x), is_live=live,
    )


def _parse_lockup(r: dict) -> dict | None:
    if r.get("contentType") != "LOCKUP_CONTENT_TYPE_VIDEO":
        return None
    vid = r.get("contentId")
    meta = (r.get("metadata") or {}).get("lockupMetadataViewModel") or {}
    title = text(meta.get("title"))
    parts: list[str] = []
    rows = (((meta.get("metadata") or {}).get("contentMetadataViewModel") or {})
            .get("metadataRows") or [])
    for row in rows:
        for p in row.get("metadataParts") or []:
            t = text(p.get("text"))
            if t:
                parts.append(t)
    duration = find_duration(r.get("contentImage"))
    live = any("LIVE" == s.upper() for s in walk_strings(r.get("contentImage")))
    return make_item(
        vid, title, parts[0] if parts else "", find_channel_id(r.get("metadata")),
        duration, " • ".join(parts[1:]), is_live=live,
    )


def _parse_short(r: dict) -> dict | None:
    vid = r.get("videoId")
    if not vid:
        for d in walk(r.get("onTap")):
            if "reelWatchEndpoint" in d:
                vid = d["reelWatchEndpoint"].get("videoId")
                break
    if not vid:
        return None
    title = text(r.get("headline")) or text(
        (r.get("overlayMetadata") or {}).get("primaryText"))
    return make_item(vid, title, is_short=True)


PARSERS = {
    "videoRenderer": _parse_video_renderer,
    "compactVideoRenderer": _parse_video_renderer,
    "gridVideoRenderer": _parse_video_renderer,
    "playlistVideoRenderer": _parse_video_renderer,
    "lockupViewModel": _parse_lockup,
    "reelItemRenderer": _parse_short,
    "shortsLockupViewModel": _parse_short,
}


def extract_items(data) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()

    def visit(node):
        if isinstance(node, dict):
            for key, parser in PARSERS.items():
                if key in node and isinstance(node[key], dict):
                    try:
                        item = parser(node[key])
                    except Exception:  # noqa: BLE001 - one bad card shouldn't kill a feed
                        item = None
                    if item and item["id"] not in seen and item["title"]:
                        seen.add(item["id"])
                        items.append(item)
                    return
            for v in node.values():
                visit(v)
        elif isinstance(node, list):
            for v in node:
                visit(v)

    visit(data)
    return items


def _grid_entries(data) -> list | None:
    """Top-level entries of a rich grid (first page) or its continuation."""
    for d in walk(data):
        grid = d.get("richGridRenderer")
        if isinstance(grid, dict) and isinstance(grid.get("contents"), list):
            return grid["contents"]
    for d in walk(data):
        action = d.get("appendContinuationItemsAction")
        if isinstance(action, dict) and isinstance(action.get("continuationItems"), list):
            return action["continuationItems"]
    return None


def extract_blocks(data) -> list[dict]:
    """Home-style feeds: keep YouTube's shelves (sports, news, Shorts...) as
    separate titled sections instead of mixing them into the main grid."""
    entries = _grid_entries(data)
    if entries is None:
        return [{"type": "grid", "items": extract_items(data)}]
    blocks: list[dict] = []
    for entry in entries:
        if "richSectionRenderer" in entry:
            content = entry["richSectionRenderer"].get("content") or {}
            shelf = next(iter(content.values()), {}) if content else {}
            title = text(shelf.get("title")) if isinstance(shelf, dict) else ""
            items = extract_items(content)
            if items:
                blocks.append({"type": "shelf", "title": title or "More from YouTube",
                               "items": items})
        elif "richItemRenderer" in entry:
            items = extract_items(entry)
            if not items:
                continue
            if blocks and blocks[-1]["type"] == "grid":
                blocks[-1]["items"].extend(items)
            else:
                blocks.append({"type": "grid", "items": items})
    return blocks


def find_continuation(data) -> str | None:
    token = None
    for d in walk(data):
        cmd = d.get("continuationCommand")
        if isinstance(cmd, dict) and cmd.get("token"):
            token = cmd["token"]
    return token


def logged_in(data: dict) -> bool | None:
    """YouTube reports whether it saw the request as signed in."""
    for d in walk(data.get("responseContext") or {}):
        if d.get("key") == "logged_in":
            return d.get("value") == "1"
    return None


def feed_message(data: dict) -> str | None:
    """The explanation YouTube shows when a feed is empty (e.g. history off)."""
    for d in walk(data.get("contents") or data):
        for key in ("feedNudgeRenderer", "backgroundPromoRenderer", "messageRenderer"):
            r = d.get(key)
            if isinstance(r, dict):
                title = text(r.get("title"))
                body = text(r.get("subtitle") or r.get("bodyText") or r.get("text"))
                msg = " ".join(x for x in (title + ("." if title and not title.endswith((".", "!", "?")) else ""), body) if x)
                if msg:
                    return msg
    return None


class YouTube:
    def __init__(self, session: aiohttp.ClientSession, accounts: Accounts) -> None:
        self.session = session
        self.accounts = accounts
        self._version = FALLBACK_VERSION
        self._version_at = 0.0

    async def client_version(self) -> str:
        if time.time() - self._version_at < 12 * 3600:
            return self._version
        try:
            async with self.session.get(
                YT, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                html = await r.text()
            m = re.search(r'"INNERTUBE_CLIENT_VERSION":"([\d.]+)"', html)
            if m:
                self._version = m.group(1)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass
        self._version_at = time.time()
        return self._version

    @staticmethod
    def _auth_header(cookies: dict[str, str]) -> str | None:
        ts = str(int(time.time()))
        parts = []
        for cname, label in (("SAPISID", "SAPISIDHASH"),
                             ("__Secure-1PAPISID", "SAPISID1PHASH"),
                             ("__Secure-3PAPISID", "SAPISID3PHASH")):
            value = cookies.get(cname)
            if not value and cname == "SAPISID":
                value = cookies.get("__Secure-3PAPISID")
            if value:
                digest = hashlib.sha1(f"{ts} {value} {YT}".encode()).hexdigest()
                parts.append(f"{label} {ts}_{digest}")
        return " ".join(parts) or None

    async def call(self, endpoint: str, body: dict, slot: str | None = None,
                   cookies: dict | None = None) -> dict:
        version = await self.client_version()
        headers = {
            "User-Agent": UA,
            "Content-Type": "application/json",
            "Origin": YT,
            "Referer": YT + "/",
            "Accept-Language": "en-US,en;q=0.9",
            "X-Youtube-Client-Name": "1",
            "X-Youtube-Client-Version": version,
        }
        if cookies is None and slot:
            cookies = self.accounts.cookie_dict(slot)
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            auth = self._auth_header(cookies)
            if auth:
                headers["Authorization"] = auth
                headers["X-Goog-AuthUser"] = "0"
                headers["X-Origin"] = YT
        payload = {
            "context": {"client": {
                "clientName": "WEB", "clientVersion": version, "hl": "en", "gl": "US",
            }},
            **body,
        }
        async with self.session.post(
            f"{YT}/youtubei/v1/{endpoint}?prettyPrint=false",
            json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=15),
        ) as r:
            if slot and r.cookies and self.accounts.meta(slot).get("method") != "browser":
                # Browser sign-ins are renewed only by their own browser profile.
                self.accounts.update_cookies(slot, {k: m.value for k, m in r.cookies.items()})
            data = await r.json(content_type=None)
            if r.status >= 400:
                msg = (data.get("error") or {}).get("message") if isinstance(data, dict) else None
                raise RuntimeError(f"YouTube returned {r.status}: {msg or 'error'}")
            return data

    # ---- account check -------------------------------------------------
    async def whoami(self, cookies: dict[str, str]) -> dict:
        data = await self.call("account/account_menu", {}, cookies=cookies)
        for d in walk(data):
            hdr = d.get("activeAccountHeaderRenderer")
            if isinstance(hdr, dict):
                photos = (hdr.get("accountPhoto") or {}).get("thumbnails") or []
                return {
                    "name": text(hdr.get("accountName")),
                    "handle": text(hdr.get("channelHandle")),
                    "photo": photos[-1]["url"] if photos else "",
                }
        raise ValueError("YouTube didn't accept these cookies as signed in. "
                         "They may have expired. Export them again.")

    async def check(self, slot: str) -> bool:
        """Is this account's sign-in still accepted? Records the result."""
        if not self.accounts.has(slot):
            return False
        try:
            await self.whoami(self.accounts.cookie_dict(slot))
        except ValueError:
            self.accounts.set_status(slot, False, "YouTube no longer accepts this sign-in.")
            return False
        except Exception:  # noqa: BLE001 - network trouble isn't an expired sign-in
            return True
        self.accounts.set_status(slot, True)
        return True

    async def rotate(self, slot: str) -> None:
        """Ask Google to rotate the session cookies, as an open browser tab does."""
        cookies = self.accounts.cookie_dict(slot)
        if not cookies:
            return
        try:
            async with self.session.post(
                "https://accounts.youtube.com/RotateCookies",
                data='[000,"-0000000000000000000"]',
                headers={"User-Agent": UA, "Content-Type": "application/json", "Origin": YT,
                         "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200 and r.cookies:
                    self.accounts.update_cookies(slot, {k: m.value for k, m in r.cookies.items()})
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

    # ---- feeds -----------------------------------------------------------
    async def feed(self, name: str, continuation: str | None = None) -> dict:
        if name not in FEEDS:
            raise ValueError("Unknown feed")
        if not self.accounts.has("browse"):
            raise NeedsAccount("Sign in your main (browse) account in Settings to see this.")
        body = {"continuation": continuation} if continuation else {"browseId": FEEDS[name]}
        data = await self.call("browse", body, "browse")
        blocks = extract_blocks(data)
        page = {"blocks": blocks, "items": [i for b in blocks for i in b["items"]],
                "continuation": find_continuation(data)}
        if not page["items"] and not continuation:
            self._save_debug(f"feed-{name}", data)
            if logged_in(data) is False:
                page["signed_out"] = True
                page["message"] = (
                    "YouTube treated this request as signed out, so your main account's "
                    "sign-in has probably expired. Sign in again in Settings (use a fresh "
                    "private window and close it without signing out).")
            else:
                page["message"] = feed_message(data)
        return page

    @staticmethod
    def _save_debug(name: str, data: dict) -> None:
        try:
            folder = DATA_DIR / "debug"
            folder.mkdir(exist_ok=True)
            (folder / f"{name}.json").write_text(json.dumps(data))
        except OSError:
            pass

    async def search(self, query: str, continuation: str | None = None) -> dict:
        slot = "browse" if self.accounts.has("browse") else None
        body = ({"continuation": continuation} if continuation
                else {"query": query, "params": "EgIQAQ=="})  # videos only
        data = await self.call("search", body, slot)
        return {"items": extract_items(data), "continuation": find_continuation(data)}

    async def channel(self, channel_id: str, continuation: str | None = None) -> dict:
        slot = "browse" if self.accounts.has("browse") else None
        body = ({"continuation": continuation} if continuation
                else {"browseId": channel_id, "params": "EgZ2aWRlb3PyBgQKAjoA"})  # Videos tab
        data = await self.call("browse", body, slot)
        name = ((data.get("metadata") or {}).get("channelMetadataRenderer") or {}).get("title", "")
        items = []
        for item in extract_items(data):
            # On a channel page the first metadata line is views, not the channel.
            item["meta"] = " • ".join(x for x in (item["channel"], item["meta"]) if x)
            item["channel"], item["channel_id"] = name, channel_id
            items.append(item)
        return {"items": items, "continuation": find_continuation(data), "title": name}

    async def related(self, video_id: str, personalized: bool) -> dict:
        slot = "browse" if personalized and self.accounts.has("browse") else None
        data = await self.call("next", {"videoId": video_id}, slot)
        autoplay_id = None
        for d in walk(data):
            av = d.get("autoplayVideo")
            if isinstance(av, dict):
                autoplay_id = (av.get("watchEndpoint") or {}).get("videoId")
                if autoplay_id:
                    break
        if not autoplay_id:
            for d in walk(data):
                par = d.get("playerOverlayAutoplayRenderer")
                if isinstance(par, dict) and par.get("videoId"):
                    autoplay_id = par["videoId"]
                    break
        secondary = (((data.get("contents") or {}).get("twoColumnWatchNextResults") or {})
                     .get("secondaryResults")) or data
        items = [i for i in extract_items(secondary) if i["id"] != video_id]
        return {"autoplay": autoplay_id, "items": items}
