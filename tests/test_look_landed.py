"""A framed look says where the camera stopped: `landed`, with whether its target is in view.

the audit of the focus card (every look): with the phone-look-focus stack every look
says framed / following / superseded-by-what / expired / not_landed, so a miss names its cause, except one: a look
reported `framed` that he still doesn't see (the flight landed off it, or a re-pack moved it before the camera stopped)
reads as a success. vela: "then the small landed-after-flight check on top". So when the camera comes to rest
after a framed look, the page measures its target against the view and reports `landed` {in_view, seen}: once per
look, and only while that look still owns the camera (a newer move or his hand is not this look's landing to judge).

The page's own functions under node, the browser stood in for (as test_phone_look_focus.py); the route in-process.
"""
import asyncio
import json
import pathlib
import re
import shutil
import subprocess
from typing import Any

import pytest

from command_bridge import canvas, timing
from command_bridge.canvas import aio

PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")
node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(marker: str) -> str:
    start = PAGE.index(marker)
    depth, i = 0, PAGE.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(PAGE[i], 0)
        if depth == 0:
            return PAGE[start:i + 1]
        i += 1


def _node(js: str) -> Any:
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


PORT = "{ left: 0, top: 0, right: 1000, bottom: 800 }"


@node
def test_in_view_is_the_view_centre_on_the_target_or_all_of_it_on_screen():
    js = _block("function landedOf(") + f"""
const port = {PORT};
console.log(JSON.stringify([
  landedOf({{ left: 100, top: 50, right: 900, bottom: 750 }}, port),     // framed whole
  landedOf({{ left: 0, top: 0, right: 1000, bottom: 4000 }}, port),      // too tall: fit to width, parked at its top
  landedOf({{ left: 20, top: 20, right: 220, bottom: 120 }}, port),      // small, off centre, all of it on screen
  landedOf({{ left: 1400, top: 100, right: 2200, bottom: 700 }}, port),  // off to the right: the miss
  landedOf({{ left: 700, top: 100, right: 1500, bottom: 700 }}, port),   // its left edge on screen, not the centre
]));"""
    got = _node(js)
    assert [g["in_view"] for g in got] == [True, True, True, False, False], got
    assert [g["seen"] for g in got] == [1, 0.2, 1, 0, 0.38], got


HARNESS = """
let lookHold = null, lookWhenShown = null, pendingLook = null, clock = 0, live = 'magnus';
let flight = null, flightEnds = 0;
const LOOK_HOLD_MS = 30000;
const Date = { now: () => clock }; const performance = { now: () => clock };
let moved = false, sig = '0,0,0,0';
const zoomTo = () => { if (moved) flightEnds = clock + 600; return moved; };
const boxSig = () => sig;
const portReady = () => true;
const repackBeforeLook = () => {}, aimAt = () => {}, rememberExplicit = () => {}, wakeImages = () => {};
const setFocused = () => {}, cancelFlight = () => {}, supersedeParked = () => {}, looksDone = () => {};
const reports = []; const reportLook = (req, outcome, extra) => reports.push(Object.assign({ outcome }, extra || {}));
let rect = { left: 100, top: 50, right: 900, bottom: 750 };
const card = { dataset: { frame: 'f1' } }, el = { isConnected: true, getBoundingClientRect: () => rect };
const view = { getBoundingClientRect: () => (""" + PORT + """) };
const timers = new Map(); let tid = 0;
const setTimeout = (fn, ms) => { timers.set(++tid, { fn, at: clock + ms }); return tid; };
const clearTimeout = (id) => { timers.delete(id); };
function advance(ms) {
  const end = clock + ms;
  for (;;) {
    const due = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
    if (!due) break;
    timers.delete(due[0]); clock = Math.max(clock, due[1].at); due[1].fn();
  }
  clock = end;
}
"""


def _run(scenario: str) -> list[dict]:
    fns = [_block(m) for m in ("function lookAt(", "function holdLook(", "function endHold(",
                               "function landedOf(", "function checkLanded(")]
    settle = re.search(r"const LANDED_SETTLE_MS = (\d+);", PAGE)
    assert settle, "page.py names how long the camera must rest"
    return _node(HARNESS + f"const LANDED_SETTLE_MS = {settle.group(1)};\n" + "\n".join(fns) + "\n" + scenario
                 + "\nconsole.log(JSON.stringify(reports));")


LOOK = "lookAt(el, card, 'f1', { margin: 80, fly: true }, { at: 1 });"


@node
def test_a_framed_look_reports_where_the_camera_stopped():
    got = _run("moved = true; " + LOOK + "advance(500);")
    assert [r["outcome"] for r in got] == ["framed"], "not before the flight has landed"
    got = _run("moved = true; " + LOOK + "advance(2000);")
    assert got == [{"outcome": "framed"}, {"outcome": "landed", "in_view": True, "seen": 1}], got


@node
def test_a_look_framed_but_moved_off_before_the_camera_stopped_lands_out_of_view():
    """The gap itself: the page said `framed`, and the card is not on his screen."""
    got = _run("moved = true; " + LOOK + "advance(300); rect = { left: 1400, top: 100, right: 2200, bottom: 700 };"
               "advance(2000);")
    assert got[-1] == {"outcome": "landed", "in_view": False, "seen": 0}, got


@node
def test_a_look_a_newer_move_replaced_before_it_stopped_reports_no_landing():
    got = _run("moved = true; " + LOOK + "advance(300); endHold('superseded'); advance(2000);")
    assert [r["outcome"] for r in got] == ["framed"], got


@node
def test_it_lands_once_and_a_growth_mid_flight_waits_for_the_new_flight():
    got = _run("moved = true; " + LOOK + "advance(400); sig = '0,0,400,900'; holdLook(); advance(700);")
    assert [r["outcome"] for r in got] == ["framed"], "the re-frame's flight is still under way"
    got = _run("moved = true; " + LOOK + "advance(400); sig = '0,0,400,900'; holdLook(); advance(2000);"
               "sig = '0,0,400,1200'; holdLook(); advance(2000);")
    assert [r["outcome"] for r in got] == ["framed", "landed"], got


@node
def test_no_landing_is_measured_while_the_camera_still_moves():
    """found on 26c7635 (vela): the rule the landed check exists for. When its timer comes due the camera may be
    moving again (a hop that ends later, a flight under way); measured then, a card the camera is still flying to reads
    as out of view. It waits for the move to end."""
    got = _run("moved = true; " + LOOK + "advance(1000); flightEnds = clock + 500; advance(100);")
    assert [r["outcome"] for r in got] == ["framed"], "measured mid-move"
    got = _run("moved = true; " + LOOK + "advance(1000); flight = 7; advance(1000);")
    assert [r["outcome"] for r in got] == ["framed"], "measured during a flight"
    got = _run("moved = true; " + LOOK + "advance(1000); flightEnds = clock + 500; advance(100); advance(1000);")
    assert [r["outcome"] for r in got] == ["framed", "landed"], "lands once the move has ended"


@node
def test_a_followed_card_lands_once_it_is_framed():
    got = _run("moved = false; " + LOOK + "sig = '0,0,400,300'; moved = true; holdLook(); advance(2000);")
    assert [r["outcome"] for r in got] == ["following", "framed", "landed"], got


def test_the_landing_is_measured_from_both_places_a_look_is_framed():
    assert "checkLanded(h)" in _block("function lookAt(")
    assert "checkLanded(h)" in _block("function holdLook(")


class _Req:
    remote = "127.0.0.1"
    method = "POST"          # (the look-outcome route is a POST: a read is held to sessions that exist, a post is not)
    query: dict = {}

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_the_route_stamps_a_landing_with_bounded_fields(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(aio, "_look_reports", [])
    base = {"at": 1794680000.25, "kind": "look", "outcome": "landed", "lane": "magnus", "waited_ms": 1050,
            "page_age_s": 93600, "visible": True, "shown": True}
    for extra in ({"in_view": False, "seen": 0.38}, {"in_view": "yes", "seen": 7}):
        req: Any = _Req({**base, **extra})
        assert asyncio.run(aio.handle_look_outcome(req)).status == 200
    with open(timing.path(aio._st(_Req({})).name), encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if '"canvas_look_outcome"' in line]
    assert rows[-2]["outcome"] == "landed" and rows[-2]["in_view"] is False and rows[-2]["seen"] == 0.38
    assert "in_view" not in rows[-1] and rows[-1].get("seen") is None
