"""JJ's shortcuts (Space, 1-9, M) and Escape with focus in an `.anim.html` frame.

vela, 2026-11-12: with focus inside an animation frame, the keys did nothing. An `.anim.html` frame is
sandboxed and runs agent-written scripts. Relaying its keys out (87e3cbb) let those scripts post a fake
key, muting him or switching his lane with no key pressed (mizar). So nothing is relayed: focus never
goes into the frame (no click, no tab stop), a click lands on the card in the canvas, and his keys reach
the canvas's own `relayShortcutKey`.

And the low one: Space does nothing while a worker lane is live (only a lead has a canvas he sees).
The functions run under node against stubs (skipped without node).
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


_EV = r"""
function ev(o) { const e = Object.assign({ type: "keydown", isTrusted: true, prevented: false,
                                           target: { tagName: "CANVAS" } }, o);
                 e.preventDefault = () => { e.prevented = true; }; return e; }
"""

# --- an .anim.html frame: no channel out, and no focus in --------------------------------------------


def test_nothing_in_the_canvas_turns_a_message_into_his_key():
    """A frame script posting {cbAnimKey: 'm'} with no key pressed must reach nothing: the canvas reads no
    such message, and it sends a key up only from its own keyboard handlers."""
    assert "cbAnimKey" not in CANVAS
    for kind in ('"cb-canvas-key"', '"cb-canvas-escape"'):
        for m in re.finditer(kind, CANVAS):
            before = CANVAS[:m.start()]
            fn, lst = before.rfind("function "), before.rfind("addEventListener(")
            owner = CANVAS[max(fn, lst):max(fn, lst) + 40]
            assert owner.startswith(("function relayShortcutKey", 'addEventListener("keydown"')), \
                f"{kind} is sent from {owner!r}, not a keyboard handler"


def test_the_animation_driver_listens_to_no_key():
    m = re.search(r'const ANIM_DRIVER = ("<script>.*?<" \+ "/script>");', CANVAS, re.S)
    assert m, "no ANIM_DRIVER in canvas/page.py"
    assert "keydown" not in m.group(1) and "keyup" not in m.group(1)


def test_an_animation_frame_takes_no_focus_no_click_no_tab_stop():
    start = CANVAS.index('frame.className = "anim";')
    made = CANVAS[start:CANVAS.index("body.appendChild(frame)", start)]
    assert 'setAttribute("tabindex", "-1")' in made
    assert 'pointerEvents = "none"' in made


# --- a worker lane live: Space does nothing ----------------------------------------------------------

def _sim() -> str:
    return r"""
let liveLane = "dexter", open = false;
let lanes = ["magnus", "dexter"], liaisons = { magnus: ["dexter"] }, liaisonTeams = {};
let laneActivity = { lanes: { magnus: { has_frame: true }, dexter: { has_frame: true } } };
const calls = [];
const document = { body: { classList: { contains: () => open } } };
function toggleCanvasFor(n) { calls.push(["toggle", n]); }
""" + "\n".join(_fn(INDEX, n) for n in ("isWorker", "canvasByKey"))


@needs_node
def test_space_does_nothing_while_a_worker_lane_is_live():
    assert _node(_sim() + '\ncanvasByKey(); open = true; canvasByKey();'
                 '\nprocess.stdout.write(JSON.stringify(calls));') == []


@needs_node
def test_space_still_toggles_a_leads_canvas():
    assert _node(_sim() + '\nliveLane = "magnus"; canvasByKey();'
                 '\nprocess.stdout.write(JSON.stringify(calls));') == [["toggle", "magnus"]]
