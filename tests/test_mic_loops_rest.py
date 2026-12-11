"""The level meter and the lane waveforms run at full rate only while there is something to show.

Each asked for every animation frame forever; with the fleet's loop, a page at rest fired about 160 frames a second
(his Performance recording). The real levelQuiet and loopNext are cut from index.html and run in node; the loops'
own choices are checked in the page text.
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


def _run(tail):
    m = re.search(r"  const LOOP_QUIET = .*?\n  diag\.micLoops", INDEX, re.S)
    assert m, "the loop block moved"
    js = ("const diag = {}; let rafs = 0, timers = [];\nfunction requestAnimationFrame() { rafs++; }\n"
          "function setTimeout(fn, ms) { timers.push(ms); }\n" + m.group(0)[:-len("\n  diag.micLoops")] + "\n" + tail)
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_quiet_means_no_level_no_playback_and_nothing_still_easing():
    r = _run("""console.log(JSON.stringify({
  silent: levelQuiet(0, 0, 0, 0), room: levelQuiet(0.03, 0, 0, 0), easing: levelQuiet(0, 0.2, 0, 0),
  clip: levelQuiet(0, 0, 0.4, 0), tail: levelQuiet(0, 0, 0, 0.1), floor: levelQuiet(0.004, 0.004, 0, 0.004) }));""")
    assert r == {"silent": True, "room": False, "easing": False, "clip": False, "tail": False, "floor": True}


@needs_node
def test_busy_asks_the_next_frame_and_quiet_waits_a_quarter_second():
    r = _run("loopNext(() => 0, true); loopNext(() => 0, false); console.log(JSON.stringify({ rafs, timers }));")
    assert r == {"rafs": 1, "timers": [250]}


def test_the_level_meter_ends_on_the_rule():
    body = INDEX[INDEX.index("(function paint() {"):INDEX.index("(function drawWaves() {")]
    assert "requestAnimationFrame(paint)" not in body
    assert "levelQuiet(levelTarget, level, pTarget, playLevel) && !playingSource" in body
    assert "loopNext(paint, !quiet);" in body


def test_the_waveforms_rest_only_when_no_voice_and_no_path_moved():
    body = _block(INDEX, "(function drawWaves() {")
    assert "requestAnimationFrame(drawWaves)" not in body
    assert "if (agentSpeaking || heVoicing) busy = true;" in body
    assert 'if (line.__d !== d) { line.setAttribute("d", d); line.__d = d; busy = true; }' in body
    assert "loopNext(drawWaves, busy);" in body


def test_a_quiet_wave_settles_to_one_fixed_path():
    """The waveform must stop changing when it is flat, or `busy` would hold the loop at full rate for ever."""
    body = _block(INDEX, "function drawBars(")
    assert "if (maxH < 0.04) return FLAT_LINE_D;" in body
