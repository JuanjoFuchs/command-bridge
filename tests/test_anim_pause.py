"""An animation plays only where he can see it (the GPU bug: every animation on the open lane repainted every frame, on
screen or not, and a lane held 18 of them; his GPU went to 100%).

Two halves, light, under node (no browser): ANIM_DRIVER stops asking for animation frames on `pause` and goes on
where it stopped on `play`; and the page's `animPlays` rule (live lane, tab visible, canvas open, card on screen and
at least ANIM_PLAY_MIN_PX wide). The page wiring (`gateAnims` on a settled view, a switch, a new animation, a visibility
change) is proved on a real page in the away slot, with scripts/gpuproc.py before and after."""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
from typing import Any

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANVAS = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _driver_js() -> str:
    m = re.search(r'const ANIM_DRIVER = ("<script>.*?<" \+ "/script>");', CANVAS, re.S)
    assert m, "no ANIM_DRIVER in canvas/page.py"
    return m.group(1)


def _node(prog: str) -> Any:
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _run(after_load: str, setup: str = "") -> dict:
    """ANIM_DRIVER in a fake frame (duration 10 s, seek recorded); `after_load` may call fromParent(msg) and tick(ms).
    Returns the seeks and how many animation frames are pending at the end."""
    prog = r"""
const posted = [], listeners = {}, seeks = [];
let rafs = [];
globalThis.window = globalThis;
let clock = 0;
globalThis.performance = { now: () => clock };
const docEl = { scrollWidth: 100, scrollHeight: 100, clientWidth: 100, clientHeight: 100, style: {} };
globalThis.document = { documentElement: docEl, body: { style: {} } };
const PARENT = { postMessage: (m) => posted.push(m) };
globalThis.parent = PARENT;
globalThis.addEventListener = (t, f) => { (listeners[t] = listeners[t] || []).push(f); };
globalThis.requestAnimationFrame = (f) => { rafs.push(f); return rafs.length; };
globalThis.ResizeObserver = class { observe() {} };
globalThis.duration = 10;
globalThis.seek = (t) => seeks.push(Math.round(t * 1000) / 1000);
const fromParent = (data) => (listeners.message || []).forEach(f => f({ source: PARENT, data }));
const tick = (ms) => { clock += ms; const q = rafs; rafs = []; q.forEach(f => f(clock)); };
%s
const html = %s;
(0, eval)(html.replace(/^<script>/, "").replace(/<\/script>$/, ""));
(listeners.load || []).forEach(f => f());
%s
process.stdout.write(JSON.stringify({ seeks, pending: rafs.length }));
""" % (setup, _driver_js(), after_load)
    return _node(prog)


@needs_node
def test_it_plays_by_itself_when_nobody_says_otherwise():
    """A frame played off the canvas (the site's player) gets no messages and must still run."""
    out = _run("tick(100); tick(100);")
    assert out["seeks"][-1] == 0.2 and out["pending"] == 1


@needs_node
def test_pause_stops_asking_for_frames_and_holds_the_last_one():
    out = _run("tick(100); fromParent({ cbAnim: 'pause' }); tick(100); tick(100); tick(100);")
    assert out["pending"] == 0, "a paused animation asks the browser for nothing"
    assert out["seeks"] == [0, 0.1], "no seek after the pause"


@needs_node
def test_play_goes_on_where_it_stopped():
    out = _run("tick(1000); fromParent({ cbAnim: 'pause' }); tick(100); clock += 5000; "
               "fromParent({ cbAnim: 'play' }); tick(100);")
    assert out["seeks"][-1] == 1.1, out["seeks"]
    assert out["pending"] == 1


@needs_node
def test_play_twice_never_runs_two_loops():
    out = _run("fromParent({ cbAnim: 'pause' }); fromParent({ cbAnim: 'play' }); fromParent({ cbAnim: 'play' });"
               "tick(100);")
    assert out["pending"] == 1


@needs_node
def test_time_paused_does_not_count():
    out = _run("fromParent({ cbAnim: 'pause' }); clock += 3000; fromParent({ cbAnim: 'play' }); tick(100);")
    assert out["seeks"][-1] == 0.1


@needs_node
def test_a_beat_sent_while_paused_plays_from_that_beat():
    out = _run("fromParent({ cbAnim: 'pause' }); clock += 2000; fromParent({ cbAnim: 'beat', name: 'b' });"
               "clock += 2000; fromParent({ cbAnim: 'play' }); tick(100);", setup="globalThis.beats = { a: 0, b: 5 };")
    assert out["seeks"][-1] == 5.1, out["seeks"]


def _animplays_js() -> str:
    m = re.search(r"(const ANIM_PLAY_MIN_PX = \d+;\s*function animPlays\(s\) \{.*?\n  \})", CANVAS, re.S)
    assert m, "no animPlays in canvas/page.py"
    return m.group(1)


PORT = {"left": 0, "top": 0, "right": 1000, "bottom": 800}


def _plays(**over) -> bool:
    s = {"lane": "magnus", "live": "magnus", "hidden": False, "portReady": True, "port": PORT,
         "rect": {"left": 100, "top": 100, "right": 500, "bottom": 400, "width": 400}}
    s.update(over)
    return _node(_animplays_js() + "\nprocess.stdout.write(JSON.stringify(animPlays(%s)));" % json.dumps(s))


@needs_node
@pytest.mark.parametrize("over, plays", [
    ({}, True),
    ({"lane": "orion"}, False),                                                           # another lane
    ({"hidden": True}, False),                                                            # a background tab
    ({"portReady": False}, False),                                                        # the canvas closed
    ({"rect": {"left": 1200, "top": 100, "right": 1600, "bottom": 400, "width": 400}}, False),   # off to the right
    ({"rect": {"left": 100, "top": -500, "right": 500, "bottom": -10, "width": 400}}, False),    # above the view
    ({"rect": {"left": 900, "top": 700, "right": 1300, "bottom": 1000, "width": 400}}, True),   # partly on screen
    ({"rect": {"left": 100, "top": 100, "right": 259, "bottom": 190, "width": 159}}, False),    # a thumbnail
    ({"rect": {"left": 100, "top": 100, "right": 260, "bottom": 190, "width": 160}}, True),
])
def test_anim_plays_only_where_he_can_see_it(over, plays):
    assert _plays(**over) is plays
