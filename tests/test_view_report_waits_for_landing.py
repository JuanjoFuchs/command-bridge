"""The page reports which frame he is looking at only once the camera has landed (canvas/page.py `tellView`).

A long move flies out over the board and back in, so mid-flight the view's centre crosses frames he is not
being taken to. If the settle timer from an earlier move fires then, the report would name a passing frame,
and `say`/`watch`'s `canvas_view` would tell an agent he sees it. The guard (`if (flight)`, re-arm and wait)
had no check that failed without it: the real-page harness (`scripts/canvasstays.py` V11b) can only hope its
timer falls while the centre is over a gutter or a passing frame, and six timed tries never did (4b95209).
This drives the page's own `viewMoved` / `tellView` / `focusedFrameOf` under node with the clock in hand, so
the timer fires mid-flight every time.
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


def _line(src: str, prefix: str) -> str:
    start = src.index(prefix)
    return src[start:src.index("\n", start)]


_SIM = r"""
const posted = [];
const window = { parent: { postMessage: (m) => posted.push(m) } };
const location = { origin: "x" };
const SHOT = null;
let live = "atlas", flight = null, aims = {}, cam = { k: 1 };
let timers = [];
function setTimeout(fn) { timers.push(fn); return timers.length; }
function clearTimeout(t) { if (t) timers[t - 1] = null; }
function fire() { const due = timers; timers = []; for (const fn of due) if (fn) fn(); }
function portReady() { return true; }
function paintSteps() {}   // the step buttons' state, repainted on the same settle (test_canvas_step.py)
let gated = 0;
function gateAnims() { gated += 1; }   // which animations may play, judged on the same settle (test_anim_pause.py)
const view = { getBoundingClientRect: () => ({ left: 0, top: 0, right: 1000, bottom: 600 }) };
// Three frames in a row. The camera sits wherever `at` says; each frame's box is where it lands on screen.
const xs = { start: 0, passing: 1200, dest: 2400 };
const ys = {};   // each frame's vertical offset on screen, 0 unless a test moves it
let at = "start";
const cards = new Map(Object.keys(xs).map(id => [id, { el: { getBoundingClientRect: () => {
  const left = xs[id] - xs[at] + 100, top = 100 + (ys[id] || 0);
  return { left, top, right: left + 800, bottom: top + 400 };
} } }]));
""" + "\n".join([_line(PAGE, "const VIEW_WHOLE"), _line(PAGE, "const VIEW_SETTLE_MS"),
                  _line(PAGE, "let viewT = 0, viewSaid")]
                 + [_fn(PAGE, n) for n in ("focusedFrameOf", "viewAim", "viewMoved", "frameInView", "tellView")]
                 + [_line(PAGE, "function aimAt("), _line(PAGE, "function aimHeld(")])


def _run(steps: str) -> list:
    assert NODE is not None
    prog = _SIM + "\n" + steps + "\nprocess.stdout.write(JSON.stringify(posted.map(m => m.frame)));"
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    return json.loads(out.stdout)


@needs_node
def test_a_settle_timer_that_fires_mid_flight_reports_only_where_the_camera_lands():
    said = _run("""
      viewMoved();                          // a small move just before the flight leaves its timer running
      flight = { to: "dest" }; at = "passing";
      fire();                               // ...and it fires while the centre is on a frame he is only passing
      at = "dest"; flight = null;
      fire();                               // the flight ends; the re-armed timer reports the landing
    """)
    assert said == ["dest"]


@needs_node
def test_a_settled_view_also_judges_which_animations_play():
    """A camera move can take an animation off screen or bring one on: the settle that reports the view gates them."""
    assert NODE is not None
    prog = _SIM + "\nviewMoved(); const before = gated; fire();\nprocess.stdout.write(JSON.stringify([before, gated]));"
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    assert json.loads(out.stdout) == [0, 1], "gated once, and only when the view has settled"


@needs_node
def test_the_board_moving_under_a_still_camera_never_renames_the_frame_he_was_brought_to():
    """The "this frame" miss, replayed through the page's own settle and report: a look brings the camera to a tall
    frame, then the board moves under the still camera (a re-pack, a copy landing) and another frame takes the view's
    centre while the first is still most of what he sees. The report keeps the frame he was brought to; once his own
    hand moves the camera (handCancelsLook marks the aim), the centre decides again."""
    said = _run("""
      xs.dest = 0; xs.start = 1200; xs.passing = 2400; xs.cam = 0; at = "cam";   // the camera stays at 0
      aimAt("dest"); viewMoved(); fire();             // the look lands: dest at the centre
      ys.dest = -210;                                  // the board moves: dest rises off the centre (800 x 290 seen)
      xs.start = 350; ys.start = 195;                  // ...and another frame covers the centre (550 x 305 seen)
      viewMoved(); fire();
      posted.push({ frame: "|" });                     // what the board moving said, and what his hand then said
      aims[live].hand = true;                          // his wheel, pinch or drag
      viewMoved(); fire();
    """)
    # After his hand: the centre's rule, and with both frames mostly whole on screen that is no one frame.
    assert said == ["dest", "|", None], said


@needs_node
def test_with_no_flight_the_settled_view_is_reported_once():
    said = _run("""
      at = "start"; viewMoved(); fire();
      viewMoved(); fire();                  // same answer: nothing new is said
    """)
    assert said == ["start"]
