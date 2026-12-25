"""End-to-end tests against a fake Home Assistant and fake Blink. Clips are generated."""

import asyncio
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from aiohttp import ClientSession, web

ADDON = Path(__file__).resolve().parents[1] / "animal_cam"
sys.path.insert(0, str(ADDON / "app"))
import blink_client, detect, homeassistant, main, settings, store, video  # noqa: E401,E402


class FakeHA:
    def __init__(self):
        self.sent, self.sockets = [], []

    async def start(self, monkeypatch):
        app = web.Application()
        app.router.add_post("/api/services/notify/mobile_app_test", self.notify)
        app.router.add_get("/websocket", self.socket)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setenv("ANIMAL_CAM_HA_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("SUPERVISOR_TOKEN", "tok")

    async def notify(self, request):
        assert request.headers["Authorization"] == "Bearer tok"
        self.sent.append(await request.json())
        return web.json_response([])

    async def socket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required"})
        assert (await ws.receive_json())["access_token"] == "tok"
        await ws.send_json({"type": "auth_ok"})
        sub = await ws.receive_json()
        assert sub["event_type"] == "mobile_app_notification_action"
        await ws.send_json({"id": sub["id"], "type": "result", "success": True})
        self.sockets.append(ws)
        async for _ in ws:
            pass
        return ws

    async def tap(self, action, reply=None):
        data = {"action": action, **({"reply_text": reply} if reply else {})}
        await self.sockets[-1].send_json({"id": 1, "type": "event", "event": {"data": data}})

    def asks(self):
        return [n for n in self.sent if n["message"].startswith("Post this clip?")]


async def until(check):
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


@pytest.fixture
def paths(tmp_path, monkeypatch):
    for name in ("CLIPS", "READY"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(settings, name, folder)
    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(blink_client, "SESSION_FILE", tmp_path / "blink_session.json")
    return tmp_path


def make_clip(path, seconds=4):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc=s=1280x720:r=30:d={seconds}", "-f", "lavfi", "-i",
                    f"sine=d={seconds}", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


class FakeBlink:
    def __init__(self, clips, data):
        self.clips, self.data = clips, data
        self.auth = SimpleNamespace(login_attributes={"password": "pw", "token": "t"})

    async def get_videos_metadata(self, since):
        return self.clips

    async def do_http_get(self, _):
        async def read():
            return self.data
        return SimpleNamespace(status=200, read=read)


def clip(n, minutes=1):
    when = (store.now() + dt.timedelta(minutes=minutes)).isoformat()
    return {"id": n, "device_name": "Bird 1", "created_at": when, "media": f"/{n}"}


def options(mode):
    return settings.Options("me@example.com", "pw", "mobile_app_test", mode, 120, {})


def run(coro):
    asyncio.run(asyncio.wait_for(coro, 50))


@pytest.mark.parametrize("mode,verdict,asked", [
    ("ask_always", "auto", 2), ("auto_when_sure", "auto", 0), ("auto_when_sure", "ask", 2)])
def test_decisions(paths, monkeypatch, mode, verdict, asked):
    monkeypatch.setattr(detect, "decide", lambda _: (verdict, "why"))
    data = make_clip(paths / "in.mp4").read_bytes()

    async def go():
        ha = FakeHA()
        await ha.start(monkeypatch)
        async with ClientSession() as http:
            app = main.App(options(mode), http)
            task = asyncio.create_task(app.ha.listen(app.on_action, app.on_connect))
            await app.connected.wait()
            blink = FakeBlink([clip(1), clip(2, 2)], data)
            await app.poll(blink)
            await app.poll(blink)  # nothing is processed twice
            assert len(ha.asks()) == asked
            assert "pw" not in blink_client.SESSION_FILE.read_text()
            rows = app.store.db.execute("SELECT * FROM clips ORDER BY created_at").fetchall()
            if asked:
                post = ha.asks()[0]["data"]["actions"][0]["action"]
                skip = ha.asks()[1]["data"]["actions"][1]["action"]
                await ha.tap(post)
                await ha.tap(skip)
                await ha.tap(post.replace("POST", "SKIP"))  # too late, already approved
                await ha.tap("SOMEONE_ELSES_ACTION")
                await until(lambda: not app.store.pending())
                assert [app.store.get(r["token"])["status"] for r in rows] == ["approved", "skipped"]
            else:
                assert [r["status"] for r in rows] == ["approved", "approved"]
            task.cancel()
        await ha.runner.cleanup()
    run(go())


def test_check_failure_asks(paths, monkeypatch):
    def broken(_):
        raise RuntimeError("model broke")
    monkeypatch.setattr(detect, "decide", broken)
    data = make_clip(paths / "in.mp4").read_bytes()

    async def go():
        ha = FakeHA()
        await ha.start(monkeypatch)
        async with ClientSession() as http:
            app = main.App(options("auto_when_sure"), http)
            await app.poll(FakeBlink([clip(1)], data))
            assert len(app.store.pending()) == len(ha.asks()) == 1
        await ha.runner.cleanup()
    run(go())


def test_reconnect_asks_again_and_code_reply(paths, monkeypatch):
    async def go():
        real_sleep = asyncio.sleep
        monkeypatch.setattr(homeassistant.asyncio, "sleep", lambda s: real_sleep(min(s, 0.02)))
        ha = FakeHA()
        await ha.start(monkeypatch)
        async with ClientSession() as http:
            app = main.App(options("ask_always"), http)
            app.store.add(clip(1), store.PENDING, "why", "a.mp4")
            task = asyncio.create_task(app.ha.listen(app.on_action, app.on_connect))
            await app.connected.wait()
            assert len(ha.asks()) == 1
            await ha.sockets[0].close()
            await until(lambda: len(ha.asks()) == 2)
            assert ha.asks()[0]["data"]["tag"] == ha.asks()[1]["data"]["tag"]
            code = asyncio.create_task(app.ask_code())
            await until(lambda: ha.sent[-1]["data"].get("tag") == "animal_cam_code")
            await ha.tap(ha.sent[-1]["data"]["actions"][0]["action"], " 123456 ")
            assert await code == "123456"
            task.cancel()
        await ha.runner.cleanup()
    run(go())


def test_catch_up_asks_a_few_at_a_time_in_order(paths, monkeypatch):
    monkeypatch.setattr(detect, "decide", lambda _: ("auto", "why"))
    monkeypatch.setattr(video, "probe_seconds", lambda _: 10)
    monkeypatch.setattr(video, "convert", lambda *_: None)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(main.asyncio, "sleep", lambda s: real_sleep(min(s, 0.01)))

    async def go():
        ha = FakeHA()
        await ha.start(monkeypatch)
        async with ClientSession() as http:
            app = main.App(options("ask_always"), http)
            day = 24 * 60
            clips = [clip(n, -n * day / 2) for n in range(1, 9)] + [clip(99, -9 * day)]
            blink = FakeBlink([], b"0000ftyp")
            await app.poll(blink)
            assert app.catching_up  # an empty answer doesn't end the catch-up
            blink.clips = clips
            await app.poll(blink)
            assert not app.catching_up
            rows = app.store.pending()
            assert [r["id"] for r in rows] == ["8", "7", "6", "5", "4", "3", "2", "1"]
            assert [n["data"]["tag"][11:] for n in ha.asks()] == [r["token"] for r in rows[:5]]
            await app.on_action(ha.asks()[0]["data"]["actions"][1]["action"], None)
            assert ha.asks()[-1]["data"]["tag"][11:] == rows[5]["token"] and len(ha.asks()) == 6
            for token in app.asked:
                app.asked[token] -= dt.timedelta(hours=2)
            await app.ask_next()  # ignored questions don't block the rest
            assert len(ha.asks()) == 8
        await ha.runner.cleanup()
    run(go())


@pytest.mark.parametrize("framing,audio", [("landscape", False), ("square", True), ("portrait", False)])
def test_convert(paths, framing, audio):
    out = paths / "out.mp4"
    video.convert(make_clip(paths / "in.mp4"), out, settings.CameraSettings(framing, 100, audio))
    info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height",
                           "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout.split()
    assert info == ["h264,1080,1920"] + (["aac"] if audio else [])


def test_addon_defaults_are_valid(tmp_path):
    config = yaml.safe_load((ADDON / "config.yaml").read_text())
    raw = {**config["options"], "blink_username": "a", "blink_password": "b",
           "notify_service": "notify.mobile_app_x"}
    path = tmp_path / "options.json"
    path.write_text(json.dumps(raw))
    loaded = settings.load(path)
    assert loaded.notify_service == "mobile_app_x"
    assert "blink_password" not in repr(loaded) and loaded.camera("Bird 1").framing == "square"
    labels = yaml.safe_load((ADDON / "translations/en.yaml").read_text())["configuration"]
    assert labels.keys() == config["schema"].keys()


def test_settings_saved_by_the_first_version_still_work(tmp_path):
    """Options added after 0.1.0 must be optional, or Home Assistant refuses to save."""
    first = {"blink_username", "blink_password", "notify_service", "mode", "poll_seconds", "cameras"}
    schema = yaml.safe_load((ADDON / "config.yaml").read_text())["schema"]
    assert all(kind.endswith("?") for name, kind in schema.items() if name not in first)
    raw = {"blink_username": "a", "blink_password": "b", "notify_service": "mobile_app_x",
           "mode": "auto_when_sure", "poll_seconds": 120, "cameras": []}
    (tmp_path / "o.json").write_text(json.dumps(raw))
    loaded = settings.load(tmp_path / "o.json")
    assert (loaded.catch_up_days, loaded.max_posts_per_day, loaded.post_to_instagram) == (7, 20, False)
