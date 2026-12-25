"""Publish Reels with the official Instagram API.

Meta has two kinds of token. Newer apps use Unified login (graph.facebook.com), whose
tokens can't be renewed here but may never expire. Older apps use Instagram login
(graph.instagram.com, tokens starting with "IG"), renewed weekly.
"""

import asyncio
import hashlib
import json
import logging
import os
import time

import aiohttp

import settings

log = logging.getLogger("instagram")
INSTAGRAM_HOST = "https://graph.instagram.com"
UNIFIED_HOST = "https://graph.facebook.com"
VERSION = "v27.0"
TOKEN_FILE = settings.DATA / "instagram_token.json"
REFRESH_SECONDS = 7 * 86400  # tokens last 60 days
EXPIRY_CHECK_SECONDS = 86400
EXPIRY_WARNING_DAYS = 10
POLL_SECONDS = 20
POLL_TRIES = 30


class InstagramError(Exception):
    """Instagram gave a definite refusal."""


class Instagram:
    def __init__(self, http, token, host=None):
        self.http = http
        self.unified = not token.startswith("IG")
        self.host = host or (UNIFIED_HOST if self.unified else INSTAGRAM_HOST)
        self.expiry_checked = 0
        self.configured = hashlib.sha256(token.encode()).hexdigest()
        self.token, self.since = token, None
        if TOKEN_FILE.exists():
            saved = json.loads(TOKEN_FILE.read_text())
            if saved["configured"] == self.configured:  # else a new one was entered
                self.token, self.since = saved["token"], saved["since"]
        if self.since is None:
            self._save(token)
        self.user_id = None
        self.captions = True  # whether the last list of posts came with captions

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
        if self.unified:
            accounts = (await self._call("GET", f"{VERSION}/me/assigned_instagram_accounts",
                                         {"fields": "id,username"})).get("data") or []
            if len(accounts) != 1:
                names = ", ".join(a.get("username", "?") for a in accounts) or "none"
                raise InstagramError("The token must cover exactly one Instagram account, "
                                     f"but it covers: {names}. Generate a new token.")
            self.user_id = accounts[0]["id"]
            return accounts[0].get("username")
        data = await self._call("GET", f"{VERSION}/me", {"fields": "user_id,username"})
        if isinstance(data.get("data"), list):
            data = data["data"][0]
        self.user_id = data["user_id"]
        return data.get("username")

    async def refresh(self):
        """Keep the token alive. Returns a warning for the user, or None."""
        if self.unified:
            return await self._expiry_warning()
        if time.time() - self.since < REFRESH_SECONDS:
            return
        data = await self._call("GET", "refresh_access_token",
                                {"grant_type": "ig_refresh_token", "access_token": self.token})
        self._save(data["access_token"])
        log.info("Renewed the Instagram token")

    async def _expiry_warning(self):
        if time.time() - self.expiry_checked < EXPIRY_CHECK_SECONDS:
            return None
        self.expiry_checked = time.time()
        try:
            data = (await self._call("GET", f"{VERSION}/debug_token",
                                     {"input_token": self.token}))["data"]
        except (InstagramError, KeyError) as error:
            log.warning("Could not read when the Instagram token expires: %s", error)
            return None
        expires = data.get("expires_at") or 0
        if not expires:
            log.info("The Instagram token doesn't expire")
            return None
        days = int((expires - time.time()) // 86400)
        log.info("The Instagram token expires in %d days", days)
        if days <= EXPIRY_WARNING_DAYS:
            return (f"Your Instagram token expires in {days} days. Generate a new one in your "
                    "Meta app and enter it in the add-on.")
        return None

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
        """Publish a prepared video. Returns the new post's id."""
        return (await self._call("POST", f"{VERSION}/{self.user_id}/media_publish",
                                 body={"creation_id": container})).get("id")

    async def permalink(self, media_id):
        return (await self._call("GET", f"{VERSION}/{media_id}",
                                 {"fields": "permalink"})).get("permalink")

    async def posts(self):
        """Every post on the account, newest first. Raises rather than return part of the list."""
        fields = "id,caption,timestamp,permalink"
        try:
            found = await self._posts(fields)
            self.captions = not found or any("caption" in post for post in found)
            return found
        except InstagramError as error:  # captions may not be offered with Unified login
            log.warning("Could not read captions (%s); comparing without them", error)
            self.captions = False
            return await self._posts("id,timestamp,permalink")

    async def _posts(self, fields):
        found, after = [], None
        while True:
            params = {"fields": fields, "limit": "100", **({"after": after} if after else {})}
            page = await self._call("GET", f"{VERSION}/{self.user_id}/media", params)
            found += page["data"]
            paging = page.get("paging") or {}
            previous, after = after, (paging.get("cursors") or {}).get("after")
            if not paging.get("next"):
                return found
            if not after or after == previous:
                raise InstagramError("Instagram's list of posts could not be read completely")
