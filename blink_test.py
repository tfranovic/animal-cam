"""Read-only Blink check: log in, list cameras and recent clips, download the newest.

Usage: .venv/bin/python blink_test.py [--days 7] [--debug]
"""

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import re
from pathlib import Path

from aiohttp import ClientSession
from blinkpy.auth import Auth, BlinkTwoFARequiredError
from blinkpy.blinkpy import Blink

ROOT = Path(__file__).resolve().parent
SESSION_FILE = ROOT / ".blink_session.json"
CLIPS_DIR = ROOT / "clips"


def save_session(auth):
    """Store login tokens (never the password), readable only by this user."""
    data = {k: v for k, v in auth.login_attributes.items() if k != "password"}
    tmp = SESSION_FILE.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    tmp.replace(SESSION_FILE)


async def login(http):
    saved = json.loads(SESSION_FILE.read_text()) if SESSION_FILE.exists() else {}
    blink = Blink(session=http)
    # With a saved token there is no password, so don't let blinkpy ask for one.
    blink.auth = Auth(saved, no_prompt=bool(saved.get("refresh_token")), session=http)
    try:
        ok = await blink.start()
    except BlinkTwoFARequiredError:
        code = input("Code Blink sent you (SMS/email): ").strip()
        ok = await blink.send_2fa_code(code)
    if blink.auth.token:
        save_session(blink.auth)
    if not ok:
        raise SystemExit(
            "Login or setup failed; see the messages above. If a saved login has "
            f"expired, delete {SESSION_FILE} and run this again. Avoid rapid retries."
        )
    return blink


def clip_path(camera, created):
    name = re.sub(r"[^\w-]+", "_", f"{created}_{camera}")
    return CLIPS_DIR / f"{name}.mp4"


async def download_cloud(blink, clip):
    path = clip_path(clip["device_name"], clip["created_at"])
    response = await blink.do_http_get(clip["media"])
    if response is None or response.status != 200:
        status = getattr(response, "status", "no response")
        raise SystemExit(f"Cloud clip download failed: {status}")
    path.write_bytes(await response.read())
    return path


async def download_local(blink, item):
    path = clip_path(item.name, item.created_at.isoformat())
    print("Asking the sync module to upload the clip; this can take a minute...")
    await item.prepare_download(blink)
    if not await item.download_video(blink, str(path)):
        raise SystemExit("Local clip download failed.")
    return path


async def main(days):
    async with ClientSession() as http:
        blink = await login(http)
        print("\nLogged in.\n\nCameras:")
        for name, camera in blink.cameras.items():
            print(f"  - {name} (type: {camera.product_type}, armed: {camera.arm})")

        since = (dt.datetime.now().astimezone() - dt.timedelta(days=days)).isoformat()
        videos = await blink.get_videos_metadata(since=since)
        cloud = sorted(
            (v for v in videos if not v.get("deleted")),
            key=lambda v: v["created_at"],
            reverse=True,
        )
        print(f"\nCloud clips, last {days} days: {len(cloud)}")
        for v in cloud[:10]:
            print(f"  {v['created_at']}  {v['device_name']}")

        local = []
        for name, sync in blink.sync.items():
            print(f"\nSync module '{name}': local storage active: {sync.local_storage}")
            if sync.local_storage:
                await sync.update_local_storage_manifest()
                items = list(sync._local_storage["manifest"])
                print(f"  Local clips: {len(items)}")
                local.extend(items)

        CLIPS_DIR.mkdir(exist_ok=True)
        if cloud:
            path = await download_cloud(blink, cloud[0])
        elif local:
            path = await download_local(blink, max(local, key=lambda i: i.created_at))
        else:
            print("\nLogin works, but no clips were found. Record one and retry.")
            save_session(blink.auth)
            return
        save_session(blink.auth)

        if b"ftyp" not in path.read_bytes()[:16]:
            raise SystemExit(f"Downloaded {path}, but it doesn't look like an MP4.")
        print(f"\nSUCCESS: {path} ({path.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--debug", action="store_true", help="blinkpy debug logging; may print private data")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.WARNING)
    asyncio.run(main(args.days))
