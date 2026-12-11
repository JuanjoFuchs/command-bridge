"""The phone-look-focus stack on a real page: a look frames at once, follows a card that keeps growing for ~35 s with
the glide, and a look replaced before it lands says by what (BROWSER RUN: an away slot, mizar's runbook step 3).

mizar's away-runbook row, "phone-look-focus stack (replaces look-media-glide)": framed within 1 s;
followed with a glide past 30 s; a dropped look reports `superseded` with `by`. The unit halves are
tests/test_look_follow_glides.py and tests/test_phone_look_focus.py (node over page.py); this is the wiring.

- FRAMED WITHIN 1 S: a look at a card on the page reports `framed` with waited_ms under 1000.
- FOLLOWED PAST 30 S, WITH THE GLIDE: the card's content grows at 10, 20, 30 and 38 s after the look, the way three
  mp4s size it over his phone's link. Each growth must move the camera by the flight (`cbLookLeft()` > 0 right after,
  which a jump never sets) and leave the whole card on screen. The 38 s growth is the one LOOK_HOLD_MS counted from
  the first frame would have dropped.
- SUPERSEDED BY WHAT: a look waiting on a frame not drawn yet, then his step button: `superseded` with `by: "step"`.

Real Chromium against the real canvas page and SSE route, in-process on an ephemeral port; never his server.
Run: python -m pytest tests/test_look_follow_page.py -rA -p no:cacheprovider   (~60 s; needs playwright's chromium)
"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from command_bridge import browser_low, timing
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

LANE = "_look_follow"
HERE = '<div style="width:420px;height:260px;background:#234">here</div>'
GROW = '<div class="grower" style="width:480px;height:200px;background:#243">grows like a clip loading</div>'


@pytest.fixture(scope="module")
def base_url():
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
    yield f"http://127.0.0.1:{box['port']}"
    from tests.aio_loop import stop_loop
    stop_loop(loop)


@pytest.fixture
def page(base_url):
    pw = pytest.importorskip("playwright.sync_api")
    canvas.set_live(LANE)
    canvas.state().last_look.pop(LANE, None)   # each test's page starts with no look replayed from the one before
    for fid, content in (("here", HERE), ("grow", GROW)):
        code, body = canvas.apply("/frame", {"id": fid, "kind": "html", "content": content, "lane": LANE})
        assert code == 200, body
    try:
        with pw.sync_playwright() as p:
            try:
                browser = browser_low.launch(p)
            except Exception as exc:  # noqa: BLE001
                no_chromium(exc)
            pg = browser.new_page(viewport={"width": 1280, "height": 800})
            pg.goto(base_url + "/canvas")
            pg.wait_for_function("() => ['here', 'grow'].every(f => { const c = document.querySelector("
                                 "`[data-frame=\"${f}\"]`); return c && c.offsetWidth > 0; })", timeout=20000)
            pg.wait_for_timeout(800)
            yield pg
            browser.close()
    finally:
        canvas.state().lanes.pop(LANE, None)


def outcomes(at, n, timeout_s=9.0):
    end = time.monotonic() + timeout_s
    got: list[dict] = []
    while time.monotonic() < end:
        try:
            with open(timing.path(canvas.state().name), encoding="utf-8") as f:
                got = [r for r in (json.loads(line) for line in f)
                       if r.get("stage") == "canvas_look_outcome" and r.get("at") == at]
        except FileNotFoundError:
            got = []
        if len(got) >= n:
            return got
        time.sleep(0.1)
    return got


def send(event, **payload):
    canvas._publish_look(canvas.state(), event, {"lane": LANE, **payload})
    return canvas.state().last_look[LANE][1]["at"]


def card_on_screen(pg, fid):
    """The card covers the view's centre: true when it is framed whole, and when it is too tall to show whole and read,
    so the camera fits its width and parks at its top (zoomTo)."""
    return pg.evaluate(f"""() => {{
        const r = document.querySelector('[data-frame="{fid}"]').getBoundingClientRect();
        const v = document.getElementById('view').getBoundingClientRect();
        const cx = (v.left + v.right) / 2, cy = (v.top + v.bottom) / 2;
        return r.left <= cx && cx <= r.right && r.top <= cy && cy <= r.bottom; }}""")


def test_a_look_frames_at_once_and_lands_in_view(page):
    at = send("look", id="here", all=False)
    got = outcomes(at, 2)
    assert [g["outcome"] for g in got] == ["framed", "landed"], got
    assert got[0]["waited_ms"] < 1000, got
    assert got[1]["in_view"] is True, got


def test_a_card_that_keeps_growing_is_followed_with_the_glide_past_30_s(page):
    at = send("look", id="grow", all=False)
    assert [g["outcome"] for g in outcomes(at, 2)] == ["framed", "landed"]
    t0 = time.monotonic()
    for when_s, height in ((10, 900), (20, 1800), (30, 2700), (38, 3600)):
        page.wait_for_timeout(max(0, int((t0 + when_s - time.monotonic()) * 1000)))
        page.evaluate(f"() => {{ document.querySelector('[data-frame=\"grow\"] .grower').style.height = '{height}px'; }}")
        # The relayout runs on a short timer after the ResizeObserver: catch the move while it is under way.
        page.wait_for_function("() => window.cbLookLeft() > 0", timeout=2000)
        page.wait_for_timeout(1200)                 # the flight lands
        assert card_on_screen(page, "grow"), f"lost the card after the {when_s} s growth"


def test_a_look_replaced_before_it_lands_says_by_what(page):
    at = send("point", selector="later", look=True, zoom=False)
    page.wait_for_timeout(300)
    # WHICHEVER ARROW HAS SOMEWHERE TO GO (mizar's full suite run 2): the view can start on the LAST frame
    # (the latest edit, or a look replayed on connect), where the next arrow is disabled and a step is a no-op, so the
    # look was never replaced. Either arrow is a step.
    arrow = "#step-next:not([disabled]), #step-prev:not([disabled])"
    page.wait_for_selector(arrow, timeout=5000)
    page.click(arrow)
    got = outcomes(at, 2)
    assert [(g["outcome"], g.get("by")) for g in got] == [("waiting", None), ("superseded", "step")], got
