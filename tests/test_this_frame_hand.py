"""With several pages open, `canvas_view` names the page his HAND was last on, not one that merely came to the front.

He said "this frame" while looking at one frame on the laptop, and the lead's `canvas_view` named another: with three
pages open it takes the page touched last, and a page counted as touched when it became visible or got focus back,
not only on a tap or a key. A phone screen waking, or the app coming to the front, took it from the laptop with
nobody touching either. The page now says which kind each touch was; only a hand moves `canvas_view`, and the chosen
page is stamped with its touch time and kind whenever the choice changes, so the next case can be read.

Drives the real `/page/view` route and the real page source; no browser.
"""
import asyncio
import pathlib
import re
from types import SimpleNamespace

import pytest

from command_bridge import server as srv
from command_bridge import timing

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")


@pytest.fixture
def client(monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    st = SimpleNamespace(page_views={}, session="s")
    monkeypatch.setattr(srv, "_session_of", lambda request: st)
    monkeypatch.setattr(srv, "_check", lambda request, state: (True, ""))
    stamps = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: stamps.append({"stage": stage, **f}))
    app = web.Application()
    app.router.add_post("/page/view", srv.handle_page_view)
    app.router.add_get("/page/view", srv.handle_page_view)

    async def go():
        c = TestClient(TestServer(app))
        await c.start_server()
        return c
    return go, stamps, st


def _page(pid, frame, **extra):
    return {"id": pid, "load": pid + "-l", "visible": True, "open": True, "lane": "magnus", "frame": frame, **extra}


def _run(client, steps):
    go, stamps, st = client

    async def main():
        c = await go()
        try:
            for body in steps:
                assert (await c.post("/page/view", json=body)).status == 200
                await asyncio.sleep(0.01)
            return (await (await c.get("/page/view")).json())["view"]
        finally:
            await c.close()
    return asyncio.run(main()), stamps


def test_a_page_made_visible_with_no_hand_does_not_take_the_view(client):
    view, _ = _run(client, [_page("laptop", "a", touch="hand"),
                            _page("phone", "b", touch="visible")])
    assert view["frame"] == "a" and view["chosen"] == "touched last"


def test_focus_coming_back_is_not_a_hand_either(client):
    view, _ = _run(client, [_page("laptop", "a", touch="hand"),
                            _page("phone", "b", touch="focus")])
    assert view["frame"] == "a"


def test_his_hand_on_the_other_page_does_take_it(client):
    view, _ = _run(client, [_page("laptop", "a", touch="hand"),
                            _page("phone", "b", touch="hand")])
    assert view["frame"] == "b"


def test_an_older_page_that_says_only_true_still_counts_as_a_hand(client):
    """A page loaded before this change sends touch: true for every kind; it keeps working as it did."""
    view, _ = _run(client, [_page("laptop", "a", touch="hand"), _page("phone", "b", touch=True)])
    assert view["frame"] == "b"


def test_the_chosen_page_is_stamped_with_its_touch_when_the_choice_changes(client):
    _, stamps = _run(client, [_page("laptop", "a", touch="hand"), _page("phone", "b", touch="visible"),
                              _page("phone", "b", touch="hand")])
    chosen = [s for s in stamps if s["stage"] == "canvas_view_chosen"]
    assert [c["page"] for c in chosen] == ["laptop", "phone"], "stamped on each change, not on every report"
    assert chosen[-1]["touch_kind"] == "hand" and chosen[-1]["pages"] == 2 and chosen[-1]["touched"]


# ---- the page says which kind ------------------------------------------------------------------------------------

def test_the_page_names_each_touch_kind():
    assert re.search(r'addEventListener\("pointerdown", \(\) => touchPageView\("hand"\), true\)', PAGE)
    assert re.search(r'addEventListener\("keydown", \(\) => touchPageView\("hand"\), true\)', PAGE)
    assert 'touchPageView("focus")' in PAGE and 'touchPageView("visible")' in PAGE
    assert re.search(r'type === "cb-view-touch"\) touchPageView\("hand"\)', PAGE), "a tap on the canvas is a hand"
    fn = PAGE[PAGE.index("function touchPageView("):]
    fn = fn[:fn.index("\n  }\n")]
    assert "touch: kind" in fn


# ---- a mouse moving or a wheel turning is his hand; a page re-laid out under a resting cursor is not ---------------

NODE = __import__("shutil").which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _page_fn(name: str) -> str:
    start = PAGE.rindex("\n", 0, PAGE.index(f"function {name}(")) + 1
    return PAGE[start:PAGE.index("\n  }\n", start) + len("\n  }")]


def _hands(script: str) -> list:
    """touchPageView and handMoved from the page, run under node with the clock and the sender stubbed. `sent` is the
    touch kind of each report the page made."""
    import json
    import subprocess
    gap = re.search(r"var VIEW_TOUCH_GAP_MS = \d+;", PAGE)
    hand_at = re.search(r"var handAtX = [^\n]*", PAGE)
    assert gap and hand_at and NODE
    prog = "\n".join([gap.group(0), "let viewTouchAt = 0, now = 100000; Date.now = () => now;",
                      "const document = { hidden: false }, sent = [];",
                      "function sendPageView(extra) { sent.push(extra.touch); }",
                      hand_at.group(0),
                      _page_fn("touchPageView"), _page_fn("handMoved"), script, "console.log(JSON.stringify(sent));"])
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_node
def test_the_mouse_moving_on_the_laptop_takes_the_view_and_a_resting_cursor_does_not():
    """Alt-tab or Ctrl+Tab to the laptop is focus only, no hand, so canvas_view stayed on the phone until his first
    click. The mouse moving in his hand is his hand. A pointermove at the same screen point (a page re-laid out under a
    resting cursor) is not, and the first one a page sees only sets where the cursor was."""
    got = _hands(r"""
      const mv = (x, y) => handMoved({ type: "pointermove", screenX: x, screenY: y });
      // each step past the throttle's gap, so only the rule under test can keep a report back
      mv(10, 10);                       // first sight of the cursor: where it rests, not a move
      now += 6000; mv(10, 10);          // the page re-laid out under it
      now += 6000; mv(10, 10);
      now += 6000; mv(40, 12);          // his hand: a hand report
      now += 1000; mv(60, 15);          // inside the gap: throttled
      now += 6000; mv(60, 15);          // still: nothing
      handMoved({ type: "wheel" });     // the wheel turning: a hand report
    """)
    assert got == ["hand", "hand"]


@needs_node
def test_a_wake_never_uses_up_the_hands_throttle():
    """A phone waking reports `visible`; the tap right after it must still go out as a hand."""
    got = _hands(r"""touchPageView("visible"); touchPageView("hand"); touchPageView("focus"); touchPageView("hand");""")
    assert got == ["visible", "hand", "focus"]


def test_the_page_and_its_canvas_listen_for_the_moving_hand():
    assert re.search(r'addEventListener\("pointermove", handMoved, (true|\{[^}]*\})\)', PAGE)
    assert re.search(r'addEventListener\("wheel", handMoved, (true|\{[^}]*\})\)', PAGE)
    canvas = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
    assert re.search(r'view\.addEventListener\("pointermove", tellMoved', canvas), "the canvas fills most of the page"
    assert re.search(r'view\.addEventListener\("wheel", tellMoved', canvas)


@needs_node
def test_the_canvas_tells_a_moving_hand_and_not_a_resting_cursor():
    """The canvas fills most of the page and its events never reach the parent, so it says a hand moved itself
    (tellMoved). Same rule as the page: the first sight of the cursor and the same point again are not a hand, a
    real move and a wheel are; at most once a second from here."""
    import json
    import subprocess
    canvas = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
    start = canvas.index("  let movedAtX = null")
    body = canvas[start:canvas.index("\n  }\n", start) + len("\n  }")]
    prog = "\n".join(["let now = 100000; Date.now = () => now; let told = 0; const tellTouched = () => { told++; };",
                      body, r"""
      const mv = (x, y) => tellMoved({ type: "pointermove", screenX: x, screenY: y });
      const out = [];
      mv(10, 10); out.push(told);                  // first sight: where it rests
      now += 2000; mv(10, 10); out.push(told);     // the same point: a re-layout under a resting cursor
      now += 2000; mv(30, 12); out.push(told);     // a real move: told
      now += 300; mv(50, 14); out.push(told);      // inside the second: held
      now += 2000; tellMoved({ type: "wheel" }); out.push(told);   // the wheel: told
      console.log(JSON.stringify(out));
    """])
    assert NODE
    done = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [0, 0, 1, 1, 2]


# ---- a page going stale changes the choice: stamped, with why -------------------------------------------------------

def test_a_page_going_stale_is_stamped_when_the_view_is_next_read(monkeypatch):
    """The laptop his hand was on stops reporting; past PAGE_VIEW_STALE_S the phone is the page canvas_view speaks for.
    That change used to wait for the next report to be stamped, and then read as a touch. Now any read stamps it,
    with why: stale, and when the old page went stale."""
    stamps = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: stamps.append({"stage": stage, **f}))
    t0 = 1_000_000.0
    st = SimpleNamespace(session="s", view_chosen="laptop", page_views={
        "laptop": {**_page("laptop", "a"), "at": t0, "touched": t0, "touch_kind": "hand"},
        "phone": {**_page("phone", "b"), "at": t0 + 70, "since": t0 + 1}})
    later = t0 + srv.config.PAGE_VIEW_STALE_S + 5
    st.page_views["phone"]["at"] = later - 1
    view = srv.canvas_view_now(st, later)
    assert view and view["frame"] == "b"
    chosen = [s for s in stamps if s["stage"] == "canvas_view_chosen"]
    assert len(chosen) == 1, stamps
    assert chosen[0]["page"] == "phone" and chosen[0]["why"] == "stale" and chosen[0]["was"] == "laptop"
    assert chosen[0]["stale_at"] == round(t0 + srv.config.PAGE_VIEW_STALE_S, 3)
    srv.canvas_view_now(st, later + 1)
    assert len([s for s in stamps if s["stage"] == "canvas_view_chosen"]) == 1, "once per change"
