"""A real canvas page reports what it did with each camera move: every outcome kind, once.

The browser half of bfd00e0 + def79df (vela, 2026-11-14 13:00: "a real page posts each outcome kind once").
The unit tests read page.py and run reportLook under node; this drives the page itself in Chromium, with the
canvas app in-process on an ephemeral port (as test_canvas_skyline.py), and reads the timing log the route
writes. Each look goes out through the server's own `_publish_look`, so `canvas_look_sent` is checked too.

Needs Chromium (Playwright); skipped without it. HEAVY: a browser run, only in an away slot.
"""
import asyncio
import json
import threading
import time

import pytest

from command_bridge import browser_low, timing
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")
LANE = "_look_page"


@pytest.fixture(scope="module")
def page_url():
    from aiohttp import web
    loop = asyncio.new_event_loop()
    started = threading.Event()
    box = {}

    async def boot():
        app = web.Application()
        aio.setup(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        box["port"] = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{box['port']}/canvas"
    from tests.aio_loop import stop_loop
    stop_loop(loop)


@pytest.fixture
def page(page_url):
    canvas.set_live(LANE)
    code, body = canvas.apply("/frame", {"id": "here", "kind": "html", "lane": LANE,
                                         "content": '<div style="width:400px;height:300px"></div>'})
    assert code == 200, body
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        pg = b.new_page(viewport={"width": 1280, "height": 800})
        pg.goto(page_url)
        pg.wait_for_function("() => { const c = document.querySelector('[data-frame=\"here\"]');"
                             " return c && c.offsetWidth > 0; }", timeout=20000)
        pg.wait_for_timeout(800)
        yield pg
        b.close()
    canvas.state().lanes.pop(LANE, None)


def rows(stage):
    try:
        with open(timing.path(canvas.state().name), encoding="utf-8") as f:
            return [r for r in (json.loads(line) for line in f) if r.get("stage") == stage]
    except FileNotFoundError:
        return []


def send(event, **payload):
    """One look through the server's own publish path; returns its `at`."""
    canvas._publish_look(canvas.state(), event, {"lane": LANE, **payload})
    return canvas.state().last_look[LANE][1]["at"]


def outcome_for(at, timeout_s=8.0):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        got = [r for r in rows("canvas_look_outcome") if r.get("at") == at]
        if got:
            return got
        time.sleep(0.1)
    return []


def outcomes_until(at, n, timeout_s=9.0):
    """A look that waits reports `waiting` at once (the page got it: `canvas.not_landed`), then how it ended: wait
    for both, in order."""
    end = time.monotonic() + timeout_s
    got = []
    while time.monotonic() < end:
        got = [r for r in rows("canvas_look_outcome") if r.get("at") == at]
        if len(got) >= n:
            return got
        time.sleep(0.1)
    return got


def once(at, n=1, timeout_s=9.0):
    """`n` reports for this look, and still `n` a second later: ONCE is the claim, and a helper that returns the moment
    it has n rows can't see a second report (mizar)."""
    got = outcomes_until(at, n, timeout_s)
    assert len(got) == n, got
    time.sleep(1.0)
    again = [r for r in rows("canvas_look_outcome") if r.get("at") == at]
    assert len(again) == n, ("reported more than once", again)
    return got


def test_each_outcome_kind_is_reported_once_by_a_real_page(page):
    # framed: a look at a frame that is on the page, then where the camera stopped (test_look_landed.py)
    at = send("look", id="here", all=False)
    got = once(at, 2)
    assert [g["outcome"] for g in got] == ["framed", "landed"], got
    assert got[0]["visible"] is True and got[0]["shown"] is True and got[0]["page_age_s"] >= 0
    assert got[1]["in_view"] is True and got[1]["seen"] == 1, got

    # framed, whole lane
    at = send("look", id="", all=True)
    got = once(at)
    assert [(g["outcome"], g.get("whole")) for g in got] == [("framed", True)], got

    # expired: a frame that never comes (LOOK_WAIT_MS is 5 s), found false; `waiting` first
    at = send("point", selector="never-made", look=True, zoom=False)
    got = once(at, 2)
    assert [(g["outcome"], g.get("found")) for g in got] == [("waiting", None), ("expired", False)], got

    # superseded: waiting on a frame not drawn yet, then a newer look replaces it; `waiting` first
    at_old = send("point", selector="later", look=True, zoom=False)
    page.wait_for_timeout(300)
    at_new = send("look", id="here", all=False)
    assert [g["outcome"] for g in once(at_old, 2)] == ["waiting", "superseded"]
    assert [g["outcome"] for g in once(at_new, 2)] == ["framed", "landed"]

    # other_lane: a look for a lane this page is not on
    canvas._publish(canvas.state(), "look", {"id": "here", "all": False, "lane": "someone-else", "at": 1.5})
    got = once(1.5)
    assert [g["outcome"] for g in got] == ["other_lane"], got

    # parked_hidden, then the same request re-run as `shown` once the canvas is visible again
    page.evaluate("() => { document.getElementById('view').style.width = '10px'; }")
    page.wait_for_timeout(300)
    at = send("look", id="here", all=False)
    got = outcome_for(at)
    assert [g["outcome"] for g in got] == ["parked_hidden"], got
    page.evaluate("() => { document.getElementById('view').style.width = ''; }")
    got = once(at, 3)
    assert [(g["outcome"], g["kind"]) for g in got] == [("parked_hidden", "look"), ("framed", "shown"),
                                                        ("landed", "shown")], got

    # every look the server sent was stamped sent, with the page that got it
    sent = {r["at"]: r for r in rows("canvas_look_sent")}
    assert all(sent[a]["delivered_to"] >= 1 for a in (at_old, at_new, at))
