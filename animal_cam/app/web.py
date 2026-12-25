"""The Animal Cam page inside Home Assistant: the clip ledger and the check button."""

import logging
import os
from pathlib import Path

from aiohttp import web

import settings

log = logging.getLogger("web")
PORT = 8099
# Home Assistant's proxy, which has already checked who the user is.
PROXY = os.environ.get("ANIMAL_CAM_PROXY", "172.30.32.2")
PAGE = Path(__file__).with_name("page.html")


@web.middleware
async def guard(request, handler):
    if request.remote != PROXY:
        raise web.HTTPForbidden()
    if request.method == "POST" and request.headers.get("X-Animal-Cam") != "1":
        raise web.HTTPForbidden()  # not sent by our own page
    response = await handler(request)
    response.headers["Cache-Control"] = "no-store"
    return response


async def start(app, port=PORT):
    async def page(_):
        return web.FileResponse(PAGE)

    async def ledger(_):
        return web.json_response(app.ledger())

    async def check(_):
        problem = app.start_check()
        return web.json_response({"problem": problem}, status=409 if problem else 202)

    async def choose(request):
        post = {"post": True, "skip": False}[request.match_info["choice"]]
        if not await app.choose(request.match_info["token"], post):
            return web.json_response({"problem": "This clip has changed. Try again."}, status=409)
        return web.json_response({})

    async def video(request):
        row = app.store.get(request.match_info["token"])
        for folder in (settings.READY, settings.CLIPS):
            if row and row["file"] and (folder / row["file"]).is_file():
                return web.FileResponse(folder / row["file"])
        raise web.HTTPNotFound()

    site = web.Application(middlewares=[guard])
    site.add_routes([
        web.get("/", page), web.get("/api/ledger", ledger), web.post("/api/check", check),
        web.post("/api/clips/{token}/{choice:post|skip}", choose),
        web.get("/api/clips/{token}/video", video)])
    runner = web.AppRunner(site, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
