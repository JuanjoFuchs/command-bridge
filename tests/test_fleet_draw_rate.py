"""The fleet canvas draws at full rate only while something on it moves or input is fresh; otherwise once a second.

It used to request the next frame unconditionally: the whole canvas redrawn ~60 times a second with nothing changing,
his tab busy at rest. The real fleetNext / fleetKick / fleetInput are cut from index.html and run here in node with a
stand-in clock, frame queue and timer.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

INDEX = (pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "index.html").read_text(
    encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


HARNESS = r"""
let now = 0, rafs = [], timers = [];
const performance = { now: () => now };
function requestAnimationFrame(fn) { rafs.push(fn); return rafs.length; }
function setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; }
function clearTimeout(id) { if (timers[id - 1]) timers[id - 1].cleared = true; }
const diag = {};
let on = true;
function fleetOn() { return on; }
const F = { raf: 0, slowT: 0, moving: false };
let renders = 0;
function fleetRender() { F.raf = 0; if (F.slowT) { clearTimeout(F.slowT); F.slowT = 0; } renders++; fleetNext(); }
"""


def _run(tail):
    m = re.search(r"const FLEET_REST_MS = (\d+), FLEET_INPUT_HOLD_MS = (\d+);", INDEX)
    assert m, "the two constants moved"
    why = re.search(r"  const FLEET_MOVING = .*?\n  function fleetKick", INDEX, re.S)
    assert why, "the reasons block moved"
    js = (HARNESS + m.group(0) + "\n" + why.group(0)[:-len("\n  function fleetKick")] + "\n"
          + _block(INDEX, "function fleetKick(") + "\n" + _block(INDEX, "function fleetInput(")
          + "\n" + _block(INDEX, "function fleetNext(") + "\n" + tail)
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_at_rest_the_next_frame_waits_a_second():
    r = _run("now = 5000; fleetNext(); console.log(JSON.stringify({ rafs: rafs.length, timers: timers.map(t => t.ms) }));")
    assert r == {"rafs": 0, "timers": [1000]}


@needs_node
def test_while_something_moves_the_next_frame_is_at_once():
    r = _run("now = 5000; F.moving = true; fleetNext(); console.log(JSON.stringify({ rafs: rafs.length, timers: timers.length }));")
    assert r == {"rafs": 1, "timers": 0}


@needs_node
def test_input_draws_at_once_and_holds_full_rate_for_a_second():
    r = _run("""
now = 5000; fleetNext();                       // at rest: a slow timer pending
fleetInput();                                  // a pointer move
const asked = rafs.length, cleared = !!timers[0].cleared;
rafs.shift()();                                // that frame draws; input is fresh, so the next is at once
const fresh = rafs.length;
now = 5000 + 1001; rafs.shift()();             // a second later, nothing moving: back to the slow timer
console.log(JSON.stringify({ asked, cleared, fresh, after: rafs.length, timers: timers.filter(t => !t.cleared).length }));
""")
    assert r == {"asked": 1, "cleared": True, "fresh": 1, "after": 0, "timers": 1}


@needs_node
def test_the_slow_timer_draws_once_and_never_twice():
    r = _run("""
now = 5000; fleetNext();
timers[0].fn();                                // the second passes: one frame asked
fleetKick();                                   // data arrives in the same tick: no second frame
console.log(JSON.stringify({ rafs: rafs.length }));
""")
    assert r == {"rafs": 1}


@needs_node
def test_nothing_is_asked_while_the_fleet_is_off():
    r = _run("now = 5000; fleetNext(); on = false; timers[0].fn(); fleetKick(); console.log(JSON.stringify({ rafs: rafs.length }));")
    assert r == {"rafs": 0}


def test_the_render_ends_on_the_rule_not_an_unconditional_frame():
    body = _block(INDEX, "function fleetRender(")
    assert "fleetNext();" in body and "F.raf = requestAnimationFrame(fleetRender);" not in body
    assert "F.moving = false;" in body


def test_every_animated_part_marks_the_frame_as_moving():
    """The parts that move with time: physics, an active edge's chevrons, a live command phase, a running ring, and a
    brief in flight on the tree. Each must set F.moving (through fleetMoves, which names it), or it freezes between
    slow frames."""
    render, tree = _block(INDEX, "function fleetRender("), _block(INDEX, "function wvDrawTree(")
    assert 'sim.tick(); running = true; fleetMoves("settling");' in render
    assert re.search(r'if \(phase\) \{\s*fleetMoves\("command"\);', render)
    assert '} else if (e2.active) { fleetMoves("edge");' in render
    assert re.search(r'n\.cnt\.running\) \{\s*fleetMoves\("running"\);', render)
    assert 'fleetMoves("brief");' in tree
    assert "function fleetMoves(why) { F.moving = true;" in INDEX


def test_every_input_on_the_canvas_asks_for_a_frame():
    bind = _block(INDEX, "function fleetBindInteraction(")
    m = re.search(r'for \(const ev of (\[[^\]]+\]\))', bind)
    assert m and "fleetInput" in bind[m.end():m.end() + 80]
    events = json.loads(m.group(1)[:-1])
    assert {"pointerdown", "pointerup", "pointermove", "pointerleave", "wheel", "dblclick"} <= set(events)
