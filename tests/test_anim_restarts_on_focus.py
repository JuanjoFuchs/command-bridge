"""An animation starts over when his view lands on it, by his arrows or an agent's look.

JJ 2026-11-19 15:38:21-47: "I have been flicking back and forth between them and they just continue playing what they
were playing." · "I think the animation should start playing, or restart playing, as soon as I flick into them, as soon
as we focus them, either you or me through the arrows." magnus: his typing animation must start when he lands on it.

Every change of the canvas's focused frame goes through setFocused, which restarts an .anim.html it lands on. A point
at <frame>:<beat> seeks its beat instead, so a beat asked of that frame a moment ago is left alone. Run under node.
"""
import json
import pathlib
import re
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


def _run(steps: str) -> list:
    out = subprocess.run([NODE or "node", "-e", r"""
let focused = null, beatAsked = { frame: null, at: 0 }, clock = 10000;
const performance = { now: () => clock };
const restarts = [];
const animCard = id => ({ querySelector: () => ({ _anim: { restart() { restarts.push(id); } } }) });
const cards = { "talk-01": animCard("talk-01"), "talk-02": animCard("talk-02"), notes: { querySelector: () => ({}) } };
function cardEl(id) { return cards[id] || null; }
""" + _fn("setFocused") + "\n" + steps + "\nprocess.stdout.write(JSON.stringify(restarts));"],
                         capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_node
def test_flicking_into_an_animation_restarts_it_every_time():
    # His arrows: talk-01, talk-02, back to talk-01. Each landing starts it over.
    assert _run('setFocused("talk-01"); setFocused("talk-02"); setFocused("talk-01");') == [
        "talk-01", "talk-02", "talk-01"]


@needs_node
def test_staying_on_the_same_frame_does_not_restart_it():
    # A re-render or a repeated landing on the frame he is already on leaves it playing.
    assert _run('setFocused("talk-01"); setFocused("talk-01"); setFocused("talk-01");') == ["talk-01"]


@needs_node
def test_a_plain_frame_or_the_whole_board_restarts_nothing():
    assert _run('setFocused("notes"); setFocused(null); setFocused("nowhere");') == []


@needs_node
def test_a_beat_asked_of_that_frame_a_moment_ago_is_left_to_seek():
    # `point talk-01:dictate --look`: the beat seeks; a restart on landing would throw it back to 0.
    assert _run('beatAsked = { frame: "talk-01", at: clock - 200 }; setFocused("talk-01");') == []
    # ... but an old beat does not stop a later landing from restarting it.
    assert _run('beatAsked = { frame: "talk-01", at: clock - 5000 }; setFocused("talk-01");') == ["talk-01"]


def test_every_change_of_the_focused_frame_goes_through_setFocused():
    # His arrows and links, the landing when he opens the canvas, an agent's look and say --show: one path, so none of
    # them can land on an animation without restarting it.
    assert "let focused = null;" in CANVAS
    rest = CANVAS.replace(_fn("setFocused"), "").replace("let focused = null;", "")
    assert re.findall(r"\bfocused = ", rest) == [], "a focus change that bypasses setFocused"


def test_a_beat_point_records_which_frame_it_asked():
    start = CANVAS.index("function point(selector)")
    fn = CANVAS[start:CANVAS.index("\n  }\n", start)]
    assert "beatAsked = { frame: b.frame" in fn
