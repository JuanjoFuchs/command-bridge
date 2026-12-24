"""A camera move his page never ran reads as not landed, and a page coming back runs it.

JJ, the Android app minimized: "I had command bridge minimized and the frame didn't move."
magnus pointed at art-submit twice (no page ever answered the first, and only the reconnect's replay
answered the second), while `canvas_view` went on naming the gallery frame from before.
Light: pure state, an in-process aiohttp route, and the page's own functions run under node. No browser, no
server process.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import re
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from command_bridge import canvas
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas_server

PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")
AT = 1000000000.25


@pytest.fixture
def st(monkeypatch, tmp_path):
    """A canvas of this test's own, with one look on magnus's lane sent at AT."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(canvas_server, "_states", {})
    s = canvas_server.state()
    s.last_look["magnus"] = ("point", {"selector": "art-submit", "look": True, "lane": "magnus", "at": AT})
    return s


# --- the server: which look his page has not answered ------------------------------------------------------

def test_inside_the_grace_a_look_is_still_on_its_way(st):
    assert canvas_server.not_landed(st, "magnus", "phone", AT + 1.9) is None


def test_past_the_grace_with_no_answer_it_has_not_landed(st):
    assert canvas_server.not_landed(st, "magnus", "phone", AT + 2.1) == "art-submit"


def test_the_page_he_is_on_answering_lands_it(st):
    canvas_server.look_answered(st, AT, "phone")
    assert canvas_server.not_landed(st, "magnus", "phone", AT + 30) is None


def test_another_page_answering_says_nothing_about_his(st):
    """The laptop awake does not mean the minimized phone ran it."""
    canvas_server.look_answered(st, AT, "laptop")
    assert canvas_server.not_landed(st, "magnus", "phone", AT + 30) == "art-submit"


def test_an_answer_to_an_older_look_is_not_an_answer_to_this_one(st):
    canvas_server.look_answered(st, AT - 40, "phone")
    assert canvas_server.not_landed(st, "magnus", "phone", AT + 30) == "art-submit"


def test_a_page_that_names_no_view_answers_for_no_one(st):
    """The verifier: a bare /canvas tab, `shot`'s or `inspect`'s headless page, or spectate answering must not
    hide the frozen phone he is on."""
    canvas_server.look_answered(st, AT, None)
    assert canvas_server.not_landed(st, "magnus", "phone", AT + 30) == "art-submit"
    assert st.answered == {}


def test_a_lane_with_no_look_has_nothing_to_land(st):
    assert canvas_server.not_landed(st, "atlas", "phone", AT + 30) is None
    assert canvas_server.not_landed(st, None, "phone", AT + 30) is None


def test_the_grace_is_the_one_decided():
    from command_bridge import config
    assert config.LOOK_ANSWER_GRACE_S == 2.0


# --- canvas_view carries it ---------------------------------------------------------------------------------

def _rec(**k):
    return {"visible": True, "open": True, "lane": "magnus", "frame": "shared-gallery",
            "at": AT + 25, "touched": AT - 100, "since": AT - 2000, **k}


def test_canvas_view_names_the_frame_that_did_not_land(st):
    from command_bridge.server import canvas_view_now
    state = SimpleNamespace(session=st.name, page_views={"phone": _rec()})
    assert canvas_view_now(state, AT + 30) == {"open": True, "lane": "magnus", "frame": "shared-gallery",
                                               "not_landed": "art-submit"}


def test_canvas_view_is_unchanged_once_his_page_answered(st):
    from command_bridge.server import canvas_view_now
    canvas_server.look_answered(st, AT, "phone")
    state = SimpleNamespace(session=st.name, page_views={"phone": _rec(frame="art-submit")})
    assert canvas_view_now(state, AT + 30) == {"open": True, "lane": "magnus", "frame": "art-submit"}


def test_it_asks_about_the_page_he_is_on_not_any_page(st):
    """Two pages: he touched the phone last, the laptop answered. The phone's silence is what counts."""
    from command_bridge.server import canvas_view_now
    canvas_server.look_answered(st, AT, "laptop")
    state = SimpleNamespace(session=st.name, page_views={"laptop": _rec(touched=AT - 500),
                                                         "phone": _rec(touched=AT - 100)})
    view = canvas_view_now(state, AT + 30)
    assert view is not None and view.get("not_landed") == "art-submit"


def test_say_and_watch_are_told_what_not_landed_means():
    from command_bridge.cli import CANVAS_VIEW_DOC
    assert "not_landed" in CANVAS_VIEW_DOC and "LOOK_ANSWER_GRACE_S" in CANVAS_VIEW_DOC


# --- the routes -----------------------------------------------------------------------------------------------

class _Req:
    remote = "127.0.0.1"
    query: dict = {}

    def __init__(self, body=None, method="POST"):
        self._body = body
        self.method = method     # (each route's own: look-outcome is a POST, last-look a GET)

    async def json(self):
        return self._body


def test_a_page_reporting_an_outcome_is_an_answer_from_its_view(st):
    body = {"at": AT, "kind": "point", "outcome": "waiting", "lane": "magnus", "view": "phone1"}
    resp = asyncio.run(aio.handle_look_outcome(_Req(body)))   # type: ignore[arg-type]
    assert resp.status == 200
    assert st.answered.get("phone1") == AT


def test_an_answer_counts_even_past_the_log_cap(st, monkeypatch):
    """The cap keeps the log from growing; it must not make a live page read as frozen."""
    monkeypatch.setattr(aio, "_look_reports", [10 ** 9] * aio.LOOK_REPORTS_PER_WINDOW)
    monkeypatch.setattr(aio.time, "monotonic", lambda: 10 ** 9)
    body = {"at": AT, "kind": "look", "outcome": "framed", "lane": "magnus", "view": "phone1"}
    resp = asyncio.run(aio.handle_look_outcome(_Req(body)))   # type: ignore[arg-type]
    assert resp.status == 429
    assert st.answered.get("phone1") == AT


def test_a_view_that_is_not_a_page_id_is_not_taken(st):
    body = {"at": AT, "kind": "look", "outcome": "framed", "lane": "magnus", "view": "../../x"}
    asyncio.run(aio.handle_look_outcome(_Req(body)))   # type: ignore[arg-type]
    assert "../../x" not in st.answered


def test_the_last_look_route_hands_the_live_lanes_move_as_a_replay(st):
    st.live = "magnus"
    resp: Any = asyncio.run(aio.handle_last_look(_Req(method="GET")))   # type: ignore[arg-type]
    got = json.loads(resp.body)
    assert got["event"] == "point"
    assert got["payload"]["selector"] == "art-submit" and got["payload"]["at"] == AT
    assert got["payload"]["replay"] is True
    st.live = "atlas"
    resp = asyncio.run(aio.handle_last_look(_Req(method="GET")))   # type: ignore[arg-type]
    assert json.loads(resp.body) == {"event": None}


def test_the_last_look_route_is_mounted():
    from aiohttp import web
    app = web.Application()
    aio.setup(app)
    assert any(getattr(r.resource, "canonical", None) == "/canvas/last-look" and r.method == "GET"
               for r in app.router.routes())


# --- the page ---------------------------------------------------------------------------------------------------

def _block(src: str, head: str) -> str:
    start = src.index(head)
    depth, i = 0, src.index("{", start)
    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


def _node(js: str) -> Any:
    return json.loads(subprocess.run([NODE or "node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=20,
                                     check=True).stdout)


@needs_node
def test_the_report_names_the_page_view_it_came_from():
    js = ("let sent = null; const live = 'magnus'; const seenFrame = null; const portReady = () => true;"
          "const withSession = p => p; const document = { visibilityState: 'visible' };"
          "const performance = { now: () => 1000 };"
          "const fetch = (url, o) => { sent = JSON.parse(o.body); return Promise.resolve(); };"
          "const window = { parent: { cbViewStream: () => 'view=phone1&load=abc' } };\n"
          + _block(PAGE, "function pageView(") + "\n" + _block(PAGE, "function lookReq(") + "\n"
          + _block(PAGE, "function reportLook(")
          + "\nreportLook(lookReq({ at: 5 }, 'point'), 'waiting'); const a = sent.view;"
          + "\nwindow.parent = window; reportLook(lookReq({ at: 5 }, 'point'), 'waiting');"
          + "\nconsole.log(JSON.stringify([a, sent.view]));")
    assert _node(js) == ["phone1", None]


@needs_node
def test_a_frozen_page_is_told_from_a_running_one():
    js = (_block(PAGE, "function wokeAfterFreeze(").replace("FROZEN_GAP_MS", "5000")
          + "\nconsole.log(JSON.stringify([wokeAfterFreeze(0, 1000), wokeAfterFreeze(0, 5000),"
          " wokeAfterFreeze(0, 5001), wokeAfterFreeze(0, 30000)]));")
    assert _node(js) == [False, False, True, True]
    assert "const FROZEN_GAP_MS = 5000;" in PAGE


def _catch_up_js(script: str) -> str:
    """`catchUpLook` run under node: a fetch that fails `fails` times then answers `reply`, timers run at once."""
    return ("const calls = []; let fails = 0, reply = null, asked = 0;"
            "const document = { hidden: false }; const withSession = p => p;"
            "const setTimeout = (f) => Promise.resolve().then(f);"
            "const onPointMsg = m => calls.push(['point', m.selector]); const onLookMsg = m => calls.push(['look', m.id]);"
            "const fetch = () => { asked++; return fails-- > 0 ? Promise.reject(new Error('offline'))"
            " : Promise.resolve({ json: () => Promise.resolve(reply) }); };\n"
            + PAGE[PAGE.index("const CATCH_UP_TRIES"):PAGE.index("document.addEventListener(\"visibilitychange\", () => { if (!document.hidden) catchUpLook(); });")]
            + "\n" + script + "\n"
            "new Promise(r => globalThis.setTimeout(r, 300)).then(() => { console.log(JSON.stringify({ calls, asked })); process.exit(0); });")


@needs_node
@pytest.mark.parametrize("script,want,why", [
    ("reply = { event: 'point', payload: { selector: 'b', replay: true } }; catchUpLook();",
     {"calls": [["point", "b"]], "asked": 1}, "a point comes back through the stream's own handler"),
    ("reply = { event: 'look', payload: { id: 'c', replay: true } }; catchUpLook();",
     {"calls": [["look", "c"]], "asked": 1}, "so does a look"),
    ("reply = { event: 'look', payload: { id: 'c' } }; catchUpLook();",
     {"calls": [], "asked": 1}, "only a replay: the replay rules decide"),
    ("reply = { event: null }; catchUpLook();", {"calls": [], "asked": 1}, "no look on the lane"),
    ("fails = 2; reply = { event: 'look', payload: { id: 'c', replay: true } }; catchUpLook();",
     {"calls": [["look", "c"]], "asked": 3}, "the network not back yet: tried again"),
    ("fails = 99; catchUpLook();", {"calls": [], "asked": 4}, "four tries, then the stream's own replay"),
    ("document.hidden = true; catchUpLook();", {"calls": [], "asked": 0}, "a hidden page asks nothing"),
])
def test_coming_back_brings_the_last_look_through_the_streams_handler(script, want, why):
    assert _node(_catch_up_js(script)) == want, why


def test_a_look_that_must_wait_for_its_frame_answers_at_once():
    wait = _block(PAGE, "function lookOrWait(")
    assert wait.index('reportLook(req, "waiting")') < wait.index("const p = pendingLook =")


def test_a_replay_the_page_skips_still_answers():
    for fn, kind in (("function onPointMsg(", "point"), ("function onLookMsg(", "look")):
        body = _block(PAGE, fn)
        skip = body[body.index("msg.replay && !replayIsNews(msg)"):]
        skip = skip[:skip.index("return;")]
        assert f'reportLook(lookReq(msg, "{kind}"), "replay_skipped")' in skip, fn


def test_coming_back_asks_for_the_last_look_and_runs_it_by_the_replay_rules():
    up = _block(PAGE, "function catchUpLook(")
    assert '"/canvas/last-look"' in up
    assert "d.payload.replay" in up                       # only a replay: the replay rules apply
    assert "onPointMsg(d.payload)" in up and "onLookMsg(d.payload)" in up
    assert "document.hidden" in up                        # a hidden page has nothing to show him
    tail = PAGE[PAGE.index("function catchUpLook("):]
    assert re.search(r'addEventListener\("visibilitychange", \(\) => \{ if \(!document\.hidden\) catchUpLook\(\); \}\)', tail)
    assert re.search(r'addEventListener\("pageshow", e => \{ if \(e\.persisted\) catchUpLook\(\); \}\)', tail)
    assert re.search(r"if \(wokeAfterFreeze\(frozenTick, now\)\) catchUpLook\(\);", tail)


def test_the_stream_and_the_catch_up_share_one_handler():
    assert 'es.addEventListener("point", e => onPointMsg(JSON.parse(e.data)));' in PAGE
    assert 'es.addEventListener("look", e => onLookMsg(JSON.parse(e.data)));' in PAGE
