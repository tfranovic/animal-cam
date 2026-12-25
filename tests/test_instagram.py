"""Publishing tests against fake Instagram and R2 servers."""

import asyncio
import datetime as dt
import sqlite3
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
        if path.endswith("/me"):
            return web.json_response({"data": [{"user_id": "9", "username": "cam"}]})
        if path.endswith("/9/media"):
            body = await request.json()
            assert body["media_type"] == "REELS" and body["caption"] == "hi"
            async with ClientSession() as http, http.get(body["video_url"]) as video:
                assert await video.read() == b"video"
            return web.json_response({"id": "c1"})
        if path.endswith("/media_publish"):
            if self.publish_mode != "refuse":
                self.published.append((await request.json())["creation_id"])
            if self.publish_mode == "ok":
                return web.json_response({"id": "m1"})
            if self.publish_mode == "refuse":
                return web.json_response({"error": {"message": "nope"}}, status=400)
            return web.Response(status=502)  # it worked, but the answer got lost
        return web.json_response(
            {"status_code": "PUBLISHED" if "c1" in self.published else self.process})


def make(fake, http, folder, limit=5):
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
        opts, s, instagram.Instagram(http, "tok", fake.url),
        r2.R2(http, opts.r2_endpoint, "buck", "a", "s"), tell), s, told


@pytest.fixture(autouse=True)
def fast(paths, monkeypatch):  # noqa: F811
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: real(min(s, 0.01)))
    monkeypatch.setattr(instagram, "TOKEN_FILE", paths / "token.json")
    (settings.READY / "v.mp4").write_bytes(b"video")


@pytest.mark.parametrize("mode,status,count", [
    ("ok", "posted", 1), ("refuse", "failed", 0), ("lost", "posted", 1)])
def test_publish(paths, mode, status, count):  # noqa: F811
    async def go():
        fake = Fake(mode)
        await fake.start()
        async with ClientSession() as http:
            pub, s, told = make(fake, http, paths)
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


def test_restart_limit_and_old_approvals(paths):  # noqa: F811
    async def go():
        fake = Fake()
        await fake.start()
        async with ClientSession() as http:
            pub, s, _ = make(fake, http, paths, limit=1)
            old = s.add(clip(1), store.APPROVED, "", "v.mp4")  # approved while posting was off
            stuck = s.add(clip(2), store.QUEUED, "", "v.mp4")
            s.publishing(stuck["token"], "c9")  # stopped mid-publish, never went out
            first = s.add(clip(3, 3), store.QUEUED, "", "v.mp4")
            second = s.add(clip(4, 4), store.QUEUED, "", "v.mp4")
            await pub.step()
            assert [s.get(r["token"])["status"] for r in (old, stuck, first, second)] == [
                "approved", "failed", "posted", "queued"]
            assert len(fake.published) == 1
        await fake.runner.cleanup()
    run(go())


def test_token_refresh_and_replacement(paths):  # noqa: F811
    async def go():
        fake = Fake()
        await fake.start()
        async with ClientSession() as http:
            ig = instagram.Instagram(http, "tok", fake.url)
            await ig.refresh()
            assert fake.refreshes == 0
            ig.since -= 8 * 86400
            await ig.refresh()
            assert (fake.refreshes, ig.token) == (1, "new")
            assert instagram.Instagram(http, "tok").token == "new"
            assert instagram.Instagram(http, "pasted").token == "pasted"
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
