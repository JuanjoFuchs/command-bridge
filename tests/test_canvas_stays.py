"""The agent shows and hides the canvas, he can too, and `say` and `watch` say what he is looking at.

JJ: "the fact that the canvas hides when I speak, after I speak ... I would like you to
have control on when to show or hide the canvas ... on these turns I need to go and click to open the
canvas again." · "in the say or the watch, if it's possible to include feedback of whether the
canvas is open or not and what frame is focused right now so that you know what I'm seeing".

The page's own functions run under node (skipped without it); the real page is `scripts/canvasstays.py`.
"""
import json
import pathlib
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    return json.loads(out.stdout)


_SIM = r"""
let liveLane = "atlas", defaultLane = "atlas", open = false, canvasLane = null;
const posted = [];
const sc = { contentWindow: { postMessage: (m) => posted.push(m) } };
const document = { body: { classList: { contains: () => open, add() { open = true; }, remove() { open = false; } } },
                   getElementById: () => sc, querySelectorAll: () => [] };
const location = { origin: "x" };
function setTimeout() {}
function switchLane() {}
function paintOpenButtons() {}
function viewsFollow() {}   // (the views follow the canvas: scripts/repotree.py --views)
function tellCanvasLook(lane, id) { posted.push({lane, id}); }
const SHOW_LEAD_OPEN_MS = 900, SHOW_LEAD_MOVE_MS = 650;
const canvasLookedAt = {}, canvasLook = {}, canvasClosedAt = {}, canvasLandsAt = {};
function tellCanvasLead() {}
const NATIVE = false;
const reported = [], opened = [];
function reportCanvasClosed(lane) { reported.push(lane); }
function reportCanvasOpened(lane, why) { opened.push([lane, why]); }
function isWorker() { return false; }
const laneActivity = { lanes: { atlas: { has_frame: true } } };
function event(d) {   // the shipped listener's order, minus the replay guard
  if (canvasShowsFrame(d)) canvasLook[d.lane] = true;
  if (canvasEventOpensNow(d)) autoCanvasOnLook(d.lane);
}
""" + "\n".join(_fn(INDEX, n) for n in (
    "openCanvas", "canvasEventIsLook", "canvasShowsFrame", "canvasEventOpensNow",
    "autoCanvasOnLook", "autoCanvasOnClip", "clipShow", "canvasShow", "closeCanvas", "toggleCanvasFor", "canvasByKey"))


def _trace(steps: str) -> list:
    return _node(_SIM + "\nconst trace = [];\n" + steps + "\nprocess.stdout.write(JSON.stringify(trace));")


# --- nothing but an agent's verb or his hand closes it -------------------------------------------

@needs_node
def test_a_clip_sent_before_a_close_leaves_it_closed_and_one_sent_after_opens_it():
    # On the server's clock, so a phone with a wrong clock changes nothing: t=100 sent, t=101 closed.
    assert _trace("""
closeCanvas(101); trace.push(open);
trace.push(clipShow({lane: "atlas", show: "board", said_at: 100})); trace.push(open);   // sent before it
trace.push(posted.length);                                                               // and no camera move
trace.push(clipShow({lane: "atlas", show: "board", said_at: 102})); trace.push(open);   // sent after it
""") == [False, 0, False, 0, 900, True]


@needs_node
def test_a_close_on_another_lane_says_nothing_about_this_lanes_clip():
    assert _trace("""
liveLane = "vega"; closeCanvas(101); liveLane = "atlas";
clipShow({lane: "atlas", show: "board", said_at: 100}); trace.push(open);
""") == [True]


@needs_node
def test_an_agents_close_counts_even_with_the_canvas_already_shut():
    assert _trace("""
canvasShow({lane: "atlas", action: "close", at: 101}); trace.push(open, canvasClosedAt.atlas);
clipShow({lane: "atlas", show: "board", said_at: 100}); trace.push(open);
""") == [False, 101, False]


@needs_node
def test_his_close_asks_the_server_when_and_an_agents_needs_no_answer():
    assert _trace("""
closeCanvas(); trace.push(reported.slice(), canvasClosedAt.atlas > 1000);
reported.length = 0; closeCanvas(5); trace.push(reported.slice(), canvasClosedAt.atlas);
""") == [["atlas"], True, [], 5]


@needs_node
def test_a_clip_with_a_look_opens_it_and_a_plain_clip_touches_nothing():
    assert _trace("""
event({kind: "cue", lane: "atlas", marks: 1, arm: true}); trace.push(open);   // armed: not yet
autoCanvasOnClip({lane: "atlas"}); trace.push(open);                         // its clip plays
autoCanvasOnClip({lane: "atlas"}); trace.push(open);                         // a plain clip after it
""") == [False, True, True]


@needs_node
def test_his_close_is_not_undone_by_the_next_plain_clip():
    # The trap in the old flag: a `point --look` left its "next clip shows the canvas" flag up, so
    # the clip after his tap would have reopened what he had just closed.
    assert _trace("""
event({kind: "point", lane: "atlas", selector: "f1", look: true}); trace.push(open);
closeCanvas(); trace.push(open);
autoCanvasOnClip({lane: "atlas"}); trace.push(open);
""") == [True, False, False]


@needs_node
def test_his_close_is_not_undone_by_a_clip_that_was_armed_before_it():
    assert _trace("""
event({kind: "cue", lane: "atlas", marks: 1, arm: true});
openCanvas("atlas"); closeCanvas(); trace.push(open);
autoCanvasOnClip({lane: "atlas"}); trace.push(open);
""") == [False, False]


@needs_node
def test_an_agents_say_show_opens_what_he_closed():
    assert _trace("""
openCanvas("atlas"); closeCanvas(); trace.push(open);
trace.push(clipShow({lane: "atlas", show: "board"})); trace.push(open);
""") == [False, 900, True]


@needs_node
def test_each_of_the_six_ways_it_opens_reports_its_own_cause():
    # JJ: "I saw that you were showing me this frame, but you didn't speak. Why?" Nothing had
    # recorded what opened it; the server stamps `canvas_opened` with the cause each path names here (mizar on
    # 86c573a: nothing checked the argument). His tap goes through toggleCanvasFor and his Space through canvasByKey,
    # as on the page, so a wrong cause in either shows too (mizar on 5020d19).
    assert _trace("""
toggleCanvasFor("atlas"); closeCanvas(1);                                              // his button
canvasByKey(); closeCanvas(1.5);                                                       // his Space
event({kind: "point", lane: "atlas", selector: "f1", look: true}); closeCanvas(2);     // point --look
clipShow({lane: "atlas", show: "board"}); closeCanvas(3);                              // say --show
event({kind: "cue", lane: "atlas", marks: 1, arm: true}); autoCanvasOnClip({lane: "atlas"}); closeCanvas(4);
canvasShow({lane: "atlas", action: "open"});                                           // canvas open
trace.push(...opened);
""") == [["atlas", "tap"], ["atlas", "key"], ["atlas", "look"], ["atlas", "clip"], ["atlas", "clip_marks"], ["atlas", "agent"]]


@needs_node
def test_the_agents_verbs_open_and_close_only_the_lane_he_is_on():
    assert _trace("""
canvasShow({lane: "vega", action: "open"}); trace.push(open);
canvasShow({lane: "atlas", action: "open"}); trace.push(open);
canvasShow({lane: "vega", action: "close"}); trace.push(open);
canvasShow({lane: "atlas", action: "close"}); trace.push(open);
""") == [False, True, True, False]


@needs_node
def test_an_agents_close_closes_what_he_opened():
    assert _trace("""
openCanvas("atlas"); trace.push(open);                // his tap
autoCanvasOnClip({lane: "atlas"}); trace.push(open);  // a plain clip leaves it
canvasShow({lane: "atlas", action: "close"}); trace.push(open);
""") == [True, True, False]


# --- the hide verb, off his lane and under a lead ------------------------------------------------

def _state(live="atlas", liaisons=None):
    """The real CanvasState, never a stand-in: a stand-in lacks every field added after it was written, so a handler
    that starts reading one fails here for the fake, not for the code."""
    from command_bridge.canvas import server as canvas
    st = canvas.CanvasState("t")
    st.live = live
    st.liaisons = frozenset(liaisons or ())
    return st


def _show(monkeypatch, action, lane, live="atlas", liaisons=None):
    from command_bridge.canvas import server as canvas
    sent = []
    monkeypatch.setattr(canvas, "_publish", lambda st, ev, p: sent.append((ev, p)) or 1)
    monkeypatch.setattr(canvas, "state", lambda *a, **k: _state(live, liaisons))
    code, body = canvas.Handler.apply(None, "/show", {"lane": lane, "action": action})  # type: ignore[arg-type]
    return code, body, sent


@pytest.mark.parametrize("action", ["open", "close"])
def test_off_his_lane_the_verb_is_refused_with_a_remedy_and_nothing_goes_out(monkeypatch, action):
    code, body, sent = _show(monkeypatch, action, "vega")
    assert code == 409 and body["code"] == "off_lane" and body["live_lane"] == "atlas"
    assert "command-bridge" in body["remedy"]
    assert sent == []


def test_on_his_lane_the_hide_goes_out(monkeypatch):
    code, body, sent = _show(monkeypatch, "close", "atlas")
    assert code == 200 and body["delivered_to"] == 1
    assert sent == [("show", {"lane": "atlas", "action": "close", "at": pytest.approx(time.time(), abs=5)})]


def test_under_a_lead_a_worker_cannot_close_his_view_even_on_the_live_lane(monkeypatch):
    code, body, sent = _show(monkeypatch, "close", "worker", live="worker", liaisons={"magnus": {}})
    assert code == 409 and body["code"] == "liaison_mode" and sent == []
    code, _, sent = _show(monkeypatch, "close", "magnus", live="magnus", liaisons={"magnus": {}})
    assert code == 200 and len(sent) == 1


# --- closed since the say was sent: the look at acceptance and the marks leave it alone ---------------
# The look goes out when `/say` accepts, which can be seconds after the say was sent (the frame gate), and a
# `[point:]` cue later still, after synthesis. Both reach the page and the canvas at once, so the check is here.

def _closed_state(lane="atlas", at=None):
    st = _state(lane)
    st.closed_at = {lane: at} if at else {}
    st.lanes = {lane: {}}
    return st


def _published(monkeypatch):
    from command_bridge.canvas import server as canvas
    sent = []
    monkeypatch.setattr(canvas, "_publish", lambda st, ev, p: sent.append((ev, p)) or 1)
    return canvas, sent


def test_the_look_at_acceptance_does_not_reopen_what_was_closed_since_the_say_was_sent(monkeypatch):
    canvas, sent = _published(monkeypatch)
    canvas.look_for_clip("atlas", "board", _closed_state(at=101.0), said_at=100.0)  # type: ignore[arg-type]
    assert sent == []


def test_the_look_goes_out_for_a_say_sent_after_the_close_or_with_no_close(monkeypatch):
    canvas, sent = _published(monkeypatch)
    canvas.look_for_clip("atlas", "board", _closed_state(at=101.0), said_at=102.0)  # type: ignore[arg-type]
    canvas.look_for_clip("atlas", "board", _closed_state(), said_at=100.0)  # type: ignore[arg-type]
    assert [e for e, _ in sent] == ["look", "look"]


def test_a_close_on_another_lane_says_nothing_about_this_lanes_look(monkeypatch):
    canvas, sent = _published(monkeypatch)
    st = _closed_state()
    st.closed_at = {"vega": 101.0}
    canvas.look_for_clip("atlas", "board", st, said_at=100.0)  # type: ignore[arg-type]
    assert len(sent) == 1


def test_a_page_connecting_is_sent_the_lanes_last_camera_move_and_only_that(monkeypatch):
    # JJ, his phone's screen off: "You didn't focus the frame." A look sent to a dead stream
    # was never sent again. The real page is `scripts/wakelook.py`.
    canvas, sent = _published(monkeypatch)
    st = canvas.CanvasState("t")
    st.live = "atlas"
    assert canvas.last_look(st, "atlas") is None
    canvas.look_for_clip("atlas", "one", st)
    canvas._publish_look(st, "point", {"selector": "two", "look": True, "zoom": False, "lane": "atlas"})
    canvas._publish_look(st, "look", {"id": "elsewhere", "all": False, "lane": "vega"})
    ev, msg = canvas.last_look(st, "atlas")
    assert (ev, msg["selector"], msg["replay"]) == ("point", "two", True)
    assert sent[0][1]["at"] <= sent[1][1]["at"] == msg["at"]       # stamped on the server's clock, in order
    assert "replay" not in sent[1][1]                               # only the catch-up says it is one


def test_an_agents_close_is_on_the_servers_record(monkeypatch):
    canvas, _ = _published(monkeypatch)
    st = _closed_state()
    monkeypatch.setattr(canvas, "state", lambda *a, **k: st)
    canvas.Handler.apply(None, "/show", {"lane": "atlas", "action": "close"})  # type: ignore[arg-type]
    assert st.closed_at["atlas"] == pytest.approx(time.time(), abs=5)


def test_a_cue_for_a_say_sent_before_the_close_stays_off_his_page(monkeypatch):
    canvas, sent = _published(monkeypatch)
    st = _closed_state(at=101.0)
    code, body = canvas.Handler._cue(None, {"text": "see [point:#x]this", "seconds": 1, "said_at": 100.0},  # type: ignore[arg-type]
                                     "atlas", st)  # type: ignore[arg-type]
    assert code == 200 and body.get("closed_since") is True and sent == []


def test_his_tap_reaches_the_servers_record(view_client, monkeypatch):
    from command_bridge.canvas import server as canvas
    st = _closed_state()
    monkeypatch.setattr(canvas, "state", lambda *a, **k: st)

    async def go():
        c = await view_client()
        try:
            await c.post("/page/view?token=t", json={**BODY, "open": False, "frame": None, "closed": True})
            assert st.closed_at["atlas"] == pytest.approx(time.time(), abs=5)
            st.closed_at.clear()
            await c.post("/page/view?token=t", json={**BODY, "open": False, "frame": None, "seq": 9})
            assert st.closed_at == {}, "a page reporting closed is not him closing it"
        finally:
            await c.close()
    _run(go())


def test_say_hands_the_cue_when_it_was_sent(cli_view, monkeypatch):
    seen = {}

    def canvas(session, op, payload, lane=""):
        seen[op] = payload
        return {"ok": True}
    monkeypatch.setattr(cli_view, "_canvas", canvas)
    monkeypatch.setattr(cli_view, "_attach_canvas_check", lambda a, r: r)
    monkeypatch.setattr(cli_view, "_frame_refusal", lambda a, about=None, seen=None: None)
    monkeypatch.setattr(cli_view, "_request", lambda s, p, payload=None: (
        {"view": None} if p.startswith("/page/view") else {"delivered": True, "words": [{"word": "see", "start": 0, "end": 1}]}))
    t0 = time.time()
    cli_view.cmd_say(SimpleNamespace(session="s", text="see [point:#x]this", lane="atlas", show=None, timings=False))
    assert t0 <= seen["cue"]["said_at"] <= time.time()


# --- what "focused" means --------------------------------------------------------------------------

def _focused(rows, aim=None, port=(0, 0, 1000, 600), held=False):
    from command_bridge.canvas import page
    prog = "const VIEW_WHOLE = 0.6, VIEW_RIVAL = 0.5, VIEW_MIN_SHARE = 0.05;\n" + _fn(page.PAGE, "focusedFrameOf") + f"""
const rows = {json.dumps([{"id": r[0], "left": r[1], "top": r[2], "right": r[3], "bottom": r[4]} for r in rows])};
const port = {json.dumps(dict(zip(("left", "top", "right", "bottom"), port, strict=True)))};
process.stdout.write(JSON.stringify(focusedFrameOf(rows, port, {json.dumps(aim)}, {json.dumps(held)})));"""
    return _node(prog)


# AN AIM HIS HAND HAS NOT MOVED holds while any of the frame is on screen: a re-pack or a copy landing can put another
# frame at the centre while he keeps looking at the one he was brought to, so his "this frame" is read as the wrong
# one: a look at a very tall frame lands with only a sliver on screen.
@needs_node
@pytest.mark.parametrize("rows,aim,held,want,why", [
    ([("tall", 0, -9000, 1000, 280), ("copy", 400, 290, 1000, 2000)], "tall", True, "tall",
     "brought to it, the board moved under him: off the centre, but still most of what he sees"),
    ([("tall", 0, -9000, 1000, 280), ("copy", 400, 290, 1000, 2000)], "tall", False, "copy",
     "...but once his own hand moved the camera, the centre decides as before"),
    ([("tall", 0, -9000, 1000, 6), ("copy", 0, 10, 1000, 2000)], "tall", True, "copy",
     "a 1% sliver of it beside a frame that fills the view: not what he is looking at"),
    ([("tall", 0, -9000, 1000, -10), ("copy", 0, 0, 1000, 600)], "tall", True, "copy",
     "none of it on screen: the aim no longer holds"),
    ([("a", 0, 0, 1000, 600)], "gone", True, "a", "an aim at a frame no longer on the lane: the centre decides"),
    ([("tall", 2000, 0, 3000, 600)], "tall", True, None, "the board moved it all off screen, nothing else there: none"),
])
def test_an_aim_his_hand_has_not_moved_holds_while_any_of_it_is_on_screen(rows, aim, held, want, why):
    assert _focused(rows, aim, held=held) == want, why


def test_his_hand_on_the_camera_marks_the_aim_and_a_new_aim_starts_unmoved():
    from command_bridge.canvas import page
    hand = _fn(page.PAGE, "handCancelsLook")
    assert "aims[live].hand = true" in hand, "every wheel, pinch and drag runs handCancelsLook"
    assert "hand: false" in _fn(page.PAGE, "aimAt")
    assert "aimHeld()" in _fn(page.PAGE, "frameInView")


@needs_node
@pytest.mark.parametrize("rows,aim,want,why", [
    ([("a", 40, 40, 960, 560)], None, "a", "a look: one frame fills the view"),
    ([("a", 0, -2000, 1000, 3000)], None, "a", "a long document, width-fit: most of it is off screen"),
    ([("a", 2000, 0, 3000, 600)], None, None, "panned away: nothing on screen"),
    ([("a", 0, 0, 400, 600), ("b", 600, 0, 1000, 600)], None, None, "two frames, a gutter at the centre"),
    ([("a", 300, 100, 700, 500), ("b", 710, 100, 900, 500)], None, "a", "a neighbour less than half its area on screen"),
    # The verifier's picture: about equal shares (0.298 v 0.288), the neighbour mostly off the view.
    ([("a", 350, 0, 650, 600), ("b", 680, -800, 2000, 1400)], None, "a", "a neighbour cut off by the view is no rival"),
    ([("a", 350, 0, 650, 600), ("b", 680, 0, 980, 600)], None, None, "the same size, whole, beside it, found by hand: two frames"),
    ([("a", 350, 0, 650, 600), ("b", 680, 0, 980, 600)], "a", "a", "...which the camera was brought to: that one"),
    ([("a", 350, 150, 650, 450), ("b", 660, 150, 1000, 450), ("c", 0, 150, 340, 450)], None, None,
     "a zoom-out: frames of about one size"),
    ([("a", 350, 150, 650, 450), ("b", 660, 150, 1000, 450), ("c", 0, 150, 340, 450)], "a", "a",
     "the same picture, but the camera was framed on this one and has not moved since"),
    ([("a", 350, 150, 650, 450), ("b", 660, 150, 1000, 450)], "b", None, "aimed at a frame the camera has left: the centre decides"),
    ([("a", 495, 295, 505, 305)], None, None, "a speck at the centre of a far zoom-out is not something he can read"),
    ([("a", 495, 295, 505, 305)], "a", "a", "...though one he was framed on, at the capped zoom, is"),
    ([], None, None, "an empty lane"),
])
def test_focused_is_the_frame_at_the_centre_that_the_view_is_about(rows, aim, want, why):
    assert _focused(rows, aim) == want, why


# --- which page speaks ------------------------------------------------------------------------------

def _rec(**k):
    return {"visible": True, "open": True, "lane": "atlas", "frame": "f", "at": 1000.0, "touched": 900.0, "since": 800.0, **k}


@pytest.mark.parametrize("views,want,why", [
    ({}, None, "no page"),
    ({"a": _rec()}, {"open": True, "lane": "atlas", "frame": "f"}, "one page, and only these three fields"),
    ({"a": _rec(open=False, frame=None)}, {"open": False, "lane": "atlas", "frame": None}, "closed is a fact, not a null"),
    ({"a": _rec(at=1000.0 - 75.1)}, None, "older than the stale limit"),
    ({"a": _rec(at=1000.0 - 74.9)}, {"open": True, "lane": "atlas", "frame": "f"}, "just inside it"),
    ({"a": _rec(visible=False)}, None, "a hidden tab shows him nothing"),
    ({"a": _rec(gone=True)}, None, "a page that said goodbye"),
    # Several pages: the answer says how many, why this one, and what any other one shows that differs, so a lead
    # reading "this frame" knows when his screens disagree.
    ({"a": _rec(frame="old", touched=800.0), "b": _rec(frame="new", touched=950.0)},
     {"open": True, "lane": "atlas", "frame": "new", "pages": 2, "chosen": "touched last",
      "others": [{"open": True, "lane": "atlas", "frame": "old"}]}, "the page he touched last"),
    ({"a": _rec(frame="old", touched=800.0), "b": _rec(frame="new", touched=950.0, visible=False)},
     {"open": True, "lane": "atlas", "frame": "old"}, "...unless he has hidden it"),
    ({"a": _rec(frame="old", touched=800.0), "b": _rec(frame="new", touched=950.0, at=900.0)},
     {"open": True, "lane": "atlas", "frame": "old"}, "...or it has gone stale"),
    ({"a": _rec(frame="older", touched=0, since=100.0, at=1000.0), "b": _rec(frame="newer", touched=0, since=200.0, at=990.0)},
     {"open": True, "lane": "atlas", "frame": "newer", "pages": 2, "chosen": "opened last",
      "others": [{"open": True, "lane": "atlas", "frame": "older"}]},
     "no touch on either: the one opened last, not the last to beat"),
    ({"laptop": _rec(frame="l", touched=900.0, since=100.0), "phone": _rec(frame="p", touched=0, since=950.0)},
     {"open": True, "lane": "atlas", "frame": "l", "pages": 2, "chosen": "touched last",
      "others": [{"open": True, "lane": "atlas", "frame": "p"}]}, "a page opening is no touch: the laptop stays the answer"),
    ({"a": _rec(touched=800.0), "b": _rec(touched=950.0), "c": _rec(touched=0, since=10.0)},
     {"open": True, "lane": "atlas", "frame": "f", "pages": 3, "chosen": "touched last", "others": []},
     "three pages all showing the same frame: nothing to disagree about"),
])
def test_the_page_he_is_on_answers(views, want, why):
    from command_bridge.server import page_view_now
    assert page_view_now(views, 1000.0) == want, why


def test_the_stale_limit_outlasts_two_heartbeats():
    # One lost report must not read as "no page", and a limit under the heartbeat would flicker null.
    import re

    from command_bridge import config
    beat = re.search(r"VIEW_HEARTBEAT_MS = (\d+)", INDEX)
    assert beat is not None
    assert config.PAGE_VIEW_STALE_S > 2 * int(beat.group(1)) / 1000


def test_a_read_only_page_never_reports():
    gate = INDEX[INDEX.index("var VIEW_REPORTS ="):]
    gate = gate[:gate.index(";")]
    for word in ("SPECTATE", "mock", "webdriver", "Headless"):
        assert word in gate


# --- the route ---------------------------------------------------------------------------------------

@pytest.fixture
def view_client(monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from command_bridge import server as srv
    st = srv.TunnelState("s", token="t")   # the real state, never a stand-in that lacks the next field read
    monkeypatch.setattr(srv, "_session_of", lambda request: st)
    monkeypatch.setattr(srv, "_check", lambda request, state: (request.query.get("token") == "t", "bad token"))
    app = web.Application()
    app.router.add_post("/page/view", srv.handle_page_view)
    app.router.add_get("/page/view", srv.handle_page_view)

    async def go():
        client = TestClient(TestServer(app))
        await client.start_server()
        return client
    return go


BODY = {"id": "p1", "load": "l1", "visible": True, "open": True, "lane": "atlas", "frame": "f"}


async def _get(c):
    return (await (await c.get("/page/view?token=t")).json())["view"]


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def test_the_route_is_token_gated_and_a_report_reads_back(view_client):
    async def go():
        c = await view_client()
        try:
            assert (await c.post("/page/view", json=BODY)).status == 403
            assert (await c.get("/page/view")).status == 403
            assert await _get(c) is None
            assert (await c.post("/page/view?token=t", json=BODY)).status == 200
            assert await _get(c) == {"open": True, "lane": "atlas", "frame": "f"}
        finally:
            await c.close()
    _run(go())


def test_goodbye_ends_it_but_only_from_the_load_that_said_it(view_client):
    async def go():
        c = await view_client()
        try:
            await c.post("/page/view?token=t", json=BODY)
            # A reload: the new load's report can arrive before the old load's goodbye.
            await c.post("/page/view?token=t", json={**BODY, "load": "l2", "frame": "g"})
            await c.post("/page/view?token=t", json={"id": "p1", "load": "l1", "gone": True})
            assert (await _get(c))["frame"] == "g"
            await c.post("/page/view?token=t", json={"id": "p1", "load": "l2", "gone": True})
            assert await _get(c) is None
        finally:
            await c.close()
    _run(go())


def test_a_reload_keeps_the_pages_place_in_line(view_client):
    # A pushed reload lands on every page: it is no sign that he moved to whichever reloaded last.
    async def go():
        import asyncio
        c = await view_client()
        try:
            await c.post("/page/view?token=t", json={**BODY, "id": "laptop", "frame": "l"})
            await c.post("/page/view?token=t", json={**BODY, "id": "phone", "frame": "p"})
            await asyncio.sleep(0.05)   # Windows' clock ticks every ~15 ms: a touch must read as later
            await c.post("/page/view?token=t", json={**BODY, "id": "laptop", "frame": "l", "touch": True})
            await c.post("/page/view?token=t", json={"id": "phone", "load": "l1", "gone": True})
            await c.post("/page/view?token=t", json={**BODY, "id": "phone", "load": "l2", "frame": "p"})
            assert (await _get(c))["frame"] == "l"
        finally:
            await c.close()
    _run(go())


def test_a_report_held_back_loses_to_a_newer_one(view_client):
    async def go():
        c = await view_client()
        try:
            await c.post("/page/view?token=t", json={**BODY, "seq": 5, "frame": "new"})
            r = await c.post("/page/view?token=t", json={**BODY, "seq": 4, "open": False, "frame": None})
            assert (await r.json())["at"] > 0, "his close's time still goes back"
            assert await _get(c) == {"open": True, "lane": "atlas", "frame": "new"}
            await c.post("/page/view?token=t", json={**BODY, "seq": 6, "frame": "newest"})
            assert (await _get(c))["frame"] == "newest"
        finally:
            await c.close()
    _run(go())


def test_a_page_opening_never_takes_the_answer_from_the_one_he_touched(view_client):
    async def go():
        c = await view_client()
        try:
            await c.post("/page/view?token=t", json={**BODY, "id": "laptop", "frame": "l", "touch": True})
            await c.post("/page/view?token=t", json={**BODY, "id": "phone", "open": False, "frame": None, "beat": True})
            assert (await _get(c))["frame"] == "l"
        finally:
            await c.close()
    _run(go())


@pytest.mark.parametrize("bad", [
    {"id": "", "visible": True}, {"id": "x" * 65}, {"id": "p", "lane": 3}, {"id": "p", "frame": "x" * 300}, [1],
])
def test_a_bad_report_is_refused_and_changes_nothing(view_client, bad):
    async def go():
        c = await view_client()
        try:
            r = await c.post("/page/view?token=t", json=bad)
            assert r.status == 400 and (await r.json())["code"] == "bad_request"
            assert await _get(c) is None
        finally:
            await c.close()
    _run(go())


def test_the_records_stay_bounded(view_client):
    async def go():
        c = await view_client()
        try:
            for i in range(20):
                await c.post("/page/view?token=t", json={**BODY, "id": f"p{i}"})
            from command_bridge import server as srv
            st = srv._session_of(None)  # type: ignore[arg-type]  # the fixture's stand-in takes no request
            assert len(st.page_views) <= 12
        finally:
            await c.close()
    _run(go())


# --- `say` and `watch` carry it ---------------------------------------------------------------------

VIEW = {"open": True, "lane": "atlas", "frame": "f"}


@pytest.fixture
def cli_view(monkeypatch):
    from command_bridge import cli

    def fake(session, path, payload=None):
        if path.startswith("/page/view"):
            return {"view": VIEW}
        if path.startswith("/say"):
            return {"delivered": True, "cursor": 1}
        return {}
    monkeypatch.setattr(cli, "_request", fake)
    return cli


def _say_args(text="hello", **k):
    return SimpleNamespace(session="s", text=text, lane="atlas", **k)


def test_a_say_result_carries_it(cli_view):
    assert cli_view.cmd_say(_say_args())["canvas_view"] == VIEW


def _say_show(cli, monkeypatch, view, spoke_body, lane="atlas"):
    monkeypatch.setattr(cli, "_show_frame", lambda a: {"ok": True, "id": "board", "lane": lane})
    monkeypatch.setattr(cli, "_frame_refusal", lambda a, about=None, seen=None: None)
    monkeypatch.setattr(cli, "_attach_canvas_check", lambda a, r: r)
    monkeypatch.setattr(cli, "_canvas_view", lambda s: dict(view) if view else None)
    monkeypatch.setattr(cli, "_request", lambda s, p, payload=None: spoke_body)
    return cli.cmd_say(SimpleNamespace(session="s", text="Look.", lane=lane, show="board"))


def test_an_accepted_say_show_never_names_the_frame_it_is_leaving(cli_view, monkeypatch):
    out = _say_show(cli_view, monkeypatch, {"open": True, "lane": "atlas", "frame": "old"}, {"delivered": True})
    assert out["canvas_view"] == {"open": True, "lane": "atlas", "frame": None, "on_its_way": "board"}


def test_once_landed_it_just_names_it(cli_view, monkeypatch):
    out = _say_show(cli_view, monkeypatch, {"open": True, "lane": "atlas", "frame": "board"}, {"delivered": True})
    assert out["canvas_view"] == {"open": True, "lane": "atlas", "frame": "board"}


def test_a_closed_canvas_says_so_with_the_frame_on_its_way(cli_view, monkeypatch):
    out = _say_show(cli_view, monkeypatch, {"open": False, "lane": "atlas", "frame": None}, {"queued": True, "async": True})
    assert out["canvas_view"] == {"open": False, "lane": "atlas", "frame": None, "on_its_way": "board"}


def test_held_off_his_lane_his_screen_stays_named_because_that_is_true(cli_view, monkeypatch):
    out = _say_show(cli_view, monkeypatch, {"open": True, "lane": "vega", "frame": "theirs"}, {"held_off_lane": True})
    assert out["canvas_view"] == {"open": True, "lane": "vega", "frame": "theirs"}


def test_a_refused_say_show_has_nothing_on_its_way(cli_view, monkeypatch):
    out = _say_show(cli_view, monkeypatch, {"open": True, "lane": "atlas", "frame": "old"},
                    {"error": "no", "code": "unread_turns"})
    assert out["canvas_view"] == {"open": True, "lane": "atlas", "frame": "old"}


def test_no_page_is_still_null_on_an_accepted_say_show(cli_view, monkeypatch):
    assert _say_show(cli_view, monkeypatch, None, {"delivered": True})["canvas_view"] is None


def test_a_refused_say_carries_it(cli_view):
    out = cli_view.cmd_say(_say_args(""))
    assert out["code"] == "empty" and out["canvas_view"] == VIEW


@pytest.mark.parametrize("args", [
    {"retired_timeout": 5}, {"idle": 0.001},
])
def test_a_refused_watch_carries_it(cli_view, args):
    out = cli_view.cmd_watch(SimpleNamespace(session="s", lane="atlas", since=0, **args))
    assert out["code"] and out["canvas_view"] == VIEW


def test_no_server_means_null_not_an_error(monkeypatch):
    from command_bridge import cli
    monkeypatch.setattr(cli, "read_runtime", lambda s: None)
    assert cli._canvas_view("s") is None


@pytest.mark.parametrize("reply", [{"error": "HTTP 404"}, {}, "nonsense", {"view": None}])
def test_an_older_server_or_a_bad_reply_means_null(monkeypatch, reply):
    from command_bridge import cli
    monkeypatch.setattr(cli, "_request", lambda *a, **k: reply)
    assert cli._canvas_view("s") is None


def test_a_request_that_raises_means_null(monkeypatch):
    from command_bridge import cli

    def boom(*a, **k):
        raise OSError("gone")
    monkeypatch.setattr(cli, "_request", boom)
    assert cli._canvas_view("s") is None


def test_it_stays_small():
    # Agents read these all day: one short object per result.
    assert len(json.dumps({"canvas_view": {"open": True, "lane": "magnus", "frame": "week-kanban"}})) < 80


# --- the contract ------------------------------------------------------------------------------------

def test_describe_documents_it_for_both_and_stops_promising_the_old_close():
    from command_bridge import cli
    cmds = cli.DESCRIBE["commands"]
    for verb in ("say", "watch"):
        text = cmds[verb]["returns"]["canvas_view"]
        for word in ("null", "open", "lane", "frame", "stale", "covered", "on_its_way"):
            assert word in text, (verb, word)
    blob = json.dumps(cmds["canvas"]) + json.dumps(cmds["say"])
    assert "next turn" not in blob, "his turn no longer closes anything"
    assert "off_lane" in cmds["canvas"]["notes"]


def test_status_reads_the_same_field():
    from command_bridge import server as srv
    assert "canvas_view" in srv._STATUS_VOLATILE


def test_the_view_time_source_is_the_servers_clock():
    from command_bridge.server import page_view_now
    assert page_view_now({"a": _rec(at=time.time())}, time.time()) == {"open": True, "lane": "atlas", "frame": "f"}
