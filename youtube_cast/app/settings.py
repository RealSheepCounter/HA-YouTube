"""Persistent settings stored in /data/settings.json."""
from __future__ import annotations

import json
import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

PORT = int(os.environ.get("PORT", "8765"))

SPONSOR_CATEGORIES = [
    "sponsor", "selfpromo", "interaction", "intro", "outro",
    "preview", "music_offtopic", "filler",
]

DEFAULTS: dict = {
    "device_uuid": None,
    "device_name": None,
    "quality": "1080",            # 480 | 720 | 1080 | 1440 | 2160
    "autoplay": True,
    "countdown": 5,               # seconds before autoplaying the next video
    "hide_shorts": True,
    "sponsorblock": ["sponsor", "selfpromo", "interaction"],
    "personalize_up_next": False,  # use the browse account for "up next"
    "playback_account_mode": "fallback",  # fallback | always | never
    "stream_host": "",            # override the IP the TV uses to reach us
    "devices": {},                # per-TV prefs: {uuid: {"codec", "audio_delay_ms"}}
    "hidden_sections": [],        # Home categories you collapsed/hid (lowercase titles)
    "hidden_channels": [],        # [{"id", "name"}] never shown in feeds
}

DEVICE_DEFAULTS = {"codec": "vp9", "audio_delay_ms": 0}
CODECS = ("vp9", "h264", "av1")


def _valid_devices(v) -> bool:
    if not isinstance(v, dict):
        return False
    for prefs in v.values():
        if not isinstance(prefs, dict):
            return False
        if prefs.get("codec", "vp9") not in CODECS:
            return False
        delay = prefs.get("audio_delay_ms", 0)
        if not isinstance(delay, int) or not -2000 <= delay <= 2000:
            return False
    return True

VALIDATORS = {
    "quality": lambda v: v in ("480", "720", "1080", "1440", "2160"),
    "devices": _valid_devices,
    "hidden_sections": lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
    "hidden_channels": lambda v: isinstance(v, list) and all(
        isinstance(x, dict) and isinstance(x.get("id"), str) for x in v),
    "autoplay": lambda v: isinstance(v, bool),
    "countdown": lambda v: isinstance(v, int) and 0 <= v <= 30,
    "hide_shorts": lambda v: isinstance(v, bool),
    "sponsorblock": lambda v: isinstance(v, list) and all(c in SPONSOR_CATEGORIES for c in v),
    "personalize_up_next": lambda v: isinstance(v, bool),
    "playback_account_mode": lambda v: v in ("fallback", "always", "never"),
    "stream_host": lambda v: isinstance(v, str) and len(v) < 256,
    "device_uuid": lambda v: v is None or isinstance(v, str),
    "device_name": lambda v: v is None or isinstance(v, str),
}


class Settings:
    def __init__(self) -> None:
        self.path = DATA_DIR / "settings.json"
        self.data = dict(DEFAULTS)
        if self.path.exists():
            try:
                self.data.update(json.loads(self.path.read_text()))
            except (OSError, ValueError):
                pass
        # 1.1.0: an earlier bug saved H.264 for a TV after any hiccup. Undo once.
        if not self.data.get("_codec_reset_110"):
            for prefs in self.data.get("devices", {}).values():
                if prefs.get("codec") == "h264":
                    prefs["codec"] = "vp9"
            self.data["_codec_reset_110"] = True
            self._save()

    def __getitem__(self, key: str):
        return self.data.get(key, DEFAULTS.get(key))

    def device(self, uuid: str | None = None) -> dict:
        uuid = uuid or self["device_uuid"]
        return {**DEVICE_DEFAULTS, **(self["devices"].get(uuid or "", {}))}

    def update_device(self, uuid: str, changes: dict) -> dict:
        devices = dict(self["devices"])
        devices[uuid] = {**self.device(uuid), **changes}
        self.update({"devices": devices})
        return devices[uuid]

    def update(self, changes: dict) -> dict:
        for key, value in changes.items():
            check = VALIDATORS.get(key)
            if check is None:
                raise ValueError(f"Unknown setting: {key}")
            if not check(value):
                raise ValueError(f"Invalid value for {key}")
            self.data[key] = value
        self._save()
        return self.data

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)
