"""Phone notifications through Home Assistant, and the taps that come back."""

import asyncio
import logging
import os

import aiohttp

log = logging.getLogger("homeassistant")
EVENT = "mobile_app_notification_action"


class HomeAssistant:
    def __init__(self, http, service):
        self.http = http
        self.service = service
        self.url = os.environ.get("ANIMAL_CAM_HA_URL", "http://supervisor/core")
        self.token = os.environ["SUPERVISOR_TOKEN"]

    async def notify(self, message, title="Animal Cam", **data):
        """Send a notification. Returns False, after logging, if it didn't go out."""
        try:
            async with self.http.post(
                f"{self.url}/api/services/notify/{self.service}",
                headers={"Authorization": f"Bearer {self.token}"},
                json={"title": title, "message": message, "data": data},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status < 300:
                    return True
                log.error("Notification failed (%s). Check that notify.%s exists.",
                          response.status, self.service)
        except (aiohttp.ClientError, TimeoutError) as error:
            log.error("Notification failed: %s", error)
        return False

    async def clear(self, tag):
        await self.notify("clear_notification", tag=tag)

    async def listen(self, on_action, on_connect):
        """Deliver notification taps forever, reconnecting when Home Assistant restarts."""
        delay = 5
        while True:
            try:
                async with self.http.ws_connect(f"{self.url}/websocket", heartbeat=30) as ws:
                    await ws.receive_json()
                    await ws.send_json({"type": "auth", "access_token": self.token})
                    if (await ws.receive_json())["type"] != "auth_ok":
                        raise RuntimeError("Home Assistant refused the connection")
                    await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": EVENT})
                    if not (await ws.receive_json()).get("success"):
                        raise RuntimeError("could not subscribe to notification taps")
                    log.info("Connected to Home Assistant")
                    delay = 5
                    await on_connect()
                    async for message in ws:
                        if message.type is not aiohttp.WSMsgType.TEXT:
                            break
                        body = message.json()
                        if body.get("type") != "event":
                            continue
                        data = body["event"]["data"]
                        try:
                            await on_action(str(data.get("action", "")), data.get("reply_text"))
                        except Exception:
                            log.exception("Could not handle a notification tap")
            except (aiohttp.ClientError, TimeoutError, RuntimeError, TypeError) as error:
                log.warning("Home Assistant connection problem: %s", error)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
