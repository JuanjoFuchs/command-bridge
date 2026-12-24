"""The live frame's channel in the canvas page: data in, acts out, only through that frame's own iframe.

JJ: "Command Bridge only holds the ability to render a live frame and the communication channel
and protocol back through it". The page shows a live frame's folder in a sandboxed iframe (scripts, no same-origin),
posts it {type: "cb-live-data", data, version, viewport} on load and on every new version, and takes {type:
"cb-live-act"} and {type: "cb-live-size"} back ONLY from that iframe's window (vela 12:28: "an act from another window
is ignored"). The page's functions run under node (skipped without it); the real page is the isolated check.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANVAS = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = CANVAS.rindex("\n", 0, CANVAS.index(f"function {name}(")) + 1
    return CANVAS[start:CANVAS.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


_SIM = r"""
const winA = { name: "A" }, winB = { name: "B" }, stranger = { name: "X" };
const frames = [{ contentWindow: winA, dataset: { lane: "rigel", frame: "ant", version: "3" } },
                { contentWindow: winB, dataset: { lane: "magnus", frame: "tasks", version: "7" } }];
function withSession(u) { return u; }
"""


def _route(events_js: str, focus_js: str = "{ active: frames[0], now: () => 1000 }") -> list:
    """Each event through liveMessage. `focus`: what has the keyboard (document.activeElement, document.hasFocus())
    and the clock."""
    return _node(_SIM + _fn("liveMessage") + "\nconst focus = " + focus_js + ";\nconst evs = " + events_js
                 + ";\nprocess.stdout.write(JSON.stringify(evs.map(e => liveMessage(e, frames, 'tok', '', "
                   "{ active: focus.active, now: focus.now(), has: focus.has !== false }))));")


@needs_node
def test_an_act_from_a_live_frames_own_window_becomes_a_tap_on_that_frame():
    out = _route('[{ source: winB, data: { type: "cb-live-act", action: "filter", args: { active: "1" }, version: 7 } }]')
    assert out == [{"kind": "act", "url": "/live/tap?token=tok",
                    "body": {"lane": "magnus", "frame": "tasks", "action": "filter", "args": {"active": "1"},
                             "version": 7}}]


@needs_node
def test_an_act_from_any_other_window_is_ignored():
    # Another frame, this page itself, an anim frame: none is a live frame's own window.
    out = _route('[{ source: stranger, data: { type: "cb-live-act", action: "filter", args: {} } },'
                 ' { source: null, data: { type: "cb-live-act", action: "filter", args: {} } }]')
    assert out == [None, None]


@needs_node
def test_a_frame_cannot_act_as_another_frame():
    # The lane and frame come from the iframe the message came from, never from the message.
    out = _route('[{ source: winA, data: { type: "cb-live-act", action: "x", args: {}, lane: "magnus", frame: "tasks" } }]')
    assert out[0]["body"]["lane"] == "rigel" and out[0]["body"]["frame"] == "ant"


@needs_node
def test_a_malformed_act_is_dropped():
    out = _route('[{ source: winA, data: { type: "cb-live-act", action: "", args: {} } },'
                 ' { source: winA, data: { type: "cb-live-act", action: "x", args: "nope" } },'
                 ' { source: winA, data: { type: "cb-live-act", action: "x".repeat(81), args: {} } },'
                 ' { source: winA, data: "cb-live-act" }]')
    assert out == [None, None, None, None]


@needs_node
def test_a_size_from_its_own_window_resizes_it_within_bounds():
    out = _route('[{ source: winA, data: { type: "cb-live-size", width: 900, height: 600 } },'
                 ' { source: winA, data: { type: "cb-live-size", width: 99999, height: 1 } },'
                 ' { source: stranger, data: { type: "cb-live-size", width: 900, height: 600 } }]')
    assert out[0] == {"kind": "size", "width": 900, "height": 600}
    assert out[1]["kind"] == "size" and out[1]["width"] <= 4000 and out[1]["height"] >= 120
    assert out[2] is None


@needs_node
def test_left_and_right_from_a_live_frame_step_the_canvas_and_nothing_else_comes_through():
    # vela 12:43: with focus inside a live frame his Left/Right stopped stepping the canvas. Only those two come out:
    # a frame faking one can move the camera between frames, never mute him or switch his lane.
    out = _route('[{ source: winA, data: { type: "cb-live-key", key: "ArrowLeft" } },'
                 ' { source: winA, data: { type: "cb-live-key", key: "m" } },'
                 ' { source: winA, data: { type: "cb-live-key", key: " " } },'
                 ' { source: stranger, data: { type: "cb-live-key", key: "ArrowRight" } }]',
                 "{ active: frames[0], now: (() => { let t = 0; return () => (t += 1000); })() }")
    assert out == [{"kind": "step", "dir": -1}, None, None, None]


@needs_node
def test_a_key_counts_only_while_that_frame_has_the_keyboard():
    # mizar on bef8eae (vela 13:06): a frame acting on its own could post keys with none pressed. Only the frame he is
    # in (document.activeElement) can.
    out = _route('[{ source: winA, data: { type: "cb-live-key", key: "ArrowRight" } }]',
                 "{ active: frames[1], now: () => 1000 }")
    assert out == [None]
    out = _route('[{ source: winA, data: { type: "cb-live-key", key: "ArrowRight" } }]',
                 "{ active: null, now: () => 1000 }")
    assert out == [None]


@needs_node
def test_a_key_does_not_count_once_the_canvas_window_has_lost_the_keyboard():
    # mizar 13:21: activeElement stays on the iframe after he clicks the UI frame or another app, so a frame he once
    # clicked could still step his camera. The canvas document must have the focus too.
    out = _route('[{ source: winA, data: { type: "cb-live-key", key: "ArrowRight" } }]',
                 "{ active: frames[0], has: false, now: () => 1000 }")
    assert out == [None]


def test_the_listener_passes_the_documents_focus():
    start = CANVAS.index("const r = liveMessage(e, ")
    call = CANVAS[start:CANVAS.index(");", start)]
    assert "document.hasFocus()" in call and "document.activeElement" in call


@needs_node
def test_keys_faster_than_a_hand_are_dropped():
    # Posting every 100 ms would walk his camera through the lane: one step per human press at most.
    out = _route('[1, 2, 3].map(() => ({ source: winA, data: { type: "cb-live-key", key: "ArrowRight" } }))',
                 "{ active: frames[0], now: (() => { const ts = [1000, 1100, 1400]; let i = 0; return () => ts[i++]; })() }")
    assert out == [{"kind": "step", "dir": 1}, None, {"kind": "step", "dir": 1}]


def test_the_page_steps_on_a_forwarded_key():
    start = CANVAS.index("const r = liveMessage(e, ")
    listener = CANVAS[start:CANVAS.index("\n  });", start)]
    assert 'r.kind === "step"' in listener and "stepFrame(r.dir)" in listener


@needs_node
def test_a_size_can_carry_the_frames_smallest_font_for_the_legibility_floor():
    # vela 13:57: scale the grid down, never below the 10 px floor on his screen. The canvas cannot read text inside a
    # live frame's iframe, so the frame says its smallest font, clamped to sense.
    out = _route('[{ source: winA, data: { type: "cb-live-size", width: 900, height: 600, min_font: 14 } },'
                 ' { source: winA, data: { type: "cb-live-size", width: 900, height: 600, min_font: 0.5 } },'
                 ' { source: winA, data: { type: "cb-live-size", width: 900, height: 600 } }]')
    assert out[0]["min_font"] == 14 and out[1]["min_font"] == 6 and out[2].get("min_font") is None


def test_the_legibility_measure_reads_a_live_frames_reported_font():
    start = CANVAS.index("function minFontPx(")
    fn = CANVAS[start:CANVAS.index("\n  }\n", start)]
    assert "iframe.live" in fn and "dataset.minFont" in fn
    listener = CANVAS[CANVAS.index("const r = liveMessage(e, "):]
    listener = listener[:listener.index("\n  });")]
    assert "frame.dataset.minFont" in listener


def test_the_iframe_is_sandboxed_to_scripts_and_never_same_origin():
    start = CANVAS.index('msg.kind === "live"')
    block = CANVAS[start:CANVAS.index("} else {", start)]
    assert 'setAttribute("sandbox", "allow-scripts")' in block and "allow-same-origin" not in block
    assert "camera 'none'; microphone 'none'" in block


def test_a_new_version_reuses_the_iframe_and_only_a_new_page_reloads_it():
    start = CANVAS.index('msg.kind === "live"')
    block = CANVAS[start:CANVAS.index("} else {", start)]
    assert "frame.dataset.src !== src" in block and "liveSend(" in block


def test_the_page_listens_for_the_channel_once():
    assert CANVAS.count("liveMessage(e, ") == 1


_RESEND = r"""
let rect = { width: 0, height: 0 };
const view = { getBoundingClientRect: () => rect };
const sent = [];
const mk = (name) => ({ _live: { data: {}, version: 1 }, dataset: {},
                        contentWindow: { postMessage: (m) => sent.push([name, m.viewport]) } });
const fa = mk("a"), fb = mk("b"), plain = { dataset: {}, contentWindow: { postMessage: () => sent.push(["plain"]) } };
const document = { querySelectorAll: () => [fa, fb, plain] };
"""


@needs_node
def test_a_live_frame_loaded_while_the_canvas_was_hidden_hears_the_real_viewport_when_it_opens():
    """A frame that loads with the canvas hidden is told 0x0; told nothing more, it keeps its declared size and draws
    at a fifth on a phone. Opening the canvas (the #view ResizeObserver) resends the real viewport."""
    out = _node(_RESEND + _fn("liveSend") + "\n" + _fn("liveResend") + r"""
liveSend(fa); liveSend(fb);                        // loaded hidden: told 0x0
rect = { width: 412, height: 820 }; liveResend();  // the canvas opens
const opened = sent.slice(2);
liveResend();                                      // nothing changed: no second resend
const again = sent.length - 2 - opened.length;
rect = { width: 1280, height: 860 }; liveResend(); // the viewport changes
process.stdout.write(JSON.stringify({ first: sent.slice(0, 2), opened, again, changed: sent.slice(-2) }));
""")
    assert out["first"] == [["a", {"width": 0, "height": 0}], ["b", {"width": 0, "height": 0}]]
    assert out["opened"] == [["a", {"width": 412, "height": 820}], ["b", {"width": 412, "height": 820}]], \
        "each live frame hears the real viewport; a frame with no channel is left alone"
    assert out["again"] == 0, "the same viewport is not sent twice"
    assert out["changed"] == [["a", {"width": 1280, "height": 860}], ["b", {"width": 1280, "height": 860}]]


def test_opening_the_canvas_resends_the_viewport_to_live_frames():
    start = CANVAS.index("new ResizeObserver(() => {\n    if (!portReady()) repackUnseen();")
    assert "liveResend()" in CANVAS[start:CANVAS.index("}).observe(view);", start)], \
        "the #view observer (canvas shown or resized) must resend the viewport to live frames"
