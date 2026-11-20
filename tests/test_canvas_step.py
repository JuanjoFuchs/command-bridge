"""Previous / next buttons and the Left / Right keys step the canvas through the lane's frames.

JJ, 2026-11-19 11:47:51-11:48:01 (via vela): "I would like some arrow buttons in the bottom right of the canvas,
to be able to navigate through the frames in ... a particular order, going next or previous, and the navigation
should use the camera animation that we have for whenever you focus. And when I moved from a big frame to a
small frame, just the buttons should take care of also zooming in or focusing that thing." · "those buttons
should be tied to the left-right arrows."

So a step is the agent's focus move (`lookOrWait` with `LOOK`: the glide, and the fit that zooms a small frame
in), in the lane's frame order (the order the packer lays them out, so the reading order on screen). The pure
pieces run under node (skipped without it); the real page is the isolated browser check in the commit.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
CANVAS = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(src: str, name: str) -> str:
    start = src.rindex("\n", 0, src.index(f"function {name}(")) + 1
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


# --- which frame a step goes to --------------------------------------------------------------------

def _target(ids, current, dir_) :
    return _node(_fn(CANVAS, "stepTargetOf")
                 + f"\nprocess.stdout.write(JSON.stringify(stepTargetOf({json.dumps(ids)}, "
                   f"{json.dumps(current)}, {dir_}) ?? null));")


@needs_node
def test_next_and_previous_are_the_neighbours_in_frame_order():
    assert _target(["a", "b", "c"], "b", 1) == "c"
    assert _target(["a", "b", "c"], "b", -1) == "a"


@needs_node
def test_past_either_end_there_is_nowhere_to_go():
    assert _target(["a", "b", "c"], "c", 1) is None
    assert _target(["a", "b", "c"], "a", -1) is None


@needs_node
def test_with_no_one_frame_in_view_next_starts_at_the_first_and_previous_at_the_last():
    # Zoomed out over the board, or panned onto nothing: a step lands on an end, never a guess at "nearest".
    assert _target(["a", "b", "c"], None, 1) == "a"
    assert _target(["a", "b", "c"], None, -1) == "c"
    assert _target(["a", "b", "c"], "gone", 1) == "a"


@needs_node
def test_no_frames_no_step():
    assert _target([], None, 1) is None


# --- which keys step --------------------------------------------------------------------------------

def _keys(events_js: str) -> list:
    return _node(_fn(CANVAS, "stepKeyOf") + "\nconst evs = " + events_js
                 + ";\nprocess.stdout.write(JSON.stringify(evs.map(stepKeyOf)));")


@needs_node
def test_left_and_right_step_back_and_forward():
    assert _keys('[{key: "ArrowLeft", target: {tagName: "DIV"}}, {key: "ArrowRight", target: {tagName: "DIV"}}]') == [
        -1, 1]


@needs_node
def test_other_keys_do_not_step():
    assert _keys('[{key: "ArrowUp"}, {key: "ArrowDown"}, {key: " "}, {key: "Tab"}, {key: "n"}]') == [0] * 5


@needs_node
def test_typing_a_modifier_or_a_held_key_does_not_step():
    # Left/Right move a caret in a field; Alt+Left is the browser's Back; a held key would fly past every frame.
    assert _keys('[{key: "ArrowLeft", target: {tagName: "INPUT"}}, {key: "ArrowRight", target: {tagName: "TEXTAREA"}},'
                 ' {key: "ArrowRight", target: {tagName: "SELECT"}}, {key: "ArrowLeft", target: {isContentEditable: true}},'
                 ' {key: "ArrowLeft", altKey: true}, {key: "ArrowRight", ctrlKey: true}, {key: "ArrowRight", metaKey: true},'
                 ' {key: "ArrowRight", shiftKey: true}, {key: "ArrowRight", repeat: true}]') == [0] * 9


# --- a step is the focus move ----------------------------------------------------------------------

_STEP = r"""
let live = "atlas", flightEnds = 0, pendingLook = null, stepTo = null, ready = true, inView = null;
const sequences = new Map();   // no lane sequence: the arrows walk creation order (test_lane_sequence covers one)
const performance = { now: () => 1000 };
const calls = [];
const el = (kind, w = 100) => ({ dataset: { kind }, offsetWidth: w, offsetHeight: w });
let cards = new Map([["a", { el: el("md") }], ["ink1", { el: el("ink") }], ["b", { el: el("svg") }],
                     ["unsized", { el: el("md", 0) }], ["c", { el: el("md") }]]);
let order = ["a", "ink1", "b", "unsized", "c"];
const LOOK = { margin: 80, fly: true, light: false };
function portReady() { return ready; }
function frameInView() { return inView; }
function explicitCamera() { calls.push("explicit"); }
function lookOrWait(sel, how, cardOnly, req) { calls.push(["look", sel, how === LOOK, cardOnly, req]); }
function paintSteps() {}
"""


def _step(js: str) -> list:
    fns = "\n".join(_fn(CANVAS, n) for n in ("stepTargetOf", "steppable", "stepFrom", "stepFrame"))
    return _node(_STEP + fns + "\n" + js + "\nprocess.stdout.write(JSON.stringify(calls));")


@needs_node
def test_a_step_is_the_agents_focus_glide_onto_the_next_frame():
    assert _step('inView = "a"; stepFrame(1);') == ["explicit", ["look", "b", True, True, None]]


@needs_node
def test_ink_and_frames_with_no_size_yet_are_stepped_over():
    assert _step('inView = "b"; stepFrame(-1); inView = "b"; stepFrame(1);') == [
        "explicit", ["look", "a", True, True, None], "explicit", ["look", "c", True, True, None]]


@needs_node
def test_a_background_frame_is_stepped_over():
    # magnus 2026-11-19 11:59 (via vela): skip `_`-prefixed frames, as the canvas already treats `_status`.
    assert _step('cards.set("_status", { el: el("md") }); order.splice(1, 0, "_status"); '
                 'inView = "a"; stepFrame(1); inView = "b"; stepFrame(-1);') == [
        "explicit", ["look", "b", True, True, None], "explicit", ["look", "a", True, True, None]]


@needs_node
def test_two_quick_presses_go_two_frames_even_mid_flight():
    # Mid-glide the screen still shows the frame he left, so the second press steps on from where the first
    # one is going, not from what is under the centre on the way.
    assert _step('inView = "a"; stepFrame(1); flightEnds = 2000; inView = "a"; stepFrame(1);') == [
        "explicit", ["look", "b", True, True, None], "explicit", ["look", "c", True, True, None]]


@needs_node
def test_a_closed_canvas_or_the_last_frame_does_nothing():
    assert _step('ready = false; inView = "a"; stepFrame(1); ready = true; inView = "c"; stepFrame(1);') == []


# --- the buttons ---------------------------------------------------------------------------------------

def test_the_buttons_sit_in_the_canvas_view_and_step_each_way():
    view = CANVAS[CANVAS.index('<main id="view">'):CANVAS.index("</main>")]
    assert 'id="steps"' in view and 'id="step-prev"' in view and 'id="step-next"' in view
    assert re.search(r'getElementById\("step-prev"\)\.addEventListener\("click", \(\) => stepFrame\(-1\)\)', CANVAS)
    assert re.search(r'getElementById\("step-next"\)\.addEventListener\("click", \(\) => stepFrame\(1\)\)', CANVAS)


def test_the_buttons_are_anchored_bottom_right():
    rule = re.search(r"#steps \{([^}]*)\}", CANVAS)
    assert rule and "position: absolute" in rule.group(1)
    assert re.search(r"right: \.6rem", rule.group(1)) and re.search(r"bottom: \.6rem", rule.group(1))


def test_a_press_on_a_button_is_not_a_pan_a_pinch_or_a_stroke():
    # Every pointerdown on #view that skips the drawing toolbar skips the step buttons too.
    for m in re.finditer(r'e\.target\.closest\("(#tools[^"]*)"\)', CANVAS):
        assert "#steps" in m.group(1), m.group(0)


def test_the_canvas_listens_for_the_keys_and_for_a_step_from_its_own_parent():
    assert re.search(r'window\.addEventListener\("keydown", stepByKey\)', CANVAS)
    lst = CANVAS[CANVAS.index('"cb-canvas-step"') - 300:CANVAS.index('"cb-canvas-step"') + 200]
    assert "e.origin !== location.origin" in lst and "e.source !== window.parent" in lst


# --- the keys with focus in the UI frame ---------------------------------------------------------------

@needs_node
def test_in_the_ui_frame_left_and_right_are_a_step_and_keep_the_shortcut_guards():
    out = _node(_fn(INDEX, "shortcutOf") + r"""
const evs = [{key: "ArrowLeft"}, {key: "ArrowRight"}, {key: "ArrowRight", typing: true}, {key: "ArrowLeft", alt: true},
             {key: "ArrowRight", repeat: true}, {key: "ArrowRight", shift: true}];
process.stdout.write(JSON.stringify(evs.map(shortcutOf)));""")
    assert out == [{"kind": "step", "dir": -1}, {"kind": "step", "dir": 1}, None, None, None, None]


_UI = r"""
let open = false;
const posted = [];
const sc = { contentWindow: { postMessage: (m, o) => posted.push(m) } };
const document = { body: { classList: { contains: (c) => c === "canvasopen" && open } },
                   getElementById: (id) => id === "sharecanvas" ? sc : null };
const location = { origin: "x" };
function canvasByKey() {} function toggleMute() {} function switchLane() {} function shortcutLanes() { return []; }
let lanes = [], liaisons = {}, liaisonTeams = {};
"""


@needs_node
def test_the_ui_frame_hands_a_step_to_the_open_canvas_only():
    out = _node(_UI + _fn(INDEX, "stepCanvas") + "\n" + _fn(INDEX, "runShortcut") + r"""
runShortcut({kind: "step", dir: 1}); open = true; runShortcut({kind: "step", dir: -1});
process.stdout.write(JSON.stringify(posted));""")
    assert out == [{"type": "cb-canvas-step", "dir": -1}]
