"""A page that dies without a word stops counting as what he sees when its event stream ends.

`canvas_view` (what `say` and `watch` tell an agent he is looking at) believed a visible page until its
last report was PAGE_VIEW_STALE_S (75 s) old. A tab that said goodbye or went hidden was dropped at once,
but a crash, a killed browser or a phone out of signal says nothing, so for up to 75 s agents were told he
could see a page that was gone. The page's `/events` stream now names its view and load, and when the
stream ends the view is gone, by pagehide's rule: only if that load is still the view's, so a reload's new
page, which may have reported first, is never ended by its old stream closing. 75 s stays as the backstop.

What this misses: a real browser crashing (mizar measured 14.6 s on a real page), and a phone losing
signal, which is not proven to end before the 75 s backstop at all: a relay can keep acknowledging the
keep-alive writes.
"""
import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import server as srv
from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas import watcher as watcher_mod

BODY = {"id": "p1", "load": "l1", "visible": True, "open": True, "lane": "atlas", "frame": "f"}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(fs.FolderStore, "start", lambda self, snapshot: None)
    monkeypatch.setattr(watcher_mod.Watcher, "start", lambda self: None)
    monkeypatch.setattr(canvas, "_serving", True)
    default = canvas._unstarted(canvas.default_session())
    for attr in ("store", "watcher", "started"):
        monkeypatch.setattr(default, attr, getattr(default, attr))
    monkeypatch.setattr(aio, "KEEPALIVE_S", 0.05)   # a closed stream is found at the next write
    st = SimpleNamespace(page_views={}, session="s")
    monkeypatch.setattr(srv, "_session_of", lambda request: st)
    monkeypatch.setattr(srv, "_check", lambda request, state: (request.query.get("token") == "t", "bad token"))
    a = web.Application()
    aio.setup(a)
    a.router.add_post("/page/view", srv.handle_page_view)
    a.router.add_get("/page/view", srv.handle_page_view)
    srv.watch_page_streams(a)
    return a


def _run(app, steps):
    async def go():
        async with TestClient(TestServer(app)) as c:
            return await steps(c)
    return asyncio.run(go())


async def _view(c):
    return (await (await c.get("/page/view?token=t")).json())["view"]


async def _open_then_drop(c, query):
    resp = await c.get("/events" + query)
    await asyncio.wait_for(resp.content.readline(), 2.0)   # the stream is up
    resp.close()


async def _settled(c, want, within=2.0):
    """The view once the server has noticed the stream end, or whatever it still is after `within`."""
    end = asyncio.get_running_loop().time() + within
    while True:
        got = await _view(c)
        if got == want or asyncio.get_running_loop().time() > end:
            return got
        await asyncio.sleep(0.05)


def test_a_page_whose_stream_ends_is_no_longer_what_he_sees(app):
    async def steps(c):
        await c.post("/page/view?token=t", json=BODY)
        assert await _view(c) == {"open": True, "lane": "atlas", "frame": "f"}
        await _open_then_drop(c, "?view=p1&load=l1")
        return await _settled(c, None)
    assert _run(app, steps) is None


def test_a_reloads_new_page_survives_its_old_stream_closing(app):
    async def steps(c):
        await c.post("/page/view?token=t", json=BODY)
        await c.post("/page/view?token=t", json={**BODY, "load": "l2", "frame": "g"})   # the reload spoke first
        await _open_then_drop(c, "?view=p1&load=l1")
        await asyncio.sleep(0.4)
        return await _view(c)
    assert _run(app, steps) == {"open": True, "lane": "atlas", "frame": "g"}


def test_a_reconnect_on_the_same_load_keeps_the_page_until_its_last_stream_ends(app):
    """EventSource reconnects with the same view and load. The new stream can be up before the server
    notices the old one closed (at its next keep-alive write), and that old end must not end a page that
    is still there (mizar, 2026-11-10: the view read null at 15.05 s with the second stream still open)."""
    async def steps(c):
        await c.post("/page/view?token=t", json=BODY)
        first = await c.get("/events?view=p1&load=l1")
        await asyncio.wait_for(first.content.readline(), 2.0)
        second = await c.get("/events?view=p1&load=l1")      # the reconnect
        await asyncio.wait_for(second.content.readline(), 2.0)
        first.close()
        await asyncio.sleep(0.4)                              # several keep-alives: the old end is noticed
        while_second_open = await _view(c)
        second.close()
        return while_second_open, await _settled(c, None)
    while_open, after = _run(app, steps)
    assert while_open == {"open": True, "lane": "atlas", "frame": "f"}
    assert after is None


def test_streams_for_one_view_count_together_whether_or_not_they_name_the_default_session(app):
    """mizar, 2026-11-10: after `command-bridge reload` the view read null for ~15 s while the page was alive.
    One stream asked with no session and the same page's next with `session=<default>`; counted on the raw
    query they were two, so the unnamed one ending marked the view gone."""
    named = "?view=p1&load=l1&session=" + canvas.default_session()

    async def steps(c):
        await c.post("/page/view?token=t", json=BODY)
        unnamed = await c.get("/events?view=p1&load=l1")
        await asyncio.wait_for(unnamed.content.readline(), 2.0)
        same = await c.get("/events" + named)
        await asyncio.wait_for(same.content.readline(), 2.0)
        unnamed.close()
        await asyncio.sleep(0.4)
        return await _view(c)
    assert _run(app, steps) == {"open": True, "lane": "atlas", "frame": "f"}


def test_a_stream_that_names_no_view_ends_nothing(app):
    async def steps(c):
        await c.post("/page/view?token=t", json=BODY)
        await _open_then_drop(c, "")   # the audio shell's stream, a spectate page
        await asyncio.sleep(0.4)
        return await _view(c)
    assert _run(app, steps) == {"open": True, "lane": "atlas", "frame": "f"}
