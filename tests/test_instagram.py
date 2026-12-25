"""Publishing tests against fake Instagram and R2 servers."""

import asyncio
import datetime as dt
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import ClientSession, web

from test_app import clip, options, paths, run  # noqa: F401  (also sets the import path)
import dataclasses

import instagram, publisher, r2, settings, store  # noqa: E401


def test_signature_matches_botocore(monkeypatch):
    from botocore.auth import S3SigV4QueryAuth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials
    for method in ("GET", "PUT", "DELETE"):
        request = AWSRequest(method, "https://acc.r2.cloudflarestorage.com/buck/a_b-1.mp4")
        S3SigV4QueryAuth(Credentials("AK", "se/cret"), "s3", "auto", expires=3600).add_auth(request)
        theirs = parse_qs(urlsplit(request.url).query)
        now = dt.datetime.strptime(theirs["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ")
        ours = r2.presign(method, "https://acc.r2.cloudflarestorage.com", "buck", "a_b-1.mp4",
                          "AK", "se/cret", now=now)
        assert parse_qs(urlsplit(ours).query) == theirs


class Fake:
    """Instagram and R2 in one. `publish` picks what media_publish does."""

    def __init__(self, publish="ok", process="FINISHED"):
        self.publish_mode, self.process = publish, process
        self.objects, self.published, self.log, self.refreshes = {}, [], [], 0
        self.made, self.quota = 0, 50
        self.accounts, self.expires = [{"id": "9", "username": "cam"}], 0

    async def start(self):
        app = web.Application(client_max_size=2**26)
        app.router.add_route("*", "/{path:.*}", self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def handle(self, request):
        path = request.path
        self.log.append((request.method, path))
        if path.startswith("/buck/"):
            if request.method == "PUT":
                self.objects[path] = await request.read()
            elif request.method == "DELETE":
                self.objects.pop(path, None)
            return web.Response(body=self.objects.get(path, b""))
        if path == "/refresh_access_token":
            self.refreshes += 1
            return web.json_response({"access_token": "new", "expires_in": 5184000})
        assert request.headers["Authorization"].startswith("Bearer ")
        if path.endswith("/me/assigned_instagram_accounts"):
            return web.json_response({"data": self.accounts})
        if path.endswith("/debug_token"):
            return web.json_response({"data": {"expires_at": self.expires}})
        if path.endswith("/me"):
            return web.json_response({"data": [{"user_id": "9", "username": "cam"}]})
        if path.endswith("/9/media"):
            body = await request.json()
            assert body["media_type"] == "REELS" and body["caption"].startswith("hi\n\nBird 1 • ")
            async with ClientSession() as http, http.get(body["video_url"]) as video:
                assert await video.read() == b"video"
            self.made += 1
            return web.json_response({"id": f"c{self.made}"})
        if path.endswith("/content_publishing_limit"):
            return web.json_response({"data": [{"quota_usage": len(self.published),
                                                "config": {"quota_total": self.quota}}]})
        if path.endswith("/media_publish"):
            if self.publish_mode != "refuse":
                self.published.append((await request.json())["creation_id"])
            if self.publish_mode == "ok":
                return web.json_response({"id": "m1"})
            if self.publish_mode == "refuse":
                return web.json_response({"error": {"message": "nope"}}, status=400)
            return web.Response(status=502)  # it worked, but the answer got lost
        return web.json_response(
            {"status_code": "PUBLISHED" if path.split("/")[-1] in self.published else self.process})


def make(fake, http, folder, limit=5, token="IGtok"):
    opts = dataclasses.replace(
        options("ask_always"), post_to_instagram=True, max_posts_per_day=limit,
        instagram_token="tok", r2_endpoint=fake.url + "/buck", r2_bucket="buck",
        r2_access_key_id="a", r2_secret_access_key="s",
        cameras={"Bird 1": settings.CameraSettings(caption="hi")})
    s = store.Store(folder / "x.db")
    told = []

    async def tell(message):
        told.append(message)
    return publisher.Publisher(
        opts, s, instagram.Instagram(http, token, fake.url),
        r2.R2(http, opts.r2_endpoint, "buck", "a", "s"), tell), s, told


@pytest.fixture(autouse=True)
def fast(paths, monkeypatch):  # noqa: F811
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: real(min(s, 0.01)))
    monkeypatch.setattr(instagram, "TOKEN_FILE", paths / "token.json")
    (settings.READY / "v.mp4").write_bytes(b"video")


@pytest.mark.parametrize("token", ["IGtok", "EAAtok"])
@pytest.mark.parametrize("mode,status,count", [
    ("ok", "posted", 1), ("refuse", "failed", 0), ("lost", "posted", 1)])
def test_publish(paths, mode, status, count, token):  # noqa: F811
    async def go():
        fake = Fake(mode)
        await fake.start()
        async with ClientSession() as http:
            pub, s, told = make(fake, http, paths, token=token)
            row = s.add(clip(1), store.QUEUED, "", "v.mp4")
            await pub.step()
            await pub.step()
            assert s.get(row["token"])["status"] == status
            assert len(fake.published) == count and len(told) == 1
            assert not fake.objects  # the temporary copy is gone
        await fake.runner.cleanup()
    run(go())


def test_processing_error_retries_then_gives_up(paths):  # noqa: F811
    async def go():
        fake = Fake(process="ERROR")
        await fake.start()
        async with ClientSession() as http:
            pub, s, told = make(fake, http, paths)
            row = s.add(clip(1), store.QUEUED, "", "v.mp4")
            for _ in range(2):
                with pytest.raises(instagram.InstagramError):
                    await pub.step()
            await pub.step()
            assert s.get(row["token"])["status"] == "failed"
            assert not fake.published and not fake.objects
        await fake.runner.cleanup()
    run(go())


def test_startup_posts_everything_missed_in_order(paths):  # noqa: F811
    async def go():
        fake = Fake()
        await fake.start()
        async with ClientSession() as http:
            pub, s, _ = make(fake, http, paths, limit=4)
            old = s.add(clip(1), store.APPROVED, "", "v.mp4")  # approved while posting was off
            retry = s.add(clip(2, 2), store.FAILED, "", "v.mp4")
            out = s.add(clip(5, 2), store.QUEUED, "", "v.mp4")
            s.publishing(out["token"], "x1")
            s.set(out["token"], store.FAILED)
            fake.published.append("x1")  # marked failed, but Instagram did post it
            no = s.add(clip(6, 2), store.SKIPPED, "", "v.mp4")
            first = s.add(clip(3, 3), store.QUEUED, "", "v.mp4")
            second = s.add(clip(4, 4), store.QUEUED, "", "v.mp4")
            await pub.step()
            assert [s.get(r["token"])["status"] for r in (old, retry, out, no, first, second)] == [
                "posted", "posted", "posted", "skipped", "posted", "queued"]
            assert fake.published == ["x1", "c1", "c2", "c3"]
            times = [s.get(r["token"])["posted_at"] for r in (old, retry, first)]
            assert times == sorted(times)
            pub.options = dataclasses.replace(pub.options, max_posts_per_day=20)
            fake.quota = 4
            await pub.step()  # Instagram's own limit
            assert s.get(second["token"])["status"] == "queued"
        await fake.runner.cleanup()
    run(go())


def test_interrupted_startup_check_is_finished_later(paths, monkeypatch):  # noqa: F811
    async def go():
        fake = Fake()
        await fake.start()
        async with ClientSession() as http:
            pub, s, _ = make(fake, http, paths)
            row = s.add(clip(1), store.QUEUED, "", "v.mp4")
            s.publishing(row["token"], "x1")
            s.set(row["token"], store.FAILED)
            real = pub.instagram.status

            async def offline(_):
                raise TimeoutError
            pub.instagram.status = offline
            with pytest.raises(TimeoutError):
                await pub.step()
            pub.instagram.status = real
            await pub.step()
            assert s.get(row["token"])["status"] == "posted"
        await fake.runner.cleanup()
    run(go())


def test_caption_uses_eastern_time():
    row = {"camera": "Bird 1", "created_at": "2026-12-25T02:06:10+00:00"}
    assert publisher.caption(row, "") == "Bird 1 • December 24, 2026 at 9:06 PM EST"
    row["created_at"] = "2026-07-01T16:00:00+00:00"
    assert publisher.caption(row, "Hi!") == "Hi!\n\nBird 1 • July 1, 2026 at 12:00 PM EDT"


def test_token_refresh_and_replacement(paths):  # noqa: F811
    async def go():
        fake = Fake()
        await fake.start()
        async with ClientSession() as http:
            ig = instagram.Instagram(http, "IGtok", fake.url)
            await ig.refresh()
            assert fake.refreshes == 0
            ig.since -= 8 * 86400
            await ig.refresh()
            assert (fake.refreshes, ig.token) == (1, "new")
            assert instagram.Instagram(http, "IGtok").token == "new"
            assert instagram.Instagram(http, "pasted").token == "pasted"
        await fake.runner.cleanup()
    run(go())


def test_unified_token(paths):  # noqa: F811
    async def go():
        fake = Fake()
        await fake.start()
        async with ClientSession() as http:
            assert instagram.Instagram(http, "IGx").host == "https://graph.instagram.com"
            assert instagram.Instagram(http, "EAAx").host == "https://graph.facebook.com"
            ig = instagram.Instagram(http, "EAAtok", fake.url)
            assert await ig.connect() == "cam" and ig.user_id == "9"
            ig.since -= 30 * 86400
            assert await ig.refresh() is None  # never expires
            fake.expires = time.time() + 5.5 * 86400
            assert await ig.refresh() is None  # checked once a day
            ig.expiry_checked = 0
            assert "expires in 5 days" in await ig.refresh()
            assert fake.refreshes == 0 and ig.token == "EAAtok"
            for accounts in ([], [{"id": "1", "username": "a"}, {"id": "2", "username": "b"}]):
                fake.accounts = accounts
                with pytest.raises(instagram.InstagramError, match="exactly one"):
                    await ig.connect()
        await fake.runner.cleanup()
    run(go())


def test_old_database_upgrades(tmp_path):
    db = sqlite3.connect(tmp_path / "o.db")
    db.execute("CREATE TABLE clips (id TEXT PRIMARY KEY, token TEXT UNIQUE, camera TEXT, "
               "created_at TEXT, seen_at TEXT, status TEXT, reason TEXT, file TEXT)")
    db.execute("INSERT INTO clips VALUES ('1','t','c','','','approved','','v.mp4')")
    db.commit()
    s = store.Store(tmp_path / "o.db")
    s.posted("t")
    assert s.posted_last_day() == 1


def test_missing_keys_are_named():
    with pytest.raises(ValueError, match="r2_bucket"):
        dataclasses.replace(options("ask_always"), post_to_instagram=True, instagram_token="x")
