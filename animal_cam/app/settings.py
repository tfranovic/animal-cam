"""Paths and options. Home Assistant writes the options to /data/options.json."""

import datetime as dt
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

LOCAL = Path(__file__).resolve().parents[2] / ".local" if "ANIMAL_CAM_DATA" not in os.environ else None
DATA = Path(os.environ.get("ANIMAL_CAM_DATA") or LOCAL)
MEDIA = Path(os.environ.get("ANIMAL_CAM_MEDIA") or DATA / "media")
MODELS = Path(os.environ.get("ANIMAL_CAM_MODELS") or DATA / "models")
CLIPS = MEDIA / "originals"
READY = MEDIA / "ready"

FRAMINGS = ("landscape", "square", "portrait")  # portrait is 4:5
EASTERN = ZoneInfo("America/New_York")
MODES = ("ask_always", "auto_when_sure")
INSTAGRAM_KEYS = ("instagram_token", "r2_endpoint", "r2_bucket", "r2_access_key_id",
                  "r2_secret_access_key")


@dataclass(frozen=True)
class CameraSettings:
    framing: str = "landscape"
    crop_position: int = 50  # horizontal centre of the crop, 0 (left) to 100 (right)
    audio: bool = False
    caption: str = ""

    def __post_init__(self):
        if self.framing not in FRAMINGS:
            raise ValueError(f"framing must be one of {FRAMINGS}, not {self.framing!r}")
        if type(self.crop_position) is not int or not 0 <= self.crop_position <= 100:
            raise ValueError("crop_position must be a whole number from 0 to 100")
        if type(self.audio) is not bool:
            raise ValueError("audio must be true or false")


@dataclass(frozen=True)
class Options:
    blink_username: str
    blink_password: str = field(repr=False)
    notify_service: str
    mode: str
    poll_seconds: int
    cameras: dict
    post_to_instagram: bool = False
    max_posts_per_day: int = 20
    catch_up_days: int = 7
    instagram_token: str = field(default="", repr=False)
    r2_endpoint: str = ""
    r2_bucket: str = ""
    r2_access_key_id: str = field(default="", repr=False)
    r2_secret_access_key: str = field(default="", repr=False)

    def __post_init__(self):
        missing = [name for name in INSTAGRAM_KEYS if not getattr(self, name)]
        if self.post_to_instagram and missing:
            raise ValueError("post_to_instagram is on, but these are empty: " + ", ".join(missing))

    def camera(self, name):
        return self.cameras.get(name, CameraSettings())


def eastern(created_at):
    return dt.datetime.fromisoformat(created_at).astimezone(EASTERN)


def load(path=None):
    raw = json.loads(Path(path or DATA / "options.json").read_text())
    if raw["mode"] not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    cameras = {}
    for entry in raw["cameras"]:
        entry = dict(entry)
        name = entry.pop("name")
        cameras[name] = CameraSettings(**entry)
    return Options(
        blink_username=raw["blink_username"],
        blink_password=raw["blink_password"],
        notify_service=raw["notify_service"].removeprefix("notify."),
        mode=raw["mode"],
        poll_seconds=max(60, int(raw["poll_seconds"])),
        cameras=cameras,
        post_to_instagram=raw.get("post_to_instagram", False),
        max_posts_per_day=raw.get("max_posts_per_day", 20),
        catch_up_days=raw.get("catch_up_days", 7),
        **{key: (raw.get(key) or "").strip() for key in INSTAGRAM_KEYS},
    )
