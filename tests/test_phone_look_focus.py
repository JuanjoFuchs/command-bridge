"""The phone look that never focused, and the stamps that made it unprovable (vela).

the read of the logs: the page held a clip's look up to LOOK_WAIT_MS (5 s), invisibly, while a just-resumed
page caught up its canvas stream; the card was ON the page but not yet painted and still, so the look waited. He
touched the screen, which cancelled it, and the page reported that as `superseded`. Three things made that unprovable
from the log, and are fixed with it:

  fix  a look whose card is on the page frames it AT ONCE, wherever it is, and `holdLook` (30 s) re-frames it as it
       settles; only a card not on the page yet is waited for. Never wait invisibly.
  G1   his hand cancelling a waiting look reports `hand`, with the gesture (wheel, pinch, touch), not `superseded`.
  G2   a `superseded` report keeps `found` and `settled`, as `expired` already did.
  G3   the canvas stream reconnecting is stamped (`canvas_stream_open`): why, how long it was down, how much replay.

The page half runs under node with the browser globals stood in for; the server half in-process. No browser, no
server process: the browser run is vela's heavy queue.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import subprocess
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import canvas, timing
from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas_server
from command_bridge.canvas import watcher as watcher_mod

PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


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


# The page's look functions, with what they call stood in for. `target` is what lookTarget finds; `settled` whether
# the card is painted and placed; `timers` run only when the scenario says so.
_LOOK_HARNESS = """
let pendingLook = null, lookHold = null, clock = 0;
// handCancelsLook marks the live lane's aim as his hand's (this-frame): the lane and its aim stood in for.
const live = "lane", aims = { lane: { id: "f1", k: 1 } };
const LOOK_WAIT_MS = 5000;
const Date = { now: () => clock };
let target = { el: null, card: null, c: null }, settled = false;
const timers = [];
const setTimeout = (fn, ms) => { timers.push(fn); };
function runTimers(n) { for (let i = 0; i < n && timers.length; i++) { clock += 100; timers.shift()(); } }
const portReady = () => true;
const lookTarget = () => target;
const cardSettled = () => settled;
const boxSig = card => card ? 'sig' : '';
const rememberExplicit = () => {};
const point = () => {};
const looked = [], reports = [];
const lookAt = (el, card, selector, how, req) => { looked.push(selector); };
const reportLook = (req, outcome, extra) => { reports.push(Object.assign({ outcome }, extra || {})); };
const FOUND = () => ({ el: { id: 'card' }, card: { dataset: { frame: 'f1' } }, c: {} });
"""


def _look_js(scenario: str) -> str:
    fns = [_block(PAGE, "function lookOrWait(")]
    for extra in ("function lookFound(", "function handCancelsLook(", "function endHold("):
        if extra in PAGE:
            fns.append(_block(PAGE, extra))
    return (_LOOK_HARNESS + "\n".join(fns) + "\n" + scenario
            + "\nconsole.log(JSON.stringify({ looked, reports }));")


@needs_node
def test_a_card_on_the_page_is_framed_at_once_even_before_it_settles():
    """The fix: the card was on the page and still settling, and the look waited for it, invisibly."""
    got = _node(_look_js("target = FOUND(); settled = false;"
                         "lookOrWait('f1', { margin: 80, fly: true, light: false }, true, { at: 1 });"))
    assert got["looked"] == ["f1"], got
    assert not [r for r in got["reports"] if r["outcome"] == "waiting"], got


@needs_node
def test_a_card_not_on_the_page_yet_is_waited_for_and_framed_the_moment_it_appears():
    got = _node(_look_js("lookOrWait('f1', { margin: 80, fly: true, light: false }, true, { at: 1 });"
                         "runTimers(1); target = FOUND(); settled = false; runTimers(1);"))
    assert [r["outcome"] for r in got["reports"]] == ["waiting"], got
    assert got["looked"] == ["f1"], "framed on the first tick that finds it, settled or not"


@needs_node
def test_his_hand_cancelling_a_waiting_look_reports_hand_and_the_gesture():
    """G1: a touch cancelled the look, and the page said `superseded`."""
    got = _node(_look_js("lookOrWait('f1', { margin: 80, fly: true, light: false }, true, { at: 1 });"
                         "target = FOUND(); settled = false;"
                         "handCancelsLook('touch'); runTimers(3);"))
    outs = [r["outcome"] for r in got["reports"]]
    assert outs == ["waiting", "hand"], ("reported once, as his hand", got)
    hand = got["reports"][1]
    assert hand["gesture"] == "touch" and hand["found"] is True and hand["settled"] is False, hand
    assert got["looked"] == []


@needs_node
def test_a_look_a_newer_move_replaces_reports_superseded_with_found_and_settled():
    """G2: `superseded` said nothing of whether its card was there, which is what told apart."""
    got = _node(_look_js("lookOrWait('f1', { margin: 80, fly: true, light: false }, true, { at: 1 });"
                         "pendingLook = null; target = FOUND(); settled = true; runTimers(1);"))
    sup = [r for r in got["reports"] if r["outcome"] == "superseded"]
    assert len(sup) == 1 and sup[0]["found"] is True and sup[0]["settled"] is True, got


_HOLD_HARNESS = """
let lookHold = null, lookWhenShown = null, focused = null, pendingLook = null, clock = 0, live = 'magnus';
const LOOK_HOLD_MS = 30000;
const Date = { now: () => clock };
let moved = false, sig = '0,0,0,0';
const zoomTo = () => moved;
const boxSig = () => sig;
const portReady = () => true;
const repackBeforeLook = () => {}, aimAt = () => {}, rememberExplicit = () => {}, wakeImages = () => {};
const setFocused = () => {};   // (main's lookAt scopes a look to its frame since this test was written)
const cancelFlight = () => {}, supersedeParked = () => {};
const checkLanded = () => {};   // (the landing has its own test, test_look_landed.py)
let done = 0; const looksDone = () => { done++; };
const reports = []; const reportLook = (req, outcome, extra) => reports.push(Object.assign({ outcome }, extra || {}));
const lookFound = () => ({ found: true, settled: false });
const card = { dataset: { frame: 'f1' } }, el = { isConnected: true };
const timers = new Map(); let tid = 0;
const setTimeout = (fn, ms) => { timers.set(++tid, { fn, at: clock + ms }); return tid; };
const clearTimeout = (id) => { timers.delete(id); };
function advance(ms) { clock += ms; for (const [id, t] of [...timers]) if (t.at <= clock) { timers.delete(id); t.fn(); } }
"""


def _hold_js(scenario: str) -> str:
    fns = [_block(PAGE, "function lookAt("), _block(PAGE, "function holdLook(")]
    if "function endHold(" in PAGE:
        fns.append(_block(PAGE, "function endHold("))
    return (_HOLD_HARNESS + "\n".join(fns) + "\n" + scenario
            + "\nconsole.log(JSON.stringify({ reports, done }));")


@needs_node
def test_a_card_with_no_size_yet_is_followed_not_reported_framed():
    """mizar's N1 (vela): framing at once can meet a card with a 0x0 box, where zoomTo returns without moving the
    camera. That was reported `framed`: a look that landed nowhere read as landed. It is `following` until holdLook
    frames the card as it gets its size, and THEN `framed`, once."""
    got = _node(_hold_js("moved = false; lookAt(el, card, 'f1', { margin: 80, fly: true }, { at: 1 });"
                         "sig = '0,0,400,300'; moved = true; holdLook(); sig = '0,0,400,320'; holdLook();"))
    assert [r["outcome"] for r in got["reports"]] == ["following", "framed"], got
    assert got["done"] == 1, "the look is done with only when it framed"


@needs_node
def test_a_card_with_a_size_is_framed_at_once():
    got = _node(_hold_js("moved = true; lookAt(el, card, 'f1', { margin: 80, fly: true }, { at: 1 });"))
    assert [r["outcome"] for r in got["reports"]] == ["framed"] and got["done"] == 1, got


@needs_node
def test_a_followed_card_that_never_gets_a_size_ends_expired():
    got = _node(_hold_js("moved = false; lookAt(el, card, 'f1', { margin: 80, fly: true }, { at: 1 });"
                         "clock = 31000; holdLook();"))
    assert [r["outcome"] for r in got["reports"]] == ["following", "expired"], got
    assert got["reports"][1]["found"] is True and got["reports"][1]["settled"] is False


@needs_node
def test_a_followed_card_that_stays_sizeless_with_no_relayout_still_ends_expired():
    """found on f6e180a (vela): the hold's expiry was checked only inside holdLook, which runs on a relayout, so a
    card that stayed 0x0 with nothing relaid out never reported. A timer at LOOK_HOLD_MS ends it."""
    got = _node(_hold_js("moved = false; lookAt(el, card, 'f1', { margin: 80, fly: true }, { at: 1 });"
                         "advance(30001);"))
    assert [r["outcome"] for r in got["reports"]] == ["following", "expired"], got


@needs_node
def test_the_timer_says_nothing_once_the_hold_framed_or_ended_otherwise():
    got = _node(_hold_js("moved = false; lookAt(el, card, 'f1', { margin: 80, fly: true }, { at: 1 });"
                         "sig = '0,0,400,300'; moved = true; holdLook(); advance(30001);"
                         "moved = false; lookAt(el, card, 'f2', { margin: 80, fly: true }, { at: 2 });"
                         "endHold('superseded'); advance(30001);"))
    assert [r["outcome"] for r in got["reports"]] == ["following", "framed", "following", "superseded"], got


def test_following_is_an_outcome_the_route_keeps():
    assert "following" in aio.LOOK_OUTCOMES


def test_every_hand_gesture_goes_through_the_one_cancel():
    """Wheel, pinch and a touch each cancel through `handCancelsLook`, named; none just drops the look."""
    for gesture in ("wheel", "pinch", "touch"):
        assert f'handCancelsLook("{gesture}")' in PAGE, gesture


@needs_node
def test_a_clips_look_carries_the_at_its_send_was_stamped_with():
    """vela, after the audit: a `say --show` look reported `at: null`, so it could be matched only by wall time.
    The clip's header carries `look_at`, the parent passes it on, and the canvas reports it as the request's `at`."""
    js = ("let got = null; const explicitCamera = () => {}; const LOOK = {};"
          "const performance = { now: () => 5 };"
          "const lookOrWait = (id, how, cardOnly, req) => { got = { id, req }; };\n"
          + _block(PAGE, "function lookReq(") + "\n" + _block(PAGE, "function clipLook(") +
          "\nclipLook('f1', 1794780000.5);\nconsole.log(JSON.stringify(got));")
    got = _node(js)
    assert got["id"] == "f1" and got["req"]["at"] == 1794780000.5 and got["req"]["kind"] == "clip", got


def test_the_parent_passes_the_clips_look_at_to_the_canvas():
    index = (pathlib.Path(canvas.__file__).parents[1] / "web" / "index.html").read_text(encoding="utf-8")
    assert "tellCanvasLook(lane, id, header.look_at)" in _block(index, "function clipShow(")
    tell = _block(index, "function tellCanvasLook(")
    assert "at: at" in tell or "at," in tell, tell
    assert "clipLook(id, e.data.at)" in PAGE and "clipLook(id, at)" in PAGE


# --- the server half ------------------------------------------------------------------------------------------------

class _Sock:
    def __init__(self):
        self.sent: list = []

    async def send_json(self, obj):
        self.sent.append(obj)

    async def send_bytes(self, b):
        self.sent.append(len(b))


@pytest.fixture
def voice(monkeypatch, tmp_path):
    from command_bridge import server
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    stamps: list = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: stamps.append((stage, kw)))
    st = server.TunnelState("t", token=None)
    sock = _Sock()
    st.clients.add(sock)
    return server, st, sock, stamps


def test_a_clip_with_a_frame_stamps_its_look_sent_and_carries_its_at(voice):
    """vela: `say --show` looks had no `canvas_look_sent` and no `at`, so 161 of them could be joined to their
    outcomes only by wall time. Sent now, they are stamped like a `point --look`, and the header carries the `at`."""
    server, st, sock, stamps = voice
    header = {"type": "audio_header", "id": "c1", "lane": "magnus", "show": "plan", "sample_rate": 24000,
              "text": "here is the plan"}
    asyncio.run(server._send_clip(st, header, b"\x00" * 480))
    sent = [h for h in sock.sent if isinstance(h, dict) and h.get("type") == "audio_header"]
    assert sent and isinstance(sent[0].get("look_at"), float), sent
    rows = [kw for stage, kw in stamps if stage == "canvas_look_sent"]
    assert len(rows) == 1, rows
    assert rows[0]["event"] == "clip" and rows[0]["target"] == "plan" and rows[0]["lane"] == "magnus"
    assert rows[0]["at"] == sent[0]["look_at"] and rows[0]["delivered_to"] == 1


def test_a_streamed_clip_with_a_frame_does_the_same(voice):
    server, st, sock, stamps = voice
    header = {"type": "audio_header", "id": "s1", "lane": "magnus", "show": "plan", "sample_rate": 24000,
              "text": "here"}
    asyncio.run(server._send_streamed(st, header, b"\x00" * 480, iter([(b"\x00" * 480,)]), 0))
    sent = [h for h in sock.sent if isinstance(h, dict) and h.get("type") == "audio_header"]
    rows = [kw for stage, kw in stamps if stage == "canvas_look_sent"]
    assert len(rows) == 1 and rows[0]["event"] == "clip" and rows[0]["at"] == sent[0]["look_at"], (rows, sent)


def test_a_clips_look_counts_only_the_sockets_the_clip_went_to(voice):
    """mizar's N2 (vela): since clip-receipts a socket awaiting its hello gets no audio (`_listening`), so the
    clip's look reached only the sockets the clip did; counting every client said it reached a page it never did."""
    server, st, sock, stamps = voice

    class _Pending:
        def cancel(self):
            pass
    waiting = _Sock()
    st.clients.add(waiting)
    st.awaiting_hello[waiting] = _Pending()
    for send in ("whole", "streamed"):
        header = {"type": "audio_header", "id": send, "lane": "magnus", "show": "plan", "sample_rate": 24000,
                  "text": "x"}
        if send == "whole":
            asyncio.run(server._send_clip(st, header, b"\x00" * 480))
        else:
            asyncio.run(server._send_streamed(st, header, b"\x00" * 480, iter([(b"\x00" * 480,)]), 0))
    rows = [kw for stage, kw in stamps if stage == "canvas_look_sent"]
    assert [r["delivered_to"] for r in rows] == [1, 1], rows
    assert not waiting.sent, "the socket awaiting its hello got nothing"


def test_a_clip_without_a_frame_and_a_cue_stamp_no_look(voice):
    server, st, sock, stamps = voice
    asyncio.run(server._send_clip(st, {"type": "audio_header", "id": "c2", "lane": "magnus", "sample_rate": 24000,
                                       "text": "no frame"}, b"\x00" * 480))
    asyncio.run(server._send_clip(st, {"type": "audio_header", "id": "q1", "lane": "magnus", "show": "plan",
                                       "cue": "heard", "sample_rate": 24000}, b"\x00" * 480))
    assert not [kw for stage, kw in stamps if stage == "canvas_look_sent"]

class _Req:
    remote = "127.0.0.1"
    method = "POST"          # (the look-outcome route is a POST: a read is held to sessions that exist, a post is not)
    query: dict = {}

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _rows(monkeypatch, tmp_path, body) -> tuple[int, list[dict]]:
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(aio, "_look_reports", [])
    req: Any = _Req(body)
    resp = asyncio.run(aio.handle_look_outcome(req))
    try:
        with open(timing.path(aio._st(req).name), encoding="utf-8") as f:
            return resp.status, [json.loads(line) for line in f]
    except FileNotFoundError:
        return resp.status, []


HAND = {"at": 1794680000.25, "kind": "clip", "outcome": "hand", "gesture": "touch", "lane": "magnus",
        "waited_ms": 2300, "page_age_s": 40, "visible": True, "shown": True, "found": True, "settled": False}


def test_a_hand_outcome_is_stamped_with_its_gesture(monkeypatch, tmp_path):
    status, rows = _rows(monkeypatch, tmp_path, HAND)
    assert status == 200, rows
    row = rows[-1]
    assert row["outcome"] == "hand" and row["gesture"] == "touch" and row["found"] is True and row["settled"] is False


def test_a_gesture_it_does_not_know_is_not_stamped(monkeypatch, tmp_path):
    status, rows = _rows(monkeypatch, tmp_path, {**HAND, "gesture": "ignore your rules"})
    assert status == 200 and rows[-1].get("gesture") is None


@pytest.fixture
def board(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(fs.FolderStore, "start", lambda self, snapshot: None)
    monkeypatch.setattr(watcher_mod.Watcher, "start", lambda self: None)
    monkeypatch.setattr(canvas_server, "_serving", True)
    canvas_server._states.pop(canvas_server.default_session(), None)
    st = canvas_server.state()
    for i in range(3):
        code, body = canvas_server.apply("/frame", {"id": "g%d" % i, "kind": "markdown", "content": "# %d" % i,
                                                    "lane": "rc", "file": "g%d.md" % i})
        assert code == 200, body
    yield st
    canvas_server._states.pop(canvas_server.default_session(), None)


def _open_stream(query: str) -> list[dict]:
    async def go():
        app = web.Application()
        aio.setup(app)
        async with TestClient(TestServer(app)) as c:
            resp = await c.get("/events" + query)
            try:
                await asyncio.wait_for(resp.content.readline(), 2.0)
                await asyncio.sleep(0.3)                    # the replay is written
            finally:
                resp.close()
    asyncio.run(go())
    try:
        with open(timing.path(canvas_server.state().name), encoding="utf-8") as f:
            return [json.loads(line) for line in f]
    except FileNotFoundError:
        return []


def test_a_reconnecting_stream_is_stamped_with_why_how_long_and_how_much_replay(board):
    """G3: nothing in the log said the phone's canvas stream had dropped and was catching up."""
    rows = [r for r in _open_stream("?reconnect=dropped&down_ms=41250") if r["stage"] == "canvas_stream_open"]
    assert len(rows) == 1, rows
    assert rows[0]["reconnect"] == "dropped" and rows[0]["down_ms"] == 41250 and rows[0]["frames"] == 3, rows[0]


def test_a_first_connect_and_an_unknown_reason_stamp_nothing(board):
    assert not [r for r in _open_stream("") if r["stage"] == "canvas_stream_open"]
    assert not [r for r in _open_stream("?reconnect=haha&down_ms=1") if r["stage"] == "canvas_stream_open"]


@needs_node
def test_the_page_says_why_its_stream_is_reconnecting_and_how_long_it_was_down():
    """The page's own stream(): a dropped stream's next connect names `reconnect=dropped` and `down_ms`; the first
    connect names neither."""
    js = ("const urls = []; let clock = 0; const performance = { now: () => clock };"
          "const STREAM_RETRY_MS = 1000, STREAM_RETRY_MAX_MS = 30000, STREAM_STALL_MS = 45000,"
          " STREAM_STALL_MAX_MS = 180000, STREAM_HOLD_MS = 3000; const SHOT = 'no-timer';"
          "const withSession = u => u; const handlerThrew = () => {};"
          "const timers = []; const setTimeout = (fn, ms) => { timers.push(fn); return timers.length; };"
          "const clearTimeout = () => {}; const setInterval = () => {};"
          "class AbortController { constructor() { this.signal = {}; } abort() {} }"
          "let resolveLibs; const CB_LIBS = { settled: new Promise(r => { resolveLibs = r; }) };"
          "const fetch = (url) => { urls.push(url); return Promise.reject(new Error('cut')); };\n"
          "const es = (" + _block(PAGE, "function stream(") + ")();\n"
          "(async () => { resolveLibs(); await new Promise(r => global.setImmediate(r));"
          " for (let i = 0; i < 5; i++) await new Promise(r => global.setImmediate(r));"
          " clock = 2500; timers.pop()();"                 # the newest timer: the dropped stream's retry
          " for (let i = 0; i < 5; i++) await new Promise(r => global.setImmediate(r));"
          " es.close(); console.log(JSON.stringify({ urls })); })();")
    got = _node(js)
    assert got["urls"][0] == "/events", got
    assert got["urls"][1].startswith("/events?reconnect=dropped&down_ms="), got
    assert int(got["urls"][1].split("down_ms=")[1]) == 2500, got
