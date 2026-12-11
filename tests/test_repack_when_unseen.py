"""An automatic re-pack never moves the board he is looking at (canvas/page.py `onRelayout`, `repackUnseen`).

Confirmed 2026-11-10 (probe_repack_connect): frames expiring opens a band, the expiry sweep re-packs the lane,
and the page laid the live lane out again at once with the camera left where it was, so the frames moved
under him whenever another page connected or the watcher's tick swept. Now an AUTOMATIC relayout on the lane
he is looking at waits for the first moment he can't see the move: the canvas closing, the tab hiding, a lane
switch, or the next look (its flight hides it). Several waiting collapse into one. A relayout an agent asked
for (`command-bridge relayout`) is still at once, and so is one for a lane he isn't on.

The page's own functions run under node (skipped without it); the real page is the away run's canvasstays.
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
const laidOut = [];
let live = "magnus", port = true;
const document = { hidden: false };
function portReady() { return port; }
function layout() { laidOut.push(live); }
const lanes = {};
function canvasFor(lane) {
  if (!lanes[lane]) lanes[lane] = { cards: new Map([["a", { at: [0, 0], el: { dataset: { kind: "md" } } }],
                                                    ["ink", { at: [5, 5], el: { dataset: { kind: "ink" } } }]]) };
  return lanes[lane];
}
const pinned = (lane) => [...canvasFor(lane).cards.values()].filter(c => c.at).length;
""" + "\n".join([_line(PAGE, "var repackLater = ")] + [_fn(PAGE, n) for n in
                ("repackNow", "repackSeen", "onRelayout", "repackUnseen")])


def _run(steps: str) -> dict:
    assert NODE is not None
    prog = _SIM + "\n" + steps + "\nprocess.stdout.write(JSON.stringify({laidOut, waiting: [...repackLater], " \
        "pinnedMagnus: pinned('magnus'), pinnedAtlas: pinned('atlas')}));"
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    return json.loads(out.stdout)


@needs_node
def test_an_automatic_relayout_on_the_lane_he_sees_waits():
    r = _run('onRelayout({ lane: "magnus", auto: "connect" });')
    assert r["laidOut"] == [] and r["waiting"] == ["magnus"] and r["pinnedMagnus"] == 2   # nothing moved


@needs_node
def test_an_agents_relayout_is_at_once():
    r = _run('onRelayout({ lane: "magnus" });')
    assert r["laidOut"] == ["magnus"] and r["waiting"] == [] and r["pinnedMagnus"] == 1   # ink keeps its spot


@needs_node
def test_an_automatic_relayout_on_a_lane_he_is_not_on_is_at_once():
    r = _run('onRelayout({ lane: "atlas", auto: "tick" });')
    assert r["waiting"] == [] and r["pinnedAtlas"] == 1 and r["laidOut"] == []   # packed when he goes there


@needs_node
@pytest.mark.parametrize("moment", [
    'port = false; repackUnseen();',                 # the canvas closed
    'document.hidden = true; repackUnseen();',       # the tab hid
    'live = "atlas"; repackUnseen();',               # he switched lane
])
def test_a_waiting_relayout_runs_the_moment_he_cant_see_it(moment):
    r = _run('onRelayout({ lane: "magnus", auto: "connect" });\n' + moment)
    assert r["waiting"] == [] and r["pinnedMagnus"] == 1


@needs_node
def test_nothing_runs_while_he_is_still_looking():
    r = _run('onRelayout({ lane: "magnus", auto: "connect" }); repackUnseen();')
    assert r["waiting"] == ["magnus"] and r["laidOut"] == []


@needs_node
def test_several_waiting_relayouts_collapse_into_one():
    r = _run('for (const why of ["tick", "connect", "tick"]) onRelayout({ lane: "magnus", auto: why });\n'
             'document.hidden = true; repackUnseen();')
    assert r["laidOut"] == ["magnus"]


@needs_node
def test_the_next_look_runs_it_before_the_camera_flies():
    look = _fn(PAGE, "repackBeforeLook")
    r = _run(look + '\nonRelayout({ lane: "magnus", auto: "connect" }); repackBeforeLook();')
    assert r["laidOut"] == ["magnus"] and r["waiting"] == []
