"""The four moments that release a waiting re-pack, each driven through the page's real wiring (canvas/page.py).

mizar on 7f04733: removing any one of the hooks (repackBeforeLook in lookAt, repackUnseen in useLane, the
canvas-close release in the view's ResizeObserver, the visibilitychange listener) kept test_repack_when_unseen
green, because those tests called repackUnseen directly. These run the shipped `useLane`, `lookAt`, the
observer's callback and the listener line themselves, with only their collaborators stubbed, so each goes red
when its hook is taken out.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


def _between(src: str, start_marker: str, end_marker: str) -> str:
    start = src.index(start_marker)
    return src[start:src.index(end_marker, start) + len(end_marker)]


def _line(src: str, prefix: str) -> str:
    start = src.index(prefix)
    return src[start:src.index("\n", start)]


_SIM = r"""
const calls = [];
let live = "magnus", port = true;
const handlers = {};
const document = { hidden: false, addEventListener(name, fn) { handlers[name] = fn; } };
function portReady() { return port; }
function layout() { calls.push("layout:" + live); }
const lanes = {};
function canvasFor(lane) {
  if (!lanes[lane]) lanes[lane] = { el: { style: {} }, order: [], cam: { x: 5, y: 5, k: 1 },
    cards: new Map([["a", { at: [0, 0], el: { dataset: { kind: "md" } } }]]) };
  return lanes[lane];
}
const canvases = new Map([["magnus", canvasFor("magnus")], ["atlas", canvasFor("atlas")]]);
let cam = { x: 0, y: 0, k: 1 }, cards = canvasFor("magnus").cards, order = [], lookHold = null;
let focused = null, lookWhenShown = null, focusWhenShown = false, focusLatestFor = null, clipLookFor = null;
const hands = new Set();
const LOOK_HOLD_MS = 30000;
function wakeImages() {} function apply() {} function paintLanes() {} function repaintPending() {}
function landIfLeftBlank() {} function focusLatestOnOpen() {} function latestCardId() { return null; }
function autoFocus() {} function clipLook() {} function fireArmed() {} function aimAt() {}
function rememberExplicit() {} function looksDone() {} function report() {} function viewMoved() {}
function checkLanded() {}   // where the camera stopped (test_look_landed.py)
function lookOrWait() {} function boxSig() { return ""; }
function endHold() { lookHold = null; }   // the look hold ends (phone-look-focus N1); its report is stamps' business
// lookAt's look stamps (canvas-look-stamps, 42fcf98): a parked look superseded, and every outcome reported
function supersedeParked() {} function reportLook() {}
function zoomTo() { calls.push("zoomTo"); return true; }   // it moved (the real one says so since N1)
let roCallback = null;
class ResizeObserver { constructor(cb) { roCallback = cb; } observe() {} }
const view = {};
const pinned = (lane) => [...canvasFor(lane).cards.values()].filter(c => c.at).length;
""" + "\n".join([_line(PAGE, "var repackLater = ")]
                 + [_fn(PAGE, n) for n in ("repackNow", "repackSeen", "onRelayout", "repackUnseen",
                                           "repackBeforeLook", "useLane", "lookAt")]
                 + [_line(PAGE, 'document.addEventListener("visibilitychange"'),
                    _between(PAGE, "  new ResizeObserver(() => {\n", "  }).observe(view);")])


def _run(steps: str) -> dict:
    assert NODE is not None
    prog = (_SIM + '\nonRelayout({ lane: "magnus", auto: "connect" });\n'   # waiting: he is looking at magnus
            + steps + "\nprocess.stdout.write(JSON.stringify({calls, waiting: [...repackLater], "
            "pinnedMagnus: pinned('magnus')}));")
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    return json.loads(out.stdout)


@needs_node
def test_the_wait_holds_until_a_release():
    r = _run("")
    assert r["waiting"] == ["magnus"] and r["pinnedMagnus"] == 1 and r["calls"] == []


@needs_node
def test_switching_lane_releases_it_through_useLane():
    r = _run('useLane("atlas");')
    assert r["waiting"] == [] and r["pinnedMagnus"] == 0


@needs_node
def test_his_next_look_releases_it_before_the_camera_flies_through_lookAt():
    r = _run('lookAt({ isConnected: true }, null, "#a", { margin: 80, fly: true });')
    assert r["waiting"] == [] and r["pinnedMagnus"] == 0
    assert r["calls"].index("layout:magnus") < r["calls"].index("zoomTo")   # packed first, then the flight


@needs_node
def test_the_canvas_closing_releases_it_through_the_view_observer():
    r = _run('port = false; roCallback();')
    assert r["waiting"] == [] and r["pinnedMagnus"] == 0


@needs_node
def test_the_tab_hiding_releases_it_through_the_visibility_listener():
    r = _run('document.hidden = true; handlers.visibilitychange();')
    assert r["waiting"] == [] and r["pinnedMagnus"] == 0
