"""Animal Cam: watch Blink, prepare clips, decide or ask what to post, and post it."""

import asyncio
import datetime as dt
import logging
import secrets

from aiohttp import ClientSession

import blink_client
import detect
import settings
import store as st
import video
from homeassistant import HomeAssistant
from instagram import Instagram
from publisher import Publisher
from r2 import R2

log = logging.getLogger("animal_cam")
LOOKBACK = dt.timedelta(hours=24)  # clips can reach the cloud late
ASK_AT_ONCE = 5  # unanswered questions on the phone at a time
ASK_NEXT = dt.timedelta(hours=1)  # move on from questions ignored for this long
KEEP_READY = dt.timedelta(days=14)  # converted copies; originals are always kept
MIN_SECONDS = 3  # Instagram's minimum Reel length
CODE_TIMEOUT = 600
LOGIN_RETRY_MINUTES = (5, 15, 60, 60, 60)


class App:
    def __init__(self, options, http):
        self.options = options
        self.http = http
        self.store = st.Store(settings.DATA / "animal_cam.db")
        self.ha = HomeAssistant(http, options.notify_service)
        self.publisher = None
        if options.post_to_instagram:
            self.publisher = Publisher(
                options, self.store, Instagram(http, options.instagram_token),
                R2(http, options.r2_endpoint, options.r2_bucket, options.r2_access_key_id,
                   options.r2_secret_access_key), self.ha.notify)
        self.yes = st.QUEUED if self.publisher else st.APPROVED
        self.connected = asyncio.Event()
        self.asked = {}  # clip token -> when we asked
        self.catching_up = True
        self.code_action = None
        self.code = None

    # Notifications

    async def ask(self, row):
        when = settings.eastern(row["created_at"])
        await self.ha.notify(
            f"Post this clip? {row['reason']}",
            title=f"{row['camera']}, {when:%a %-I:%M %p}",
            tag=f"animal_cam_{row['token']}",
            video=f"/media/local/animal_cam/ready/{row['file']}",
            actions=[
                {"action": f"ANIMAL_CAM_POST_{row['token']}", "title": "Post"},
                {"action": f"ANIMAL_CAM_SKIP_{row['token']}", "title": "Skip"},
            ],
        )

    async def on_connect(self):
        # A tap made while we were away is lost, so ask again. The tag replaces the old one.
        self.asked.clear()
        await self.ask_next()
        self.connected.set()

    async def ask_next(self):
        """Ask about undecided clips, oldest first, without flooding the phone."""
        pending = self.store.pending()
        recent = st.now() - ASK_NEXT
        open_now = sum(self.asked.get(r["token"], recent) > recent for r in pending)
        for row in [r for r in pending if r["token"] not in self.asked]:
            if open_now >= ASK_AT_ONCE:
                break
            self.asked[row["token"]] = st.now()
            open_now += 1
            await self.ask(row)

    async def on_action(self, action, reply):
        if self.code and action == self.code_action and not self.code.done():
            self.code.set_result((reply or "").strip())
            return
        for prefix, status in (("ANIMAL_CAM_POST_", self.yes), ("ANIMAL_CAM_SKIP_", st.SKIPPED)):
            if action.startswith(prefix):
                row = self.store.decide(action.removeprefix(prefix), status)
                if row:
                    log.info("%s by you: %s", status, row["file"])
                    await self.ha.clear(f"animal_cam_{row['token']}")
                    if status == self.yes:
                        self.approved(row)
                    await self.ask_next()

    def approved(self, row):
        if self.publisher:
            self.publisher.wake.set()
        else:
            log.info("Approved but not posted (post_to_instagram is off): %s", row["file"])

    async def ask_code(self):
        self.code_action = f"ANIMAL_CAM_CODE_{secrets.token_hex(8)}"
        self.code = asyncio.get_running_loop().create_future()
        log.info("Blink wants a verification code; reply to the notification on your phone")
        await self.ha.notify(
            "Blink sent you a verification code. Reply here with it within 10 minutes.",
            tag="animal_cam_code",
            actions=[{"action": self.code_action, "title": "Enter code", "behavior": "textInput"}],
        )
        try:
            return await asyncio.wait_for(self.code, CODE_TIMEOUT)
        finally:
            self.code = None
            await self.ha.clear("animal_cam_code")

    # Blink

    async def login(self):
        """Log in, with few and slow retries so Blink doesn't lock the account."""
        for minutes in (*LOGIN_RETRY_MINUTES, None):
            try:
                return await blink_client.login(
                    self.http, self.options.blink_username, self.options.blink_password,
                    self.ask_code)
            except TimeoutError:
                raise SystemExit("No verification code arrived in time. Start the add-on again.")
            except Exception as error:
                log.error("%s: %s", type(error).__name__, error)
            if minutes:
                log.info("Trying Blink again in %d minutes", minutes)
                await asyncio.sleep(minutes * 60)
        raise SystemExit("Giving up on the Blink login. Check the email and password.")

    async def process(self, blink, clip):
        source = await blink_client.download(blink, clip)
        if await asyncio.to_thread(video.probe_seconds, source) < MIN_SECONDS:
            self.store.add(clip, st.TOO_SHORT, "Too short for Instagram.", None)
            return
        camera = self.options.camera(clip["device_name"])
        await asyncio.to_thread(video.convert, source, settings.READY / source.name, camera)
        try:
            verdict, reason = await asyncio.to_thread(detect.decide, source)
        except Exception:  # never approve what couldn't be checked
            log.exception("Could not check %s", source.name)
            verdict, reason = "ask", "It couldn't be checked."
        sure = verdict == "auto" and self.options.mode == "auto_when_sure"
        row = self.store.add(clip, self.yes if sure else st.PENDING, reason, source.name)
        log.info("%s: %s (%s)", source.name, row["status"], reason)
        if sure:
            self.approved(row)
        else:
            await self.ask_next()

    async def poll(self, blink):
        window = dt.timedelta(days=self.options.catch_up_days) if self.catching_up else LOOKBACK
        since = st.now() - window
        clips = await blink.get_videos_metadata(since=since.isoformat())
        blink_client.save_session(blink.auth)  # tokens can rotate during any request
        new = self.store.new_clips(clips, since)
        log.info("%d recent clips, %d new", len(clips), len(new))
        failed = False
        for clip in new:
            try:
                await self.process(blink, clip)
            except Exception as error:  # left unrecorded, so the next poll retries it
                failed = True
                log.error("%s %s failed: %s", clip["device_name"], clip["created_at"],
                          getattr(error, "stderr", None) or error)
            await asyncio.sleep(2)
        if clips and not failed:  # an empty list can also mean Blink had a problem
            self.catching_up = False
        await self.ask_next()

    def tidy(self):
        """Remove old converted copies, which can be remade from the originals."""
        cutoff = (st.now() - KEEP_READY).timestamp()
        pending = {row["file"]: row["token"] for row in self.store.pending()}
        waiting = {row["file"] for row in self.store.with_status(st.QUEUED)}
        for path in settings.READY.glob("*.mp4"):
            if path.stat().st_mtime < cutoff and path.name not in waiting:
                if path.name in pending:
                    self.store.decide(pending[path.name], st.EXPIRED)
                path.unlink()

    async def run(self):
        tasks = [asyncio.create_task(self.ha.listen(self.on_action, self.on_connect))]
        if self.publisher:
            tasks.append(asyncio.create_task(self.publisher.run()))
        log.info("Posting to Instagram is %s", "on" if self.publisher else "off")
        try:
            await self.connected.wait()
            blink = await self.login()
            log.info("Logged in to Blink. Cameras: %s", ", ".join(blink.cameras))
            for name in self.options.cameras.keys() - set(blink.cameras):
                log.warning("Camera %r in the options isn't on this Blink account", name)
            while True:
                try:
                    await self.poll(blink)
                    self.tidy()
                except Exception:
                    log.exception("Check failed; trying again later")
                if self.publisher:
                    self.publisher.caught_up.set()
                await asyncio.sleep(self.options.poll_seconds)
        finally:
            for task in tasks:
                task.cancel()


async def main():
    options = settings.load()
    for folder in (settings.CLIPS, settings.READY):
        folder.mkdir(parents=True, exist_ok=True)
    async with ClientSession() as http:
        await App(options, http).run()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("blinkpy").setLevel(logging.WARNING)
    asyncio.run(main())
