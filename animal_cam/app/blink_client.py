"""Blink access: log in, list clips and download them. Never changes anything on Blink."""

import json
import os
import re

from blinkpy.auth import Auth, BlinkTwoFARequiredError
from blinkpy.blinkpy import Blink

import settings

SESSION_FILE = settings.DATA / "blink_session.json"


class LoginFailed(Exception):
    """Blink could not be reached or refused the login."""


def save_session(auth):
    """Store login tokens (never the password), readable only by this user."""
    data = {k: v for k, v in auth.login_attributes.items() if k != "password"}
    tmp = SESSION_FILE.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    tmp.replace(SESSION_FILE)


async def login(http, username, password, ask_code):
    """Log in, reusing the saved session. ask_code() supplies a verification code."""
    saved = json.loads(SESSION_FILE.read_text()) if SESSION_FILE.exists() else {}
    if saved.get("username") != username:
        saved = {}  # a different account must not reuse the old tokens
    blink = Blink(session=http)
    blink.auth = Auth({**saved, "username": username, "password": password},
                      no_prompt=True, session=http)
    try:
        ok = await blink.start()
    except BlinkTwoFARequiredError:
        ok = await blink.send_2fa_code(await ask_code())
    if blink.auth.token:
        save_session(blink.auth)
    if not ok:
        raise LoginFailed("Blink login failed")
    return blink


def clip_name(clip):
    return re.sub(r"[^\w-]+", "_", f"{clip['created_at']}_{clip['device_name']}") + ".mp4"


async def download(blink, clip):
    path = settings.CLIPS / clip_name(clip)
    response = await blink.do_http_get(clip["media"])
    if response is None or response.status != 200:
        raise RuntimeError(f"download returned {getattr(response, 'status', 'nothing')}")
    data = await response.read()
    if b"ftyp" not in data[:16]:
        raise RuntimeError("download is not an MP4")
    path.write_bytes(data)
    return path
