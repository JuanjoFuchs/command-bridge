"""A say's [point:] marks run on their clip's own clock (canvas/page.py `startCueOnClip`, `onClipStarted`,
`onClipEnded`, `runCue`; cli `_apply_deixis`; canvas server `_cue`).

Measured 2026-11-10 (saymargin `marks`, kokoro): every mark lit about 0.8 s BEFORE its word, 1.25 s on a cold
run, because the canvas started the timers when the cue arrived, not when the clip started on his speaker; and
a cue queued behind another clip fired during THAT one. The cue now names its clip; the page starts the marks
on that clip's start (forwarded from the shell's clipStarted), catches up if the clip began first, never fires
for a clip that never plays, and stops what is left when the clip is cut. A cue with no clip is unchanged.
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
let now = 0;                                  // the page's clock, in ms, moved by the steps
const performance = { now: () => now };
let timers = [];
function setTimeout(fn, ms) { timers.push({ at: now + ms, fn }); return timers.length; }
function clearTimeout(id) { if (id && timers[id - 1]) timers[id - 1].fn = null; }
function advance(ms) {
  const end = now + ms;
  for (;;) {
    const due = timers.filter(t => t.fn && t.at <= end).sort((a, b) => a.at - b.at)[0];
    if (!due) break;
    now = due.at; const fn = due.fn; due.fn = null; fn();
  }
  now = end;
}
const lit = [];
function point(sel) { lit.push([Math.round(now), sel]); }
let cueTimers = [];
const MARKS = [{ selector: "#a", at: 0.5 }, { selector: "#b", at: 2.0 }];
""" + "\n".join([_line(PAGE, "var cueClip = "), _line(PAGE, "const clipStarts = "),
                  _line(PAGE, "const cueForClip = "), _line(PAGE, "const clipEnds = "),
                  _line(PAGE, "const CLIP_MEMORY = ")]
                 + [_fn(PAGE, n) for n in ("remember", "startCueOnClip", "onClipStarted", "onClipEnded",
                                           "cancelCue", "runCue")])


def _lit(steps: str) -> list:
    assert NODE is not None
    out = subprocess.run([NODE, "-e", _SIM + "\n" + steps + "\nprocess.stdout.write(JSON.stringify(lit));"],
                         capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    return json.loads(out.stdout)


@needs_node
def test_marks_wait_for_their_clip_to_start_not_for_the_cue():
    # the cue arrives at 0; its clip starts 800 ms later (its lead, or a clip ahead of it)
    lit = _lit('startCueOnClip("c1", MARKS); advance(800); onClipStarted("c1"); advance(5000);')
    assert lit == [[1300, "#a"], [2800, "#b"]]


@needs_node
def test_a_cue_that_arrives_after_its_clip_started_catches_up():
    lit = _lit('onClipStarted("c1"); advance(1000); startCueOnClip("c1", MARKS); advance(5000);')
    assert lit == [[1000, "#a"], [2000, "#b"]]      # #a is past: lit at once; #b keeps its place


@needs_node
def test_a_clip_that_never_plays_never_fires_its_marks():
    lit = _lit('startCueOnClip("c1", MARKS); onClipEnded("c1"); advance(5000); onClipStarted("c1"); '
               'advance(5000);')
    assert lit == []


@needs_node
def test_a_clip_cut_midway_stops_what_is_left():
    lit = _lit('startCueOnClip("c1", MARKS); onClipStarted("c1"); advance(1000); onClipEnded("c1"); '
               'advance(5000);')
    assert lit == [[500, "#a"]]


@needs_node
def test_a_cue_queued_behind_another_clip_does_not_fire_during_it():
    lit = _lit('onClipStarted("c0"); startCueOnClip("c1", MARKS); advance(3000); onClipEnded("c0"); '
               'onClipStarted("c1"); advance(5000);')
    assert lit == [[3500, "#a"], [5000, "#b"]]


@needs_node
def test_a_cue_for_a_clip_that_already_ended_never_fires():
    """mizar, 2026-11-10: a cue arriving after its clip finished lit the last mark ~300 ms AFTER the speech,
    because an ended clip was not remembered and the catch-up treated every mark as just past."""
    lit = _lit('onClipStarted("c1"); advance(3000); onClipEnded("c1"); advance(300); '
               'startCueOnClip("c1", MARKS); advance(5000);')
    assert lit == []


@needs_node
def test_another_clip_ending_does_not_stop_these_marks():
    lit = _lit('startCueOnClip("c1", MARKS); onClipStarted("c1"); onClipEnded("c0"); advance(5000);')
    assert lit == [[500, "#a"], [2000, "#b"]]


@needs_node
def test_a_cue_with_no_clip_runs_from_arrival_as_before():
    lit = _lit('runCue(MARKS); advance(5000);')
    assert lit == [[500, "#a"], [2000, "#b"]]


def test_the_canvas_cue_carries_its_clip(monkeypatch):
    from command_bridge.canvas import server as canvas
    sent = []
    monkeypatch.setattr(canvas, "_publish", lambda st, event, msg: sent.append((event, msg)) or 1)
    st = canvas.state()
    lane = st.live or "main"
    code, _ = canvas._ops._cue({"text": "here [point:#a] it is", "words": [
        {"word": "here", "start": 0.1, "end": 0.3}, {"word": "it", "start": 0.4, "end": 0.5},
        {"word": "is", "start": 0.6, "end": 0.7}], "clip": "clip-1-1"}, lane, st)
    assert code == 200
    assert [m.get("clip") for e, m in sent if e == "cue"] == ["clip-1-1"]


def test_say_hands_its_clip_id_to_the_cue(monkeypatch):
    from types import SimpleNamespace

    from command_bridge import cli
    seen = {}
    monkeypatch.setattr(cli, "_canvas", lambda session, op, payload, lane="": seen.update(payload) or {"ok": True})
    args = SimpleNamespace(session="main", lane="magnus", show=None, said_at=None)
    cli._apply_deixis(args, "here [point:#a] it is", {"id": "clip-9-2", "words": [{"word": "here"}]})
    assert seen.get("clip") == "clip-9-2"
