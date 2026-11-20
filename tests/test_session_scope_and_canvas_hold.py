"""Two live fixes from the 2026-10-13 demo prep, both in the page.

1. The transcript is scoped to the server's SESSION. JJ, after a restart onto `serve --session demo`:
   *"The transcript panel is not filtered to the session. It's showing the previous session."* The
   server's `/history` was already per-session; the page replayed its per-browser localStorage log and
   kept it whenever `/history` came back empty — and the old rows' turn ids (the new session restarts
   at 0) made `addRow`'s dedup swallow the new session's turns.

2. What opens the canvas: an explicit show, never an edit. (This file also held the rule that a camera move
   stayed up until his next turn closed it, JJ's 2026-10-13 "until I give you that ruling". He retired it on
   2026-11-06, so those tests went with it: see tests/test_canvas_stays.py.)

The page's own functions are pulled out of `index.html` and run under node (skipped without node).
"""
import json
import pathlib
import shutil
import subprocess

import pytest

PAGE = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "index.html"
HTML = PAGE.read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _function_source(name: str) -> str:
    start = HTML.index(f"function {name}(")
    end = HTML.index("\n  }\n", start) + len("\n  }")
    return HTML[start:end]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=20, check=True)
    return json.loads(out.stdout)


# --- 1. transcript scoped to the session ---------------------------------------------------------

@needs_node
@pytest.mark.parametrize("saved,session,belongs", [
    ("demo", "demo", True),
    ("dev", "demo", False),     # the reported bug: the old session's rows on the new session
    (None, "demo", False),      # an older build never recorded a session: drop, /history rebuilds
    ("dev", None, True),        # a ready with no session (mock mode, older server) keeps the log
])
def test_a_saved_log_belongs_only_to_its_own_session(saved, session, belongs):
    src = _function_source("logBelongsTo")
    prog = src + f"\nprocess.stdout.write(JSON.stringify(logBelongsTo({json.dumps(saved)}, {json.dumps(session)})));"
    assert _node(prog) is belongs


def test_ready_adopts_the_session_before_history_rebuilds():
    ready = HTML[HTML.index('} else if (msg.type === "ready") {'):]
    assert ready.index("adoptLogSession(msg.session)") < ready.index("loadHistory()")
    adopt = _function_source("adoptLogSession")
    assert "logBelongsTo(saved, session)" in adopt and 'querySelectorAll(".row")' in adopt


def test_an_empty_history_still_clears_the_saved_rows():
    load = _function_source("loadHistory")
    assert "!rows.length" not in load   # empty used to return early and keep another session's rows
    # The non-array guard returns (after stamping the diag, 2026-11-12) before the log is cleared.
    assert load.index("if (!Array.isArray(rows))") < load.index('querySelectorAll(".row")')


# --- 2. what counts as a camera move, and what opens the canvas -----------------------------------
# The rules that closed it on a clip's end and on his next turn are gone (JJ, 2026-11-06): that the canvas
# stays through both is tests/test_canvas_stays.py and scripts/canvasstays.py on the real page.

_SIM = r"""
let liveLane = "atlas", defaultLane = "atlas", open = false;
const canvasLook = {};
const document = { body: { classList: { contains: () => open } } };
function openCanvas() { open = true; }
function closeCanvas() { open = false; }
""" + "\n".join(_function_source(n) for n in (
    "canvasEventIsLook", "autoCanvasOnClip", "canvasShow"))


def _run(steps: str):
    return _node(_SIM + "\n" + steps + "\nprocess.stdout.write(JSON.stringify(trace));")


@needs_node
def test_canvas_event_is_look_only_for_an_explicit_camera_move():
    prog = _SIM + """
process.stdout.write(JSON.stringify([
  canvasEventIsLook({kind: "point", selector: "#f1", look: true}),
  canvasEventIsLook({kind: "look", id: "f1"}),
  canvasEventIsLook({kind: "point", selector: "#f1", look: false}),
  canvasEventIsLook({kind: "point", selector: "", look: true}),
  canvasEventIsLook({kind: "frame", id: "f1"}),
]));"""
    assert _node(prog) == [True, True, False, False, False]


@needs_node
def test_a_plain_edit_never_opens_the_canvas_for_a_clip():
    # JJ, 2026-10-13: "whenever Phoenix speaks, its canvas opens, and there's nothing recent it
    # should show me". Only an explicit look (or `canvas open`) opens it now. An edit sets no flag.
    trace = _run("""
const trace = [];
autoCanvasOnClip({lane: "atlas"}); trace.push(open);
""")
    assert trace == [False]


@needs_node
def test_canvas_open_stays_until_canvas_close_and_only_on_the_live_lane():
    trace = _run("""
const trace = [];
canvasShow({lane: "vega", action: "open"}); trace.push(open);    // not his lane: ignored, no switch
canvasShow({lane: "atlas", action: "open"}); trace.push(open);
canvasLook.atlas = true;                                         // a look + clip on top of it
autoCanvasOnClip({lane: "atlas"}); trace.push(open);
canvasShow({lane: "atlas", action: "close"}); trace.push(open);
""")
    assert trace == [False, True, True, False]


# --- 3. an explicit show opens the canvas by itself (JJ, 2026-10-15) ------------------------------
# "whenever you say something, you want to show something, you need to open the canvas and focus
# whatever you wanted to see. And I would like to make sure that that is part of the tooling so you
# don't have to remember to do it." Live miss: `canvas close`, `point week-kanban --look`, `say --now`
# — and the canvas never opened.

_SHOW_SIM = _SIM + "\n" + _function_source("canvasShowsFrame") + "\n" + \
    _function_source("canvasEventOpensNow") + "\n" + _function_source("autoCanvasOnLook") + r"""
function event(d) {   // the shipped listener's order, minus the replay guard
  if (canvasShowsFrame(d)) canvasLook[d.lane] = true;
  if (canvasEventOpensNow(d)) autoCanvasOnLook(d.lane);
}
"""


def _show(steps: str):
    return _node(_SHOW_SIM + "\nconst trace = [];\n" + steps + "\nprocess.stdout.write(JSON.stringify(trace));")


@needs_node
def test_point_look_opens_the_canvas_with_no_say_at_all():
    assert _show("""
event({kind: "point", lane: "atlas", selector: "week-kanban", look: true}); trace.push(open);
""") == [True]


@needs_node
def test_a_look_from_say_show_opens_it_and_a_now_clip_keeps_it():
    assert _show("""
event({kind: "look", lane: "atlas", id: "week-kanban"}); trace.push(open);
autoCanvasOnClip({lane: "atlas"}); trace.push(open);   // the --now clip
""") == [True, True]


@needs_node
def test_a_say_with_point_marks_opens_it_live_and_its_held_clip_opens_it_later():
    assert _show("""
event({kind: "cue", lane: "atlas", marks: 2, arm: false}); trace.push(open);
open = false;
event({kind: "cue", lane: "atlas", marks: 1, arm: true}); trace.push(open);    // armed: not yet
autoCanvasOnClip({lane: "atlas"}); trace.push(open);                         // its clip plays: now
""") == [True, False, True]


@needs_node
def test_another_lanes_show_a_plain_point_and_an_edit_never_open_it():
    assert _show("""
event({kind: "point", lane: "vega", selector: "f1", look: true}); trace.push(open);   // never switches
event({kind: "point", lane: "atlas", selector: "f1", look: false}); trace.push(open);
event({kind: "frame", lane: "atlas", id: "f1"}); trace.push(open);
event({kind: "cue", lane: "atlas", marks: 0, arm: false}); trace.push(open);
""") == [False, False, False, False]


def test_the_shipped_listener_opens_on_an_explicit_show_and_cue_carries_its_marks():
    listener = HTML[HTML.index('window.addEventListener("cb-canvas-event"'):]
    listener = listener[:listener.index("});")]
    # Each open names its cause since the canvas-open stamps (test_canvas_open_cause.py), so the calls are matched up to
    # their cause: what this pins is that the agent (`true`) opened it, on the event's own lane.
    assert "canvasShowsFrame(d)" in listener and "autoCanvasOnLook(d.lane, " in listener
    assert 'openCanvas(lane, true, why || "look")' in _function_source("autoCanvasOnLook")
    assert 'tell("cue", { lane: d.lane, marks: (d.marks || []).length, arm: Boolean(d.arm) })' in HTML


def _canvas_fn(name: str) -> str:
    from command_bridge.canvas import page
    src = page.PAGE
    start = src.index(f"function {name}(")
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


@needs_node
@pytest.mark.parametrize("target,by_agent,lands_on", [
    ("outline", True, ["zoom:outline"]),   # liaison's `point outline --look`, then the canvas opens
    ("outline", False, ["zoom:outline"]),
    (None, False, ["auto:link-1"]),        # HIS button, nothing pointed at: the latest edit, as before
    (None, True, []),                      # an agent's open with no target: never an old frame
])
def test_opening_the_canvas_lands_on_the_explicit_target_not_the_latest_edit(target, by_agent, lands_on):
    # 2026-10-13, liaison mode: "your update to the Lyra frame stole the camera away from the outline";
    # and "you were showing me an old frame".
    prog = """
let live = "magnus", pendingFocus = null, openByAgent = """ + ("true" if by_agent else "false") + """;
const calls = [];
function layout() {}
function latestCardId() { return "link-1"; }
function autoFocus(id) { calls.push("auto:" + id); }
function zoomTo(el) { calls.push("zoom:" + el.id); }
let explicitTarget = %s;
%s
focusLatestOnOpen();
process.stdout.write(JSON.stringify(calls));""" % (
        "null" if target is None
        else '{lane: "magnus", el: {id: "%s", isConnected: true}, margin: 24}' % target,
        _canvas_fn("focusLatestOnOpen"))
    assert _node(prog) == lands_on


def test_explicit_moves_are_remembered_and_an_edit_never_clears_them():
    from command_bridge.canvas import page
    src = page.PAGE
    calls = src.count("rememberExplicit(el, ") - src.count("function rememberExplicit(")
    assert calls == 3   # lookAt (point --look and look), cue --look, a click on a link to another frame
    frame = src[src.index('es.addEventListener("frame"'):src.index('es.addEventListener("relayout"')]
    assert "explicitTarget" not in frame   # edits never move the camera (JJ, 2026-10-22)


def test_pointing_at_a_frame_outlines_it_and_never_recolours_its_insides():
    # JJ, 2026-10-13: "you're highlighting every word and every line inside of the frame".
    import re

    from command_bridge.canvas import page
    css = page.PAGE[:page.PAGE.index("</style>")]
    descendant = re.findall(r"\.pointed[^,{]*\s+(?:rect|polygon|circle|path|text|tspan)\b", css)
    assert descendant, "the descendant recolour rules moved — update this test"
    for sel in descendant:
        assert ":not([data-frame])" in sel, sel
    # ...and a frame id still resolves to the card itself, which carries data-frame.
    assert "el.dataset.frame = id;" in page.PAGE
    assert "if (card) return card;" in page.PAGE


def test_the_show_route_relays_open_and_close_and_rejects_anything_else(monkeypatch):
    from command_bridge.canvas import server as canvas
    assert canvas.Handler.OPS["show"] == "/show"
    sent = []
    monkeypatch.setattr(canvas, "publish", lambda ev, p: sent.append((ev, p)) or 1)
    monkeypatch.setattr(canvas.state(), "live", "magnus")   # off his lane is refused: test_canvas_stays.py
    code, body = canvas.Handler.apply(None, "/show", {"lane": "magnus", "action": "open"})  # type: ignore[arg-type]
    assert code == 200 and body["delivered_to"] == 1
    assert sent[0][0] == "show" and sent[0][1]["lane"] == "magnus" and sent[0][1]["action"] == "open"
    code, body = canvas.Handler.apply(None, "/show", {"lane": "magnus", "action": "toggle"})  # type: ignore[arg-type]
    assert code == 400 and body["code"] == "invalid_input"


def test_the_canvas_verb_is_in_describe():
    from command_bridge import cli
    assert "canvas" in cli.DESCRIBE["commands"]
    assert "action" in cli.DESCRIBE["commands"]["canvas"]["args"]


def test_agent_opens_tell_the_canvas_they_are_the_agents():
    # Matched with the cause each open now names (test_canvas_open_cause.py): `true` is the agent's open.
    assert 'openCanvas(lane, true, "clip_marks")' in _function_source("autoCanvasOnClip")
    assert 'openCanvas(lane, true, "agent")' in _function_source("canvasShow")
    assert "explicit: Boolean(byAgent)" in _function_source("openCanvas")


def test_the_point_event_carries_its_look_flag_to_the_page():
    assert 'tell("point", { lane: d.lane, selector: d.selector, look: Boolean(d.look || d.zoom),' in HTML
