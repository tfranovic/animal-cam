"""Per-camera settings, read from options.json."""

import json
from dataclasses import dataclass
from pathlib import Path

OPTIONS_FILE = Path(__file__).resolve().parent / "options.json"
FRAMINGS = ("landscape", "square", "portrait")  # portrait is 4:5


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


def load(path=OPTIONS_FILE):
    """Return {camera name: settings}. Cameras not listed use the defaults."""
    cameras = {}
    for entry in json.loads(Path(path).read_text())["cameras"]:
        entry = dict(entry)
        name = entry.pop("name")
        cameras[name] = CameraSettings(**entry)
    return cameras
