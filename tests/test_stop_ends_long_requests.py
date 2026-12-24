"""A stop never waits on a request that only ends when the other side goes.

aiohttp waits for every open request before it runs the cleanup hooks. With the colony tab open, its event stream through
`/tni/` never ended, so a restart hung until systemd killed the server 90 s later. The phone's `/notify/wait` held it
for up to its 50 s, a waiting agent's `/status/stream` for good, and a colony that never answers for as long as it is
silent. `_end_long_requests_on_shutdown` ends them all, and `config.STOP_REQUEST_WAIT_S` caps the wait for
any other. In-process servers on ephemeral ports: no serve, no model, no live port.
"""
from __future__ import annotations

import asyncio
import time

import aiohttp
import pytest
from aiohttp import web

from command_bridge import config, server

EVENTS = {"Accept": "text/event-stream"}
QUICK_S = 2.0
CAP_S = 6.0          # the runner's own wait in these tests: a request nobody ends is held at least this long


async def _site(app: web.Application, wait_s: float) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app, shutdown_timeout=wait_s)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    return runner, f"http://127.0.0.1:{runner.addresses[0][1]}"


async def _endless(request: web.Request) -> web.StreamResponse:
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await resp.prepare(request)
    try:
        while True:
            await resp.write(b"event: world\ndata: {}\n\n")
            await asyncio.sleep(0.1)
    except (ConnectionError, asyncio.CancelledError):
        return resp


async def _stop_with(path: str, headers: dict, monkeypatch, tmp_path) -> tuple[float, int, bytes]:
    """Hold `path` open on the real app, stop it, and return how long the stop took, with what the client got."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    up = web.Application()
    up.router.add_get("/world/stream", _endless)
    up_runner, up_url = await _site(up, 0.2)
    monkeypatch.setattr(server.config, "tni_url", lambda: up_url)
    runner, url = await _site(server.build_app("t", token="tok"), CAP_S)
    got = bytearray()
    try:
        async with aiohttp.ClientSession() as client:
            async with client.get(url + path, params={"token": "tok"}, headers=headers) as r:
                if headers is EVENTS:
                    got += await r.content.readany()          # an event came through: the stream is live
                t0 = time.monotonic()
                await runner.cleanup()
                return time.monotonic() - t0, r.status, bytes(got)
    finally:
        await runner.cleanup()
        await up_runner.cleanup()


def test_the_colony_stream_does_not_hold_a_stop(monkeypatch, tmp_path):
    took, status, got = asyncio.run(_stop_with("/tni/world/stream", EVENTS, monkeypatch, tmp_path))
    assert status == 200 and got.startswith(b"event: world"), "the stream never opened, so this proves nothing"
    assert took < QUICK_S, f"the stop waited {took:.1f} s on the colony's stream"


def test_the_phones_long_poll_is_answered_by_a_stop(monkeypatch, tmp_path):
    async def go() -> tuple[float, int, dict]:
        monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
        monkeypatch.setattr(server, "_NOTICE_WAKE", {})
        runner, url = await _site(server.build_app("t", token="tok"), CAP_S)
        try:
            async with aiohttp.ClientSession() as client:
                async def poll() -> tuple[int, dict]:
                    async with client.get(url + "/notify/wait", params={"token": "tok", "since": "0", "wait": "50"}) as r:
                        return r.status, await r.json()
                task = asyncio.create_task(poll())
                for _ in range(200):
                    await asyncio.sleep(0.01)
                    if server._NOTICE_WAKE:
                        break
                assert server._NOTICE_WAKE and not task.done(), "the poll never started waiting"
                t0 = time.monotonic()
                await runner.cleanup()
                took = time.monotonic() - t0
                return took, *await task
        finally:
            await runner.cleanup()

    took, status, body = asyncio.run(go())
    assert took < QUICK_S, f"the stop waited {took:.1f} s on the phone's poll"
    assert status == 200 and body["items"] == [], "the phone gets its usual empty answer, not a cut connection"


def test_a_waiting_agents_status_stream_does_not_hold_a_plain_stop(monkeypatch, tmp_path):
    """`/shutdown` ends these before its signal; a bare SIGTERM (systemd, Ctrl-C) never goes through it."""
    took, status, got = asyncio.run(_stop_with("/status/stream", EVENTS, monkeypatch, tmp_path))
    assert status == 200 and got.startswith(b"data: "), "the stream never opened, so this proves nothing"
    assert took < QUICK_S, f"the stop waited {took:.1f} s on a status stream"


@pytest.mark.parametrize("headers", [EVENTS, {}], ids=["stream", "page"])
def test_a_colony_that_has_not_answered_yet_does_not_hold_a_stop(headers, monkeypatch, tmp_path):
    async def go() -> float:
        monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
        asked = asyncio.Event()

        async def silent(request: web.Request) -> web.Response:
            asked.set()
            await asyncio.sleep(CAP_S * 3)
            return web.Response()
        up = web.Application()
        up.router.add_get("/world/stream", silent)
        up_runner, up_url = await _site(up, 0.2)
        monkeypatch.setattr(server.config, "tni_url", lambda: up_url)
        runner, url = await _site(server.build_app("t", token="tok"), CAP_S)
        try:
            async with aiohttp.ClientSession() as client:
                async def ask() -> None:
                    async with client.get(url + "/tni/world/stream", params={"token": "tok"}, headers=headers) as r:
                        await r.read()
                task = asyncio.create_task(ask())
                await asyncio.wait_for(asked.wait(), 5)
                t0 = time.monotonic()
                await runner.cleanup()
                took = time.monotonic() - t0
                await asyncio.gather(task, return_exceptions=True)
                return took
        finally:
            await runner.cleanup()
            await up_runner.cleanup()

    took = asyncio.run(go())
    assert took < QUICK_S, f"the stop waited {took:.1f} s on a colony that had not answered"


def test_a_stop_leaves_a_post_and_an_answer_on_its_way_their_grace(monkeypatch, tmp_path):
    """Only what has nothing to lose is cut: a frame being posted to the colony, and a file it is sending, are not held."""
    async def go() -> list[int]:
        monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
        app, counts = server.build_app("t", token="tok"), []

        async def post(request: web.Request) -> web.Response:
            counts.append(len(app["long_requests"]))
            return web.Response()

        async def file(request: web.Request) -> web.StreamResponse:
            counts.append(len(app["long_requests"]))              # asked and not answered: a stop may end it
            resp = web.StreamResponse(headers={"Content-Type": "image/webp"})
            await resp.prepare(request)
            await resp.write(b"half")
            await sent.wait()
            return resp
        sent, up = asyncio.Event(), web.Application()
        up.router.add_post("/frames", post)
        up.router.add_get("/art.webp", file)
        up_runner, up_url = await _site(up, 0.2)
        monkeypatch.setattr(server.config, "tni_url", lambda: up_url)
        runner, url = await _site(app, CAP_S)
        try:
            async with aiohttp.ClientSession() as client:
                async with client.post(url + "/tni/frames", params={"token": "tok"}, data=b"x") as r:
                    assert r.status == 200
                async with client.get(url + "/tni/art.webp", params={"token": "tok"}) as r:
                    assert await r.content.readany() == b"half"
                    counts.append(len(app["long_requests"]))
                    sent.set()
                    await r.read()
            return counts
        finally:
            await runner.cleanup()
            await up_runner.cleanup()

    assert asyncio.run(go()) == [0, 1, 0]


def test_a_colony_stream_that_ended_is_not_kept(monkeypatch, tmp_path):
    async def go() -> int:
        monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
        up = web.Application()
        up.router.add_get("/world/stream", _endless)
        up_runner, up_url = await _site(up, 0.2)
        monkeypatch.setattr(server.config, "tni_url", lambda: up_url)
        app = server.build_app("t", token="tok")
        runner, url = await _site(app, CAP_S)
        try:
            async with aiohttp.ClientSession() as client:
                async with client.get(url + "/tni/world/stream", params={"token": "tok"}, headers=EVENTS) as r:
                    await r.content.readany()
                    assert len(app["long_requests"]) == 1
            for _ in range(200):
                await asyncio.sleep(0.01)
                if not app["long_requests"]:
                    break
            return len(app["long_requests"])
        finally:
            await runner.cleanup()
            await up_runner.cleanup()

    assert asyncio.run(go()) == 0


def test_every_way_serve_runs_caps_the_wait(monkeypatch):
    """aiohttp's own default is 60 s, waited twice. Both of serve's paths (plain, and with the home Wi-Fi) pass ours."""
    assert 0 < config.STOP_REQUEST_WAIT_S * 2 < 20, "past the grace a restarting server is given"
    seen: dict[str, float] = {}

    class _Runner:
        def __init__(self, app, **kw) -> None:
            seen["lan"] = kw.get("shutdown_timeout", 60.0)

        async def setup(self) -> None:
            raise RuntimeError("far enough")

    monkeypatch.setattr(server.web, "AppRunner", _Runner)
    try:
        asyncio.run(server._serve_split(web.Application(), "127.0.0.1", "127.0.0.1", 0, None))
    except RuntimeError:
        pass
    monkeypatch.setattr(server.web, "run_app", lambda app, **kw: seen.update(plain=kw.get("shutdown_timeout", 60.0)))
    server._run_plain(web.Application(), "127.0.0.1", 0, None)
    assert seen == {"lan": config.STOP_REQUEST_WAIT_S, "plain": config.STOP_REQUEST_WAIT_S}
