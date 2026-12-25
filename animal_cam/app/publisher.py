"""Posts queued clips one at a time, never the same clip twice."""

import asyncio
import logging

import aiohttp

import settings
import store as st
from instagram import InstagramError

log = logging.getLogger("publisher")
MAX_TRIES = 3
RETRY_SECONDS = 300
IDLE_SECONDS = 600


def stamp(camera, created_at):
    """The caption line that identifies a clip."""
    when = settings.eastern(created_at)
    return f"{camera} • {when:%B} {when.day}, {when.year} at {when:%-I:%M %p %Z}"


def caption(row, text):
    """The camera's own text, if any, then its name and the Eastern recording time."""
    return f"{text.strip()}\n\n{stamp(row['camera'], row['created_at'])}".strip()


class Publisher:
    def __init__(self, options, store, instagram, r2, tell, remake=None):
        self.options, self.store = options, store
        self.instagram, self.r2, self.tell = instagram, r2, tell
        self.remake = remake  # recreates a converted video that was tidied away
        self.lock = asyncio.Lock()  # held while a clip is going out
        self.wake = asyncio.Event()
        self.caught_up = asyncio.Event()  # set once older missed clips are queued
        self.tries = {}
        self.requeued = False
        self.complained = False
        self.paused = False  # set during a check, so clips go out in order afterwards

    def requeue(self):
        """Queue every approved or failed clip that never made it to Instagram."""
        for status in (st.APPROVED, st.FAILED):
            for row in self.store.with_status(status):
                self.store.set(row["token"], st.QUEUED)

    async def connect(self):
        if not self.instagram.user_id:
            log.info("Connected to Instagram as %s", await self.instagram.connect())

    async def run(self):
        while True:
            await self.caught_up.wait()
            self.wake.clear()
            delay = IDLE_SECONDS
            try:
                await self.step()
                self.complained = False
            except Exception as error:
                log.error("Instagram problem: %s: %s", type(error).__name__, error)
                if not self.complained:
                    await self.tell(f"Instagram problem, will keep trying: {error}")
                    self.complained = True
                delay = RETRY_SECONDS
                await asyncio.sleep(delay)
                continue
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
            except TimeoutError:
                pass

    async def step(self):
        await self.connect()
        if not self.requeued:
            self.requeue()
            self.requeued = True
        if warning := await self.instagram.refresh():
            await self.tell(warning)
        for row in self.store.with_status(st.PUBLISHING):
            async with self.lock:
                await self.settle(row)
        while queued := self.store.with_status(st.QUEUED):
            if self.store.posted_last_day() >= self.options.max_posts_per_day:
                log.info("Daily limit reached; %d clips waiting", len(queued))
                return
            if not await self.instagram.has_room():
                log.info("Instagram's own limit reached; %d clips waiting", len(queued))
                return
            async with self.lock:
                row = self.store.get(queued[0]["token"])
                if row["status"] == st.QUEUED:
                    await self.post(row)
            if self.paused:
                return

    async def post(self, row):
        token = row["token"]
        path = settings.READY / row["file"]
        if row["container"] and await self.instagram.status(row["container"]) == "PUBLISHED":
            return await self.done(row)  # an earlier attempt did go through
        if not path.exists() and not (self.remake and await self.remake(row)):
            return await self.fail(row, "the video file is gone")
        key = f"{token}.mp4"
        try:
            try:
                link = await self.r2.upload(path, key)
                container = await self.instagram.prepare(
                    link, caption(row, self.options.camera(row["camera"]).caption))
            finally:
                # Instagram has its own copy by now, or never will.
                try:
                    await self.r2.delete(key)
                except Exception as error:
                    log.warning("Could not delete the temporary copy %s: %s", key, error)
        except Exception as error:  # nothing was published, so trying again is safe
            self.tries[token] = self.tries.get(token, 0) + 1
            if self.tries[token] < MAX_TRIES:
                raise
            return await self.fail(row, str(error))
        # Written down first: if we stop here, settle() finds out what happened.
        if not self.store.publishing(token, container):
            return  # skipped while the video was being prepared
        try:
            media_id = await self.instagram.publish(container)
        except InstagramError as error:
            return await self.fail(row, str(error))
        except (aiohttp.ClientError, TimeoutError):
            await asyncio.sleep(10)
            return await self.settle(self.store.get(token))
        await self.done(row, media_id)

    async def settle(self, row):
        """Work out whether an interrupted publish went through."""
        status = await self.instagram.status(row["container"])
        if status == "PUBLISHED":
            await self.done(row)
        else:
            await self.fail(row, f"posting was interrupted ({status}); check Instagram")

    async def done(self, row, media_id=None):
        self.store.posted(row["token"], media_id)
        if media_id:
            try:
                self.store.posted(row["token"], media_id, await self.instagram.permalink(media_id))
            except Exception as error:  # only the link in the ledger is missing
                log.warning("Could not get the post's link: %s", error)
        log.info("Posted %s", row["file"])
        await self.tell(f"Posted the {row['camera']} clip to Instagram.")

    async def fail(self, row, why):
        if not self.store.set(row["token"], st.FAILED, (st.QUEUED, st.PUBLISHING)):
            return  # skipped meanwhile
        log.error("Not posted: %s: %s", row["file"], why)
        await self.tell(f"Couldn't post the {row['camera']} clip: {why}")
