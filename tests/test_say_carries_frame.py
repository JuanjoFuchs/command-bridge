"""`say --show <frame>`: the frame a clip is about is stored WITH the clip, and is on screen before it plays.

JJ, twice in one afternoon — to phoenix: *"You didn't focus the frame, so I didn't
follow what you said"*; to magnus: *"You didn't focus the frame, so I didn't understand what you
were saying ... That issue has happened multiple times already. We need to address it."*

The cause: an agent on a lane he was not on said "on screen: X". `point --look` is refused off-lane (the
camera is the live lane's), the say was HELD, and when he switched back the clip replayed with no frame
opened. The old remedy on that refusal was "just say what you have", which is exactly what happened.

The fix, the dumb way: the clip's header carries `show` — stored in every hold, flushed with the clip —
and the page opens the canvas on that frame and looks BEFORE it starts the audio. Each held clip carries
its own frame (the lane-level held look of spec 017 has one slot, so two clips about two frames would
both have played over the last one).

Server half: handlers run in-process against a TunnelState with a fake page socket — NO SERVER IS
STARTED, so a live session on :8765 is untouched. Page half: the shipped `clipShow` run under node, the
shell's wait-before-play order read from its source, and the canvas page's `cb-look` message driven in a
real Chromium on an ephemeral port (skipped without node / Chromium).
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import subprocess
import threading
import types
from typing import Any

import pytest

from command_bridge import browser_low, cli, server
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

LIVE = "showlive"    # the lane he is talking to
BG = "showbg"        # the agent on another lane, saying "on screen"


class _Sock:
    """A connected page: records what it was sent, in order — headers and audio bytes alike."""

    def __init__(self):
        self.seq: list[tuple[str, Any]] = []

    async def send_json(self, payload):
        self.seq.append(("json", payload))

    async def send_bytes(self, data):
        self.seq.append(("bytes", len(data)))

    def clips(self) -> list[dict]:
        return [p for k, p in self.seq if k == "json" and p.get("type") == "audio_header"
                and str(p.get("id", "")).startswith("clip-")]


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self.remote = "127.0.0.1"
        self.headers = {}
        self.query = {}
        self.cookies = {}
        self._body = body

    async def json(self):
        return self._body


def _forget():
    st = canvas.state()
    for d in (st.lanes, st.look_held, st.point, st.shown, st.geometry, st.viewport):
        d.pop(LIVE, None)
        d.pop(BG, None)


@pytest.fixture(autouse=True)
def _clean():
    _forget()
    yield
    _forget()
    canvas.set_liaisons(None)
    canvas.set_live("main")


@pytest.fixture
def synth(monkeypatch):
    calls: list[str] = []

    def fake(text, voice=None, speed=None, pause=None):
        calls.append(text)
        return b"\x00\x00" * 400, 22050

    monkeypatch.setattr(server.tts, "synthesize", fake)
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    return calls


@pytest.fixture
def looks(monkeypatch):
    """Every canvas `look` event the server publishes (the lane-level camera move of spec 017)."""
    seen: list[dict] = []
    orig = canvas.publish

    def traced(event, payload, session=None):
        if event == "look":
            seen.append(dict(payload))
        return orig(event, payload, session)

    monkeypatch.setattr(canvas, "publish", traced)
    return seen


@pytest.fixture
def state(monkeypatch, tmp_path, synth):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState(canvas.default_session(), token=None)
    st.lanes = server.lanes_mod.LaneRegistry(LIVE)
    st.lanes.add(BG)
    st.lanes.switch(LIVE)
    st.channel_open = True
    st.cues_enabled = False
    st.consumed_cursor = -1
    canvas.set_live(LIVE)
    return st


@pytest.fixture
def sock(state):
    s = _Sock()
    state.clients.add(s)
    return s


def draw(lane: str, fid: str) -> None:
    canvas.apply("/frame", {"id": fid, "kind": "markdown", "content": "# %s" % fid, "lane": lane})


def say(state, text: str, lane: str, show: str | None = None) -> tuple[int, dict]:
    body: dict[str, Any] = {"text": text, "lane": lane}
    if show is not None:
        body["show"] = show
    resp: Any = asyncio.run(server.handle_say(_Req(state, body)))   # type: ignore[arg-type]
    return resp.status, json.loads(resp.text or "{}")


def switch(state, lane: str) -> None:
    asyncio.run(server._set_lane(state, lane, why="tap"))


# ---------------------------------------------------------------- the store: the frame rides the clip

def test_an_off_lane_say_stores_its_frame_with_the_held_clip(state, sock):
    draw(BG, "board")
    status, body = say(state, "on screen, the board", BG, show="board")

    assert status == 200, body
    assert body["held_off_lane"] is True
    held = state.lane_held[BG]
    assert [c["header"].get("show") for c in held] == ["board"]
    assert sock.clips() == [], "nothing plays while he is on another lane"


def test_switching_back_replays_the_clip_with_its_frame_ahead_of_the_audio(state, sock, looks):
    """The replay: the clip's header — carrying `show` — reaches the page BEFORE its audio bytes, so
    the page has the frame in hand before there is anything to play."""
    draw(BG, "board")
    say(state, "on screen, the board", BG, show="board")
    sock.seq.clear()

    switch(state, BG)

    clips = sock.clips()
    assert [c.get("show") for c in clips] == ["board"]
    assert clips[0]["held_off_lane"] is True
    i_header = next(i for i, (k, p) in enumerate(sock.seq) if k == "json" and p is clips[0])
    i_bytes = next(i for i, (k, _) in enumerate(sock.seq) if k == "bytes" and i > i_header)
    assert i_header < i_bytes
    # It is the CLIP's look now, not a lane-level one fired at the switch: nothing was parked for BG.
    assert [lk for lk in looks if lk.get("lane") == BG] == []
    assert BG not in canvas.state().look_held


def test_two_held_clips_each_carry_their_own_frame(state, sock):
    """The lane-level held look has ONE slot, so both clips used to play over the last frame."""
    draw(BG, "plan")
    draw(BG, "risks")
    say(state, "first, the plan", BG, show="plan")
    say(state, "then the risks", BG, show="risks")

    switch(state, BG)
    # One clip at a time (236ad91, vela): the second goes out on the first one's receipt.
    [first] = sock.clips()
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": first["id"]}), sock))

    assert [(c["text"], c.get("show")) for c in sock.clips()] == [
        ("first, the plan", "plan"), ("then the risks", "risks")]


def test_a_live_say_carries_its_frame_too(state, sock):
    draw(LIVE, "board")
    status, body = say(state, "here is the board", LIVE, show="board")
    assert status == 200, body
    assert [c.get("show") for c in sock.clips()] == ["board"]


def test_a_say_without_show_carries_no_frame(state, sock):
    say(state, "just talking", LIVE)
    assert "show" not in sock.clips()[0]


# ---------------------------------------------------------------- refusals

def test_an_unknown_frame_is_refused_before_anything_is_synthesized(state, sock, synth):
    status, body = say(state, "on screen, the board", BG, show="nope")

    assert status == 404
    assert body["code"] == "no_such_frame" and body["remedy"] and body["error"]
    assert body["spoke"] is False
    assert synth == [] and not state.lane_held.get(BG) and sock.clips() == []


def test_a_workers_say_is_refused_before_its_frame_is_even_looked_at(state, sock, synth):
    """Liaison mode (spec 037): a worker never speaks to him, so it cannot show him a frame either."""
    draw(BG, "board")
    state.liaisons = {LIVE: []}            # BG is a worker under the one liaison
    canvas.set_liaisons(state.liaisons)
    status, body = say(state, "on screen", BG, show="board")
    assert status == 409 and body["code"] == "liaison_mode"
    assert synth == [] and not state.lane_held.get(BG)
    # And the CLI's look for it is refused by the canvas the same way.
    code, body = canvas.apply("/look", {"id": "board", "lane": BG, "clip": True})
    assert code == 409 and body["code"] == "liaison_mode"


# ---------------------------------------------------------------- the canvas side of `--show`

def test_the_clip_look_validates_and_parks_nothing_for_the_lane():
    canvas.set_live(LIVE)
    draw(BG, "board")
    code, body = canvas.apply("/look", {"id": "board", "lane": BG, "clip": True})

    assert code == 200 and body["held"] is True and body["rides_clip"] is True
    assert BG not in canvas.state().look_held, "the clip carries it; a lane slot would fire at the switch"
    assert BG not in canvas.state().shown, "the say can still be refused; accepting it marks it shown"


def test_an_accepted_off_lane_say_marks_its_frame_shown(state, sock):
    draw(BG, "board")
    say(state, "on screen, the board", BG, show="board")
    assert canvas.state().shown[BG]["id"] == "board", "the next say's gate measures the shown frame"


def test_a_look_at_a_missing_frame_carries_a_code_and_remedy():
    canvas.set_live(LIVE)
    for lane in (LIVE, BG):
        code, body = canvas.apply("/look", {"id": "nope", "lane": lane, "clip": True})
        assert code == 404 and body["code"] == "no_such_frame" and body["remedy"], body


def test_an_off_lane_point_look_is_refused_with_say_show_as_the_remedy():
    canvas.set_live(LIVE)
    draw(BG, "board")
    code, body = canvas.apply("/point", {"selector": "board", "look": True, "lane": BG})

    assert code == 409 and body["code"] == "off_lane"
    assert body["remedy"].startswith(f"command-bridge say --lane {BG} --show board ")
    assert body["live_lane"] == LIVE


# ---------------------------------------------------------------- the CLI puts it on the /say

def test_cmd_say_sends_the_frame_with_the_say(monkeypatch):
    sent: list[tuple[str, Any]] = []

    def fake_request(session, path, payload=None):
        sent.append((path, payload))
        return {"running": True, "queued": True, "id": "clip-1"}

    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli, "_canvas", lambda s, op, p, lane="": {"held": True, "lane": lane})
    args = types.SimpleNamespace(session="t", text="on screen, the board", voice=None, now=False,
                                 lane=BG, timings=False, show="board", verify=False)
    cli.cmd_say(args)
    says = [p for path, p in sent if path == "/say"]
    assert says and says[0]["show"] == "board"


def test_cmd_say_stops_on_an_unknown_frame(monkeypatch):
    def fake_request(session, path, payload=None):
        # `canvas_view`, on every result, and the refusal's stamp: neither says anything
        if path not in ("/page/view", "/say/refused"):
            pytest.fail("refused before /say")
        return {"view": None}
    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli, "_canvas", lambda s, op, p, lane="": {
        "error": "no frame 'nope' on lane 'x'", "code": "no_such_frame", "remedy": "r"})
    args = types.SimpleNamespace(session="t", text="on screen", voice=None, now=False,
                                 lane=BG, timings=False, show="nope", verify=False)
    out = cli.cmd_say(args)
    assert out["code"] == "no_such_frame"


def test_describe_documents_the_flag_and_the_off_lane_code():
    d = cli.cmd_describe(types.SimpleNamespace(session="dev", human=False))
    show = d["commands"]["say"]["args"]["--show"]
    assert "STORED WITH THE CLIP" in show and "no_such_frame" in show
    assert "off_lane" in d["error_codes"] and "say --show" in d["error_codes"]["off_lane"]
    assert "say --show" in d["commands"]["point"]["args"]["--look"]


# ---------------------------------------------------------------- the page

ROOT = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web"
INDEX = (ROOT / "index.html").read_text(encoding="utf-8")
SHELL = (ROOT / "shell.html").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _fn(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


_SIM = r"""
let liveLane = "atlas", defaultLane = "atlas", open = false;
const posted = [], opened = [];
const sc = { contentWindow: { postMessage: (m) => posted.push(m) } };
const document = { body: { classList: { contains: () => open } }, getElementById: () => sc };
const location = { origin: "x" };
function openCanvas(lane) { opened.push(lane); open = true; }
function tellCanvasLead(ms) { leads.push(ms); }
let NATIVE = false;
const SHOW_LEAD_OPEN_MS = 900, SHOW_LEAD_MOVE_MS = 650;
const canvasLookedAt = {}, canvasLandsAt = {}, leads = [];
""" + "\n".join(_fn(INDEX, n) for n in ("clipShow", "tellCanvasLook"))


def _node(steps: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", _SIM + "\n" + steps], capture_output=True, text=True, encoding="utf-8",
                         timeout=20, check=True)
    return json.loads(out.stdout)


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_the_page_opens_the_canvas_on_the_clips_frame():
    r = _node("""
const lead = clipShow({lane: "atlas", show: "board", id: "c1"});
process.stdout.write(JSON.stringify({lead, opened, posted}));
""")
    assert r["opened"] == ["atlas"]
    assert r["posted"] == [{"type": "cb-look", "lane": "atlas", "id": "board"}]
    assert r["lead"] == 900, "a closed canvas needs time to open and fly before the first word"


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_no_lead_when_that_frame_is_already_on_screen_and_none_off_his_lane():
    r = _node("""
open = true; canvasLookedAt.atlas = "board";
const same = clipShow({lane: "atlas", show: "board"});
const other = clipShow({lane: "atlas", show: "risks"});
const elsewhere = clipShow({lane: "vega", show: "board"});
const none = clipShow({lane: "atlas"});
process.stdout.write(JSON.stringify({same, other, elsewhere, none, opened, n: posted.length}));
""")
    assert r == {"same": 0, "other": 650, "elsewhere": 0, "none": 0, "opened": [], "n": 2}


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_a_clip_starting_during_its_look_waits_out_the_rest_of_the_flight_and_does_not_restart_it():
    """The look goes out when the say is accepted and a fast clip can beat it to the speaker. Telling the
    canvas again would start the flight over, and playing at once would talk over a moving camera."""
    r = _node("""
open = true; canvasLookedAt.atlas = "board"; canvasLandsAt.atlas = Date.now() + 400;
const lead = clipShow({lane: "atlas", show: "board"});
process.stdout.write(JSON.stringify({lead, n: posted.length, leads}));
""")
    assert 300 < r["lead"] <= 400, r
    assert r["n"] == 0, "the flight must not start over"
    assert r["leads"] == [r["lead"]], "a cue arriving during the hold waits with the audio"


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_a_second_clip_about_a_frame_that_has_landed_waits_for_nothing():
    r = _node("""
open = true; canvasLookedAt.atlas = "board"; canvasLandsAt.atlas = Date.now() - 1;
const lead = clipShow({lane: "atlas", show: "board"});
process.stdout.write(JSON.stringify({lead, leads}));
""")
    assert r == {"lead": 0, "leads": []}


def _listener(src: str, event: str) -> str:
    start = src.index(f'window.addEventListener("{event}", (e) => {{')
    return src[start:src.index("\n  });\n", start) + len("\n  });")]


# The shipped `cb-canvas-event` listener, driven by the event the page gets for a `look`: a clip's wait
# hangs on what that listener records, and a test that sets the record by hand can't see it go missing.
_LOOK_SIM = r"""
const handlers = {};
const window = { addEventListener: (name, fn) => { handlers[name] = fn; } };
const canvasNews = {}, canvasLook = {};
let canvasReplayUntil = 0, playingLane = null;
""" + "\n".join(_fn(INDEX, n) for n in ("canvasEventIsLook", "canvasShowsFrame", "canvasEventOpensNow",
                                        "autoCanvasOnLook")) + "\n" + _listener(INDEX, "cb-canvas-event") + r"""
function look(id) { handlers["cb-canvas-event"]({ detail: { kind: "look", lane: "atlas", id } }); }
"""


def _node_look(steps: str):
    return _node(_LOOK_SIM + "\n" + steps)


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_a_look_event_on_an_open_canvas_makes_the_clip_wait_one_flight():
    """Deleting what the listener records brought the original bug back on a real page: open on another
    frame, 0% in view at the first word in 4 of 4, margin -521 ms (the verifier of c1865e2)."""
    r = _node_look("""
open = true;
look("board");
const lead = clipShow({lane: "atlas", show: "board"});
process.stdout.write(JSON.stringify({lead, n: posted.length, opened}));
""")
    assert 550 < r["lead"] <= 650, r
    assert r["n"] == 0, "the flight is under way: telling it again starts it over"
    assert r["opened"] == []


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_a_look_event_on_a_closed_canvas_opens_it_and_makes_the_clip_wait_the_longer_way():
    """Read before the look opens it: read after, a closed canvas passes for an open one, 250 ms short."""
    r = _node_look("""
look("board");
const lead = clipShow({lane: "atlas", show: "board"});
process.stdout.write(JSON.stringify({lead, opened}));
""")
    assert r["opened"] == ["atlas"]
    assert 800 < r["lead"] <= 900, r


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_a_clip_that_starts_a_flight_itself_leaves_the_next_clip_a_wait_for_the_rest_of_it():
    r = _node("""
open = true;
const first = clipShow({lane: "atlas", show: "board"});
const second = clipShow({lane: "atlas", show: "board"});
process.stdout.write(JSON.stringify({first, second, n: posted.length}));
""")
    assert r["first"] == 650
    assert 550 < r["second"] <= 650, r
    assert r["n"] == 1, "one flight, told once"


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_in_the_app_nothing_is_held_so_no_cue_is_told_to_wait():
    """The app plays the audio itself and the shell ignores the lead (`clip("start")`), so a hold told to
    the canvas would make the marks late against audio already playing."""
    r = _node("""
NATIVE = true;
const lead = clipShow({lane: "atlas", show: "board"});
process.stdout.write(JSON.stringify({lead, leads, n: posted.length}));
""")
    assert r["leads"] == [], "the audio is not being held"
    assert r["n"] == 1, "the frame still comes up"


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_a_look_still_waiting_for_its_card_makes_the_clip_wait_for_the_flight_it_has_not_started():
    """A hidden frame comes back with the look, and the camera can't start until its card is drawn and
    sized. The time since the look's arrival says nothing about that, the canvas does: at 30 ms synthesis
    the camera was still settling at the first word in 3 of 4 (the verifier of c1865e2)."""
    r = _node("""
open = true; canvasLookedAt.atlas = "board"; canvasLandsAt.atlas = Date.now() + 100;
sc.contentWindow.cbLookLeft = () => 800;
const lead = clipShow({lane: "atlas", show: "board"});
process.stdout.write(JSON.stringify({lead, n: posted.length}));
""")
    assert r == {"lead": 800, "n": 0}


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_a_canvas_that_has_not_had_the_look_yet_does_not_cut_the_wait_short():
    """The look reaches the shell and the canvas on two streams, so "nothing flying" can be early news."""
    r = _node("""
open = true; canvasLookedAt.atlas = "board"; canvasLandsAt.atlas = Date.now() + 500;
sc.contentWindow.cbLookLeft = () => 0;
const lead = clipShow({lane: "atlas", show: "board"});
process.stdout.write(JSON.stringify({lead}));
""")
    assert 400 < r["lead"] <= 500, r


def test_the_shell_waits_for_the_frame_before_it_plays_the_clip():
    drain = SHELL[SHELL.index("while (clipQueue.length && ctx) {"):]
    drain = drain[:drain.index("playingClipId = null;")]
    show, play = drain.index('ui("clipShow", header)'), drain.index("await playClip(header, buf)")
    assert show < drain.index("await new Promise((r) => setTimeout(r, lead))") < play
    assert "clipShow," in INDEX[INDEX.index("const hooks = {"):]


@pytest.fixture(scope="module")
def page_url():
    pytest.importorskip("playwright.sync_api")
    from aiohttp import web

    from command_bridge.canvas import aio
    loop = asyncio.new_event_loop()
    started = threading.Event()
    port: dict[str, int] = {}

    async def boot():
        app = web.Application()
        aio.setup(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)   # never :8765 — his live server
        await site.start()
        port["n"] = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()),
                         daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{port['n']}/canvas"
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


def test_a_cue_arriving_while_the_first_word_is_held_starts_when_the_word_does(page_url):
    """A mark's time is an offset into the audio. With the audio held for the camera, a highlight that
    starts on the cue's arrival lands that much ahead of its word."""
    from playwright.sync_api import sync_playwright

    canvas.set_live(LIVE)
    canvas.apply("/frame", {"id": "a", "kind": "html", "lane": LIVE,
                            "content": '<div id="mk" style="width:600px;height:400px;background:#cde">x</div>'})
    with sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.goto(page_url)
        page.wait_for_selector('[data-frame="a"]', timeout=20000)
        page.wait_for_timeout(1500)
        lit = "() => document.querySelectorAll('[data-cb-pointed]').length"
        page.evaluate("() => window.postMessage({type: 'cb-clip-lead', ms: 1500}, location.origin)")
        page.wait_for_timeout(100)
        canvas.apply("/cue", {"text": "[point:#mk]here", "words": [{"w": "here", "t": 0.0}], "lane": LIVE})
        page.wait_for_timeout(700)
        assert page.evaluate(lit) == 0, "the word is still being held"
        page.wait_for_timeout(1400)
        assert page.evaluate(lit) > 0, "the mark comes when the audio does"
        browser.close()


def test_a_cue_arriving_during_the_hold_replaces_the_one_already_running(page_url):
    """A second cue never leaves the pointer in two places, and that holds while the new one waits."""
    from playwright.sync_api import sync_playwright

    canvas.set_live(LIVE)
    canvas.apply("/frame", {"id": "two", "kind": "html", "lane": LIVE,
                            "content": '<div id="p1" style="width:300px;height:200px">x</div>'
                                       '<div id="p2" style="width:300px;height:200px">y</div>'})
    with sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.goto(page_url)
        page.wait_for_selector('[data-frame="two"]', timeout=20000)
        page.wait_for_timeout(1500)
        canvas.apply("/cue", {"text": "first [point:#p1]old", "lane": LIVE,
                              "words": [{"w": "first", "t": 0.0}, {"w": "old", "t": 0.7}]})
        page.wait_for_timeout(100)
        page.evaluate("() => window.postMessage({type: 'cb-clip-lead', ms: 1500}, location.origin)")
        page.wait_for_timeout(100)
        canvas.apply("/cue", {"text": "[point:#p2]new", "words": [{"w": "new", "t": 0.0}], "lane": LIVE})
        page.wait_for_timeout(1000)     # past when the old mark was due, inside the hold
        assert page.evaluate("() => document.querySelectorAll('#p1[data-cb-pointed]').length") == 0
        browser.close()


def test_the_canvas_page_frames_the_clips_frame_on_cb_look(page_url):
    """The canvas half, in a real browser: the parent's `cb-look` moves the camera onto that frame —
    `point <frame> --look`'s move — and a look for a lane the canvas is not on yet waits for it."""
    from playwright.sync_api import sync_playwright

    canvas.set_live(LIVE)
    for fid, (w, h) in {"a": (600, 400), "b": (900, 500), "c": (500, 700)}.items():
        canvas.apply("/frame", {"id": fid, "kind": "html", "lane": LIVE,
                                "content": f'<div style="width:{w}px;height:{h}px;background:#cde"></div>'})
    draw(BG, "far")
    with sync_playwright() as p:
        try:
            browser = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.goto(page_url)
        page.wait_for_function(
            "() => ['a','b','c'].every(id => { const c = document.querySelector(`[data-frame=\"${id}\"]`);"
            " return c && c.offsetWidth > 0; })", timeout=20000)
        page.wait_for_timeout(3000)   # past the boot landing window

        def centred_on(fid: str) -> bool:
            return page.evaluate("""(fid) => {
                const v = document.getElementById('view').getBoundingClientRect();
                const r = document.querySelector(`[data-frame="${fid}"]`).getBoundingClientRect();
                const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                return Math.abs(cx - (v.left + v.width / 2)) < 30 && Math.abs(cy - (v.top + v.height / 2)) < 30;
            }""", fid)

        post = "(m) => window.postMessage(m, location.origin)"
        for fid in ("c", "a"):
            page.evaluate(post, {"type": "cb-look", "lane": LIVE, "id": fid})
            page.wait_for_timeout(1500)
            assert centred_on(fid), f"cb-look {fid} did not frame it"

        # A held clip replayed on the switch-back: the look is posted before this page's own switch.
        page.evaluate(post, {"type": "cb-look", "lane": BG, "id": "far"})
        page.wait_for_timeout(200)
        canvas.set_live(BG)
        page.wait_for_timeout(1800)
        assert centred_on("far"), "a look for a lane not live yet must land once it is"
        browser.close()
