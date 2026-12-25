"""Paths and options. Home Assistant writes the options to /data/options.json."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

LOCAL = Path(__file__).resolve().parents[2] / ".local" if "ANIMAL_CAM_DATA" not in os.environ else None
DATA = Path(os.environ.get("ANIMAL_CAM_DATA") or LOCAL)
MEDIA = Path(os.environ.get("ANIMAL_CAM_MEDIA") or DATA / "media")
MODELS = Path(os.environ.get("ANIMAL_CAM_MODELS") or DATA / "models")
CLIPS = MEDIA / "originals"
READY = MEDIA / "ready"

FRAMINGS = ("landscape", "square", "portrait")  # portrait is 4:5
MODES = ("ask_always", "auto_when_sure")


@dataclass(frozen=True)
class CameraSettings:
    framing: str = "landscape"
    crop_position: int = 50  # horizontal centre of the crop, 0 (left) to 100 (right)
    audio: bool = False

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

    def camera(self, name):
        return self.cameras.get(name, CameraSettings())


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
    )
