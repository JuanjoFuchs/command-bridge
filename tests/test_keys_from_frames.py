"""JJ's shortcuts (Space, 1-9, M) and Escape with focus in an `.anim.html` frame or the TNI colony.

vela: with focus inside an animation frame or the colony, the keys did nothing. The two
frames are handled differently, on purpose:

- An `.anim.html` frame is sandboxed and runs agent-written scripts. Relaying its keys out (87e3cbb) let
  those scripts post a fake key, muting him or switching his lane with no key pressed (mizar). So
  nothing is relayed: focus never goes into the frame (no click, no tab stop), a click lands on the card
  in the canvas, and his keys reach the canvas's own `relayShortcutKey`.
- The colony is this origin (`/tni/`, our own app, no key handlers of its own), so the UI frame listens
  on its window directly, every time it loads, and only to a real (trusted) keypress.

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
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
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


# --- the TNI colony: the UI frame listens on its window, on every load -------------------------------

def _colony() -> str:
    return r"""
let open = false;
const calls = [];
const document = { body: { classList: { contains: (c) => c === "canvasopen" && open } } };
function closeCanvas() { calls.push("close"); open = false; }
function runShortcut(a) { if (a) calls.push(a.kind + (a.n ? a.n : "")); }
let tabWasLast = false, keyFocused = null;
""" + "\n".join(_fn(INDEX, n) for n in ("shortcutOf", "typingIn", "onShortcutKey", "trackFocusArrival", "keyboardFocused",
                                        "listenForShortcuts")) + _EV + r"""
const listeners = {};
const win = { addEventListener: (t, f) => { (listeners[t] = listeners[t] || []).push(f); } };
listenForShortcuts(win);
function send(e) { for (const f of (listeners[e.type] || [])) f(e); return e; }
"""


@needs_node
def test_the_colonys_keys_run_the_shortcuts_with_the_same_guards():
    out = _node(_colony() + r"""
const a = send(ev({ key: " " })), b = send(ev({ key: " ", type: "keyup" }));
send(ev({ key: "2" })); send(ev({ key: "m", metaKey: true })); send(ev({ key: "m", repeat: true }));
send(ev({ key: "m", target: { tagName: "TEXTAREA" } }));
process.stdout.write(JSON.stringify({ calls, prevented: [a.prevented, b.prevented] }));""")
    assert out == {"calls": ["canvas", "lane2"], "prevented": [True, True]}


@needs_node
def test_escape_in_the_colony_closes_an_open_canvas_and_nothing_else():
    out = _node(_colony() + r"""
send(ev({ key: "Escape" })); open = true; send(ev({ key: "Escape" }));
process.stdout.write(JSON.stringify(calls));""")
    assert out == ["close"]


@needs_node
def test_a_synthetic_key_in_the_colony_does_nothing():
    """A script there dispatching a KeyboardEvent gets isTrusted false: no mute, no lane, no canvas."""
    out = _node(_colony() + r"""
open = true;
const evs = [" ", "2", "m", "Escape"].map((k) => send(ev({ key: k, isTrusted: false })));
evs.push(send(ev({ key: " ", type: "keyup", isTrusted: false })));
process.stdout.write(JSON.stringify({ calls, prevented: evs.map((e) => e.prevented) }));""")
    # Nothing run, and nothing of the colony's own event touched, keyup included.
    assert out == {"calls": [], "prevented": [False] * 5}


@needs_node
def test_the_colony_ignores_select_textarea_and_zero():
    out = _node(_colony() + r"""
send(ev({ key: " ", target: { tagName: "SELECT" } })); send(ev({ key: "m", target: { tagName: "TEXTAREA" } }));
send(ev({ key: "0" }));
process.stdout.write(JSON.stringify(calls));""")
    assert out == []


@needs_node
def test_tab_in_the_colony_switches_the_view_like_tab_in_the_ui():
    # JJ: Tab switches sunflower ², tree and colony; on the colony his focus is in its window.
    out = _node(_colony() + r"""
function agentViewsShown() { return true; }
const t = send(ev({ key: "Tab" }));
process.stdout.write(JSON.stringify({ calls, prevented: t.prevented }));""")
    assert out == {"calls": ["view"], "prevented": True}


@needs_node
def test_tab_carried_into_the_colony_by_keyboard_keeps_walking():
    # mizar, T2 from the colony view: Tab walked focus onto the colony's IFRAME (marked in this window), and his
    # next Tab fired in the colony's window, on its own element, so it switched the view instead of walking on.
    out = _node(_colony() + r"""
function agentViewsShown() { return true; }
const colonyWin = {}, otherWin = {};
const frame = { tagName: "IFRAME", contentWindow: colonyWin };
keyFocused = frame;                                   // focus arrived on the frame by Tab, in the UI's window
const walk = send(ev({ key: "Tab", target: { tagName: "BODY", ownerDocument: { defaultView: colonyWin } } }));
const elsewhere = send(ev({ key: "Tab", target: { tagName: "BODY", ownerDocument: { defaultView: otherWin } } }));
process.stdout.write(JSON.stringify({ calls, prevented: [walk.prevented, elsewhere.prevented] }));""")
    # its own document's key walks on; another document's (not the marked frame's) still switches
    assert out == {"calls": ["view"], "prevented": [False, True]}


def test_the_colony_is_listened_to_on_every_load_before_anything_returns_early():
    start = INDEX.index('colonyFrame.addEventListener("load"')
    handler = INDEX[start:INDEX.index("});", start)]
    assert "listenForShortcuts(" in handler
    assert handler.index("listenForShortcuts(") < handler.index("if (colonyShown) return;")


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
