"""Spec 059 FR7 / AC8 — each session keeps its own canvas, on one server.

The seams: the canvas's own HTTP routes (`/events`, `/canvas/status`, `/canvas/<op>`, `/placed`)
resolving `?session=`, and the lane folders on disk (`sessions/<s>.canvas/<lane>/`). Driven through a
real aiohttp app with only the canvas mounted (`aio.setup`), so what is asserted is what a page and the
CLI see — not the module's dicts.

What these catch: a frame drawn in one session painting on another session's page; a route that
ignores `?session=` (every assertion below is between two sessions, so a route that always answers
for the default fails); a new session whose folder is never read without a restart; a session name
that walks out of `sessions/`. What they miss: the page picking a session (scripts/sessionpicker.py),
and the voice half (the server's per-session state is ticket B's).
"""
import asyncio
import json
import queue

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas import watcher as watcher_mod


@pytest.fixture
def serving(monkeypatch, tmp_path):
    """The canvas as `serve` leaves it — every session's folder starts on first use — with the writer
    and watcher threads stubbed, so a test reads exactly what is on disk and nothing runs after it."""
    monkeypatch.setattr(fs.FolderStore, "start", lambda self, snapshot: None)
    monkeypatch.setattr(watcher_mod.Watcher, "start", lambda self: None)
    monkeypatch.setattr(canvas, "_serving", True)
    default = canvas._unstarted(canvas.default_session())
    for attr in ("store", "watcher", "started"):          # starting it here must not outlive the test
        monkeypatch.setattr(default, attr, getattr(default, attr))
    for name in ("tinkerers", "demo"):
        canvas._states.pop(name, None)
    yield tmp_path / "sessions"
    for name in ("tinkerers", "demo"):
        canvas._states.pop(name, None)


def _run(coro_fn):
    async def go():
        app = web.Application()
        aio.setup(app)
        async with TestClient(TestServer(app)) as client:
            return await coro_fn(client)
    return asyncio.run(go())


async def _events(client, query: str, n: int) -> list[tuple[str, dict]]:
    """The first `n` SSE events the canvas replays to a page that connects with `query` — or fewer, if
    the stream goes quiet for 2 s first (a replay is immediate, so quiet means there is no more)."""
    out = []
    resp = await client.get("/events" + query)
    event = None
    try:
        while len(out) < n:
            line = (await asyncio.wait_for(resp.content.readline(), 2.0)).decode().rstrip("\n")
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event:
                out.append((event, json.loads(line[6:])))
    except asyncio.TimeoutError:
        pass
    resp.close()
    return out


def test_a_frame_file_in_one_session_renders_only_in_that_session(serving):        # AC8
    """A frame written to `sessions/tinkerers.canvas/magnus/` reaches a page on `tinkerers` and is
    absent from the default session's page — with no restart: the session's canvas starts the first
    time a request names it."""
    d = serving / "tinkerers.canvas" / "magnus"
    d.mkdir(parents=True)
    (d / "plan.md").write_text("# tinkerers plan", encoding="utf-8")

    async def go(client):
        tk = await _events(client, "?session=tinkerers", 3)
        main = await _events(client, "", 2)
        return tk, main

    tk, main = _run(go)
    assert [p.get("id") for ev, p in tk if ev == "frame"] == ["plan"]
    assert tk[1][0] == "sync"
    assert {k: v for k, v in tk[1][1].items() if k != "now"} == {"live": "main", "lanes": {"magnus": ["plan"]}, "hands": {}}
    assert "magnus" not in main[1][1]["lanes"]                 # the default session never saw it


def test_an_op_lands_in_the_session_it_names_and_says_so(serving):                   # FR7 / FR10
    async def go(client):
        r = await client.post("/canvas/switch?session=demo", json={"to": "atlas"})
        body = await r.json()
        demo = await (await client.get("/canvas/status?session=demo")).json()
        default = await (await client.get("/canvas/status")).json()
        return body, demo, default

    before = canvas.live_lane()
    body, demo, default = _run(go)
    assert body["session"] == "demo" and body["live_lane"] == "atlas"
    assert demo["session"] == "demo" and demo["live_lane"] == "atlas"
    assert default["session"] == canvas.default_session()
    assert default["live_lane"] == before                      # the default's live lane did not move


def test_a_page_hears_only_its_own_sessions_events(serving):
    """The fan-out is per session: a switch in `demo` reaches a `demo` page and not a default one."""
    async def go(client):
        async def first_live_event(query):
            resp = await client.get("/events" + query)
            seen = []
            async for raw in resp.content:
                line = raw.decode()
                if line.startswith("event: "):
                    seen.append(line[7:].strip())
                if "switch" in seen:
                    break
            resp.close()
            return seen

        demo = asyncio.create_task(first_live_event("?session=demo"))
        main = asyncio.create_task(first_live_event(""))
        await asyncio.sleep(0.3)                               # both streams subscribed
        await client.post("/canvas/switch?session=demo", json={"to": "kepler"})
        await asyncio.wait_for(demo, 5)
        try:
            await asyncio.wait_for(main, 1.0)
            return True
        except asyncio.TimeoutError:
            return False

    assert _run(go) is False, "a default-session page received another session's switch"


def test_a_reload_reaches_every_sessions_pages(serving):
    """The page's own code is not one conversation's: `reload` goes to every session."""
    demo, default = queue.Queue(), queue.Queue()
    canvas.state("demo").subscribers.append(demo)
    canvas.state().subscribers.append(default)
    try:
        canvas.publish_all("reload", {"target": "ui"})
        assert demo.get_nowait()[0] == "reload"
        assert default.get_nowait()[0] == "reload"
    finally:
        canvas.state("demo").subscribers.remove(demo)
        canvas.state().subscribers.remove(default)


def test_inspect_gets_the_pages_answer_on_the_one_server(serving):
    """`inspect` waits for the page to POST `/inspected` back — on the SAME aiohttp server. A wait
    that blocks the event loop can never see that POST, so every inspect timed out (504), live,
    2026-10-21. A page here answers the way the real one does: on the `inspect` event."""
    async def go(client):
        async def page():
            resp = await client.get("/events")
            event = None
            while True:
                line = (await resp.content.readline()).decode().rstrip("\n")
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: ") and event == "inspect":
                    ask = json.loads(line[6:])
                    await client.post("/inspected", json={"id": ask["id"], "resolved": 1})
                    resp.close()
                    return

        task = asyncio.create_task(page())
        await asyncio.sleep(0.3)
        r = await client.post("/canvas/inspect", json={"selector": "A", "lane": "main"})
        body = await r.json()
        task.cancel()
        return r.status, body

    status, body = _run(go)
    assert status == 200 and body["resolved"] == 1, body


def test_inspect_answers_with_many_pages_open(serving):
    """Every open `/events` stream used to park a worker thread of the loop's default executor (its
    blocking `queue.get`). With the live server's pages, panes and stale streams that pool was full,
    so the inspect wait and the page's `/inspected` answer queued behind them and every inspect
    504'd (live, 2026-10-21, after the first fix). 40 streams are more than the pool's 32-worker cap."""
    async def go(client):
        idle = [await client.get("/events") for _ in range(40)]
        await asyncio.sleep(0.3)

        async def page():
            resp = await client.get("/events")
            event = None
            while True:
                line = (await resp.content.readline()).decode().rstrip("\n")
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: ") and event == "inspect":
                    ask = json.loads(line[6:])
                    await client.post("/inspected", json={"id": ask["id"], "resolved": 1})
                    resp.close()
                    return

        task = asyncio.create_task(page())
        await asyncio.sleep(0.3)
        r = await client.post("/canvas/inspect", json={"selector": "A", "lane": "main"})
        body = await r.json()
        task.cancel()
        for s in idle:
            s.close()
        return r.status, body

    status, body = _run(go)
    assert status == 200 and body["resolved"] == 1, body


def test_a_page_that_never_answers_is_named_as_asleep_with_a_remedy(serving):
    """A hidden tab or locked phone keeps its stream (so the question is "delivered") but runs no
    script. The 504 must say that, not leave an agent guessing at a server bug."""
    asleep = queue.Queue()
    canvas.state("demo").subscribers.append(asleep)
    try:
        code, body = canvas.apply("/inspect", {"selector": "A", "lane": "main"}, "demo")
    finally:
        canvas.state("demo").subscribers.remove(asleep)
    assert code == 504 and body["code"] == "page_silent" and body["asked"] == 1
    assert "shot" in body["remedy"]


@pytest.mark.parametrize("bad", ["..", "../x", "a/b", "-x", "a\\b"])
def test_a_name_that_is_not_a_session_is_refused_not_made_into_a_folder(serving, bad):
    async def go(client):
        r = await client.get("/canvas/status", params={"session": bad})
        return r.status, await r.json()

    status, body = _run(go)
    assert status == 400 and body["code"] == "invalid_session"
    assert bad not in canvas._states
