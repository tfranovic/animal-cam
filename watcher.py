"""Watch Blink for new cloud clips, download them and make Instagram-ready copies.

Nothing is posted anywhere. Finished videos go to ready/.
Per-camera framing and audio are set in options.json.

Usage:
  .venv/bin/python watcher.py                      # watch for clips from now on
  .venv/bin/python watcher.py --once --backfill 2  # process the 2 newest and exit
"""

import argparse
import asyncio
import datetime as dt
import json
import logging
import sqlite3
import subprocess
from pathlib import Path

from aiohttp import ClientSession
from dateutil.parser import isoparse

import detect
import settings
from blink_test import CLIPS_DIR, ROOT, clip_path, login, save_session

READY_DIR = ROOT / "ready"
DB_FILE = ROOT / "state.db"
LOOKBACK = dt.timedelta(hours=24)  # clips can reach the cloud late
MIN_SECONDS = 3  # Instagram's minimum Reel length
log = logging.getLogger("watcher")


def open_db(path=DB_FILE):
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE IF NOT EXISTS clips (id TEXT PRIMARY KEY, camera TEXT, "
        "created_at TEXT, status TEXT, ready_path TEXT)"
    )
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    # Clips recorded before the first run are ignored, unless --backfill is used.
    db.execute(
        "INSERT OR IGNORE INTO meta VALUES ('started_at', ?)",
        (dt.datetime.now(dt.timezone.utc).isoformat(),),
    )
    db.commit()
    return db


def clip_id(clip):
    return str(clip.get("id") or clip["media"])


def select_new(db, clips, backfill=0):
    """Return unprocessed clips, oldest first."""
    started = isoparse(
        db.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()[0]
    )
    done = {row[0] for row in db.execute("SELECT id FROM clips")}
    clips = sorted(
        (c for c in clips if not c.get("deleted")),
        key=lambda c: isoparse(c["created_at"]),
    )
    extra = {clip_id(c) for c in clips[-backfill:]} if backfill else set()
    return [
        c
        for c in clips
        if clip_id(c) not in done
        and (isoparse(c["created_at"]) >= started or clip_id(c) in extra)
    ]


def probe_seconds(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout
    return float(json.loads(out)["format"]["duration"])


def video_filter(cam):
    """Fit the clip on a 1080x1920 canvas over a blurred copy of itself."""
    crop = ""
    if cam.framing != "landscape":
        width = "ih" if cam.framing == "square" else "ih*4/5"
        x = f"max(0,min(iw-ow,iw*{cam.crop_position / 100}-ow/2))"
        crop = f"crop=w='min(iw,{width})':h=ih:x='{x}':y=0,"
    return (
        "[0:v:0]fps=30,split=2[a][b];"
        "[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
        "gblur=sigma=12,scale=1080:1920,setsar=1[bg];"
        f"[b]{crop}scale=1080:-2,setsar=1[fg];"
        "[bg][fg]overlay=0:(H-h)/2:shortest=1,format=yuv420p[v]"
    )


def convert(src, dst, cam):
    """Make a 9:16 H.264 MP4 that meets Instagram's Reel specs."""
    audio = (
        ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k", "-ar", "48000"]
        if cam.audio else ["-an"]
    )
    tmp = dst.with_suffix(".part.mp4")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src),
         "-filter_complex", video_filter(cam), "-map", "[v]", *audio,
         "-map_metadata", "-1",
         "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-maxrate", "20M",
         "-bufsize", "40M", "-g", "60", "-bf", "0", "-flags", "+cgop",
         "-use_editlist", "0", "-movflags", "+faststart", str(tmp)],
        check=True, capture_output=True, text=True, timeout=600,
    )
    tmp.replace(dst)


async def download(blink, clip):
    path = clip_path(clip["device_name"], clip["created_at"])
    response = await blink.do_http_get(clip["media"])
    if response is None or response.status != 200:
        raise RuntimeError(f"download returned {getattr(response, 'status', 'nothing')}")
    data = await response.read()
    if b"ftyp" not in data[:16]:
        raise RuntimeError("download is not an MP4")
    path.write_bytes(data)
    return path


async def process(blink, db, clip, cameras):
    src = await download(blink, clip)
    ready = None
    if await asyncio.to_thread(probe_seconds, src) < MIN_SECONDS:
        status, reason = "too_short", f"under {MIN_SECONDS} seconds"
    else:
        cam = cameras.get(clip["device_name"], settings.CameraSettings())
        ready = READY_DIR / src.name
        await asyncio.to_thread(convert, src, ready, cam)
        try:
            status, reason = await asyncio.to_thread(detect.decide, src)
        except Exception as error:  # never auto-approve what couldn't be checked
            status, reason = "ask", f"check failed: {error}"
    db.execute(
        "INSERT INTO clips VALUES (?, ?, ?, ?, ?)",
        (clip_id(clip), clip["device_name"], clip["created_at"], status,
         str(ready) if ready else None),
    )
    db.commit()
    log.info("%s (%s): %s %s", status, reason, clip["device_name"], ready or src)


async def poll(blink, db, cameras, backfill=0):
    lookback = dt.timedelta(days=30) if backfill else LOOKBACK
    since = (dt.datetime.now(dt.timezone.utc) - lookback).isoformat()
    clips = await blink.get_videos_metadata(since=since)
    save_session(blink.auth)  # tokens can rotate during any request
    new = select_new(db, clips, backfill)
    log.info("%d clips listed, %d new", len(clips), len(new))
    failed = 0
    for clip in new:
        try:
            await process(blink, db, clip, cameras)
        except Exception as error:  # left unrecorded, so the next poll retries it
            failed += 1
            detail = getattr(error, "stderr", None) or error
            log.error("%s %s failed: %s", clip["device_name"], clip["created_at"], detail)
        await asyncio.sleep(2)
    return failed


async def main(args):
    CLIPS_DIR.mkdir(exist_ok=True)
    READY_DIR.mkdir(exist_ok=True)
    cameras = settings.load()
    db = open_db()
    async with ClientSession() as http:
        blink = await login(http)
        if args.once:
            return await poll(blink, db, cameras, args.backfill)
        backfill = args.backfill
        while True:
            try:
                await poll(blink, db, cameras, backfill)
                backfill = 0
            except Exception:
                log.exception("Poll failed; trying again later")
            await asyncio.sleep(args.interval)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    parser.add_argument("--backfill", type=int, default=0, metavar="N", help="also process the N newest existing clips")
    parser.add_argument("--interval", type=int, default=120, help="seconds between polls (minimum 60)")
    args = parser.parse_args()
    if args.interval < 60 or args.backfill < 0:
        parser.error("--interval must be at least 60 and --backfill at least 0")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("blinkpy").setLevel(logging.WARNING)
    try:
        raise SystemExit(1 if asyncio.run(main(args)) else 0)
    except KeyboardInterrupt:
        pass
