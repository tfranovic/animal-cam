"""Publish Reels with the official Instagram API (Instagram login)."""

import asyncio
import hashlib
import json
import logging
import os
import time

import aiohttp

import settings

log = logging.getLogger("instagram")
HOST = "https://graph.instagram.com"
VERSION = "v27.0"
TOKEN_FILE = settings.DATA / "instagram_token.json"
REFRESH_SECONDS = 7 * 86400  # tokens last 60 days
POLL_SECONDS = 20
POLL_TRIES = 30


class InstagramError(Exception):
    """Instagram gave a definite refusal."""


class Instagram:
    def __init__(self, http, token, host=HOST):
        self.http = http
        self.host = host
        self.configured = hashlib.sha256(token.encode()).hexdigest()
        self.token, self.since = token, None
        if TOKEN_FILE.exists():
            saved = json.loads(TOKEN_FILE.read_text())
            if saved["configured"] == self.configured:  # else a new one was entered
                self.token, self.since = saved["token"], saved["since"]
        if self.since is None:
            self._save(token)
        self.user_id = None

    def _save(self, token):
        self.token, self.since = token, time.time()
        tmp = TOKEN_FILE.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump({"configured": self.configured, "token": token, "since": self.since}, f)
        tmp.replace(TOKEN_FILE)

    async def _call(self, method, path, params=None, body=None):
        async with self.http.request(
            method, f"{self.host}/{path}", params=params, json=body,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=aiohttp.ClientTimeout(total=60),
        ) as response:
            try:
                data = await response.json(content_type=None)
            except ValueError:
                data = {}
            if response.status >= 500:  # may or may not have taken effect
                raise aiohttp.ClientError(f"Instagram server error {response.status}")
            if response.status >= 400 or "error" in data:
                error = data.get("error") or {}
                raise InstagramError(error.get("error_user_msg") or error.get("message")
                                     or f"Instagram error {response.status}")
            return data

    async def connect(self):
        """Look up the account behind the token. Returns its username."""
        data = await self._call("GET", f"{VERSION}/me", {"fields": "user_id,username"})
        if isinstance(data.get("data"), list):
            data = data["data"][0]
        self.user_id = data["user_id"]
        return data.get("username")

    async def refresh(self):
        if time.time() - self.since < REFRESH_SECONDS:
            return
        data = await self._call("GET", "refresh_access_token",
                                {"grant_type": "ig_refresh_token", "access_token": self.token})
        self._save(data["access_token"])
        log.info("Renewed the Instagram token")

    async def prepare(self, video_url, caption):
        """Have Instagram fetch and process the video. Returns the container id."""
        body = {"media_type": "REELS", "video_url": video_url, "caption": caption}
        container = (await self._call("POST", f"{VERSION}/{self.user_id}/media", body=body))["id"]
        for _ in range(POLL_TRIES):
            status = await self.status(container)
            if status == "FINISHED":
                return container
            if status != "IN_PROGRESS":
                raise InstagramError(f"Instagram could not process the video ({status})")
            await asyncio.sleep(POLL_SECONDS)
        raise InstagramError("Instagram took too long to process the video")

    async def status(self, container):
        return (await self._call("GET", f"{VERSION}/{container}",
                                 {"fields": "status_code"}))["status_code"]

    async def has_room(self):
        """Whether Instagram's own rolling 24-hour limit allows another post."""
        try:
            data = (await self._call("GET", f"{VERSION}/{self.user_id}/content_publishing_limit",
                                     {"fields": "quota_usage,config"}))["data"][0]
            return data["quota_usage"] < data["config"]["quota_total"]
        except (InstagramError, KeyError, IndexError, TypeError) as error:
            log.warning("Could not read Instagram's posting limit: %s", error)
            return True  # max_posts_per_day still applies

    async def publish(self, container):
        await self._call("POST", f"{VERSION}/{self.user_id}/media_publish",
                         body={"creation_id": container})
