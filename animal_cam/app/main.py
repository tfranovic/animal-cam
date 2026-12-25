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
import web
from homeassistant import HomeAssistant
from instagram import Instagram
from publisher import Publisher
from r2 import R2
from reconcile import match

log = logging.getLogger("animal_cam")
LOOKBACK = dt.timedelta(hours=24)  # clips can reach the cloud late
ASK_AT_ONCE = 5  # unanswered questions on the phone at a time
ASK_NEXT = dt.timedelta(hours=1)  # move on from questions ignored for this long
KEEP_READY = dt.timedelta(days=14)  # converted copies; originals are always kept
CHECK_WINDOW = dt.timedelta(days=60)  # the longest Blink keeps clips
JUST_POSTED = dt.timedelta(hours=1)  # new posts can take a while to be listed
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
                   options.r2_secret_access_key), self.ha.notify, self.remake)
        self.yes = st.QUEUED if self.publisher else st.APPROVED
        self.connected = asyncio.Event()
        self.asked = {}  # clip token -> when we asked
        self.catching_up = True
        self.blink = None
        self.work = asyncio.Lock()  # one poll or check at a time
        self.check = {"running": False, "failed": False, "message": ""}
        self.check_task = None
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

    # The page in Home Assistant

    def ledger(self):
        def item(row):
            when = settings.eastern(row["created_at"])
            return {"token": row["token"], "camera": row["camera"], "status": row["status"],
                    "when": f"{when:%b} {when.day}, {when.year}, {when:%-I:%M %p}",
                    "reason": row["reason"], "link": row["permalink"], "video": bool(row["file"])}
        return {"check": self.check, "clips": [item(r) for r in reversed(self.store.all())]}

    async def choose(self, token, post):
        """Post or skip a clip from the page. Returns False if it's too late for that."""
        allowed = ((st.PENDING, st.SKIPPED, st.FAILED, st.REMOVED, st.EXPIRED) if post else
                   (st.PENDING, st.QUEUED, st.APPROVED, st.FAILED))
        old = self.store.get(token)
        if not self.store.set(token, self.yes if post else st.SKIPPED, allowed):
            return False
        if post:
            self.approved(self.store.get(token))
        if old["status"] == st.PENDING:
            await self.ha.clear(f"animal_cam_{token}")
            await self.ask_next()
        return True

    def start_check(self):
        """Start comparing everything. Returns why it can't start, or None."""
        if self.check["running"]:
            return "A check is already running."
        if self.blink is None:
            return "Not connected to Blink yet. Look at the add-on's log if this doesn't change."
        self.check = {"running": True, "failed": False, "message": "Starting the check…"}
        self.check_task = asyncio.create_task(self.run_check())
        return None

    async def run_check(self):
        try:
            async with self.work:
                if self.publisher:
                    self.publisher.paused = True
                    self.publisher.caught_up.clear()
                message = await self.compare()
            self.check = {"running": False, "failed": False, "message": message}
        except Exception as error:
            log.exception("The check stopped")
            self.check = {"running": False, "failed": True, "message": f"The check stopped: {error}"}
        finally:
            if self.publisher:
                self.publisher.paused = False
                self.publisher.caught_up.set()
                self.publisher.wake.set()

    async def compare(self):
        """Compare Blink, the ledger and Instagram, and handle whatever is missing."""
        self.check["message"] = "Listing the clips on Blink…"
        since = st.now() - CHECK_WINDOW
        clips = await self.blink.get_videos_metadata(since=since.isoformat(), stop=50)
        blink_client.save_session(self.blink.auth)
        if not clips:
            raise RuntimeError("Blink returned no clips. Try again later.")
        available = {st.clip_id(c) for c in clips if not c.get("deleted")}
        on_instagram = removed = 0
        if self.publisher:
            self.check["message"] = "Comparing with Instagram…"
            async with self.publisher.lock:
                on_instagram, removed = await self.compare_instagram(clips, since)
            self.publisher.requeue()
        again = []
        for row in self.store.with_status(st.PENDING) + self.store.with_status(st.EXPIRED):
            if row["status"] == st.PENDING or row["id"] in available:
                again.append(row)
        new = self.store.new_clips(clips, since)
        failed = 0
        jobs = sorted([(r["created_at"], self.recheck, r) for r in again]
                      + [(c["created_at"], self.process, c) for c in new],
                      key=lambda job: dt.datetime.fromisoformat(job[0]))
        for n, (_, handle, clip) in enumerate(jobs, 1):
            self.check["message"] = f"Processing clip {n} of {len(jobs)}…"
            try:
                await handle(self.blink, clip)
            except Exception as error:
                failed += 1
                log.error("Clip from %s failed: %s", clip["created_at"],
                          getattr(error, "stderr", None) or error)
            await asyncio.sleep(1)
        await self.ask_next()
        parts = [f"Checked {len(available)} clips on Blink", f"{len(new)} new"]
        if self.publisher:
            parts += [f"{on_instagram} on Instagram",
                      f"{len(self.store.with_status(st.QUEUED))} waiting to upload"]
        parts.append(f"{len(self.store.pending())} waiting for your answer")
        if removed:
            parts.append(f"{removed} no longer on Instagram")
        if failed:
            parts.append(f"{failed} failed and will be tried on the next check")
        done = settings.eastern(st.now().isoformat())
        note = "" if self.publisher else " Instagram posting is off, so it wasn't compared."
        if self.publisher and not self.publisher.instagram.captions:
            note = (" Instagram didn't share captions, so only posts recorded in this list "
                    "could be recognised.")
        return f"{', '.join(parts)}. Finished {done:%b} {done.day}, {done:%-I:%M %p}.{note}"

    async def compare_instagram(self, clips, since):
        await self.publisher.connect()
        posts = await self.publisher.instagram.posts()
        rows = {row["token"]: dict(row) for row in self.store.all()}
        new = {st.clip_id(c): c for c in self.store.new_clips(clips, since)}
        found = match(
            [{**row, "key": token} for token, row in rows.items()]
            + [{"key": key, "camera": c["device_name"], "created_at": c["created_at"],
                "status": "new", "media_id": None, "posted_at": None} for key, c in new.items()],
            posts)
        for key, post in found.items():
            if key in new:
                key = self.store.add(new[key], st.PENDING, "Found on Instagram.", None)["token"]
            elif rows[key]["status"] == st.PENDING:
                await self.ha.clear(f"animal_cam_{key}")
            when = dt.datetime.strptime(post["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
            self.store.posted(key, post["id"], post.get("permalink"), when.astimezone(dt.timezone.utc))
        removed = 0
        for token, row in rows.items():
            if (row["status"] == st.POSTED and token not in found
                    and dt.datetime.fromisoformat(row["posted_at"]) < st.now() - JUST_POSTED):
                self.store.set(token, st.REMOVED)
                removed += 1
        return len(found), removed

    async def recheck(self, blink, row):
        """Look again at a clip nobody answered, using the current approval mode."""
        if not await self.remake(row, blink):
            raise RuntimeError("the video file is gone")
        if self.options.mode == "auto_when_sure":
            verdict, _ = await asyncio.to_thread(detect.decide, settings.CLIPS / row["file"])
            if verdict == "auto" and self.store.set(row["token"], self.yes, (st.PENDING, st.EXPIRED)):
                await self.ha.clear(f"animal_cam_{row['token']}")
                self.approved(row)
                return
        if self.store.set(row["token"], st.PENDING, (st.EXPIRED,)):
            self.asked.pop(row["token"], None)

    async def remake(self, row, blink=None):
        """Make sure a clip's converted video exists. Returns False if it can't be made."""
        blink = blink or self.blink
        if not row["file"]:
            return False
        source, ready = settings.CLIPS / row["file"], settings.READY / row["file"]
        if not source.exists():
            since = dt.datetime.fromisoformat(row["created_at"]) - dt.timedelta(days=1)
            clips = await blink.get_videos_metadata(since=since.isoformat(), stop=50) if blink else []
            clip = next((c for c in clips if st.clip_id(c) == row["id"] and not c.get("deleted")), None)
            if clip is None:
                return False
            await blink_client.download(blink, clip)
        if not ready.exists():
            await asyncio.to_thread(video.convert, source, ready, self.options.camera(row["camera"]))
        return True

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
            blink = self.blink = await self.login()
            log.info("Logged in to Blink. Cameras: %s", ", ".join(blink.cameras))
            for name in self.options.cameras.keys() - set(blink.cameras):
                log.warning("Camera %r in the options isn't on this Blink account", name)
            while True:
                try:
                    async with self.work:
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
        app = App(options, http)
        await web.start(app)
        await app.run()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("blinkpy").setLevel(logging.WARNING)
    asyncio.run(main())
