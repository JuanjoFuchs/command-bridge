"""On the phone-look-focus stack: the follow glides, each growth restarts the hold, and a look replaced before it lands
says by what (ported from look-media-glide, which rebuilt this stack's fix; vela: "phone-look-focus
is the base, look-media-glide three deltas ported as red-first commits on that stack").

- THE FOLLOW GLIDES (vela: "he notices camera moves"): holdLook re-frames a growing card with the
  flight, never a jump.
- EACH GROWTH RESTARTS THE HOLD: counted from the first frame, a card still growing past LOOK_HOLD_MS
  (three mp4s over his phone's link) stopped being followed. Only a growth moves it; a quiet look at it does not.
- SUPERSEDED BY WHAT: his hand is already its own outcome (`hand`); a newer gesture now names itself (look, replay,
  point, cue, clip, link, zoom, step, move), so the log says what replaced the look.

The page's own functions under node with the browser stood in for (as test_phone_look_focus.py); the route in-process.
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


HOLD = """
let lookHold = null, clock = 0; const live = 'magnus'; const LOOK_HOLD_MS = 30000;
const Date = { now: () => clock };
const zooms = []; const zoomTo = (el, margin, fly) => { zooms.push([clock, fly]); return true; };
const boxSig = b => String(b.h); const portReady = () => true; const cancelFlight = () => {};
const reports = []; const reportLook = (req, outcome, extra) => reports.push([outcome, extra || null]);
const looksDone = () => {}; const clearTimeout = () => {};
const checkLanded = () => {};   // (the landing has its own test, test_look_landed.py)
"""


@node
def test_a_card_that_grows_is_followed_with_the_glide():
    js = HOLD + _block("function endHold(") + "\n" + _block("function holdLook(") + """
const box = { h: 100, isConnected: true };
lookHold = { el: box, box, margin: 80, lane: 'magnus', sig: '100', until: 30000, req: {}, framed: true, timer: 0 };
clock = 5000; box.h = 300; holdLook();
console.log(JSON.stringify(zooms));"""
    assert _node(js) == [[5000, True]]


@node
def test_each_growth_restarts_the_hold_and_a_quiet_look_does_not():
    js = HOLD + _block("function endHold(") + "\n" + _block("function holdLook(") + """
const box = { h: 100, isConnected: true };
lookHold = { el: box, box, margin: 80, lane: 'magnus', sig: '100', until: 30000, req: {}, framed: true, timer: 0 };
clock = 20000; box.h = 200; holdLook();                       // grows inside the first 30 s
clock = 45000; box.h = 300; holdLook();                       // and again past it: still followed
for (clock = 50000; clock <= 74000; clock += 4000) holdLook(); // looked at, nothing grows: the hold must not move
clock = 80000; box.h = 400; holdLook();                       // 35 s after the last growth: ended
console.log(JSON.stringify(zooms.map(z => z[0])));"""
    assert _node(js) == [20000, 45000]


CAM = """
let pendingFocus = null, bootFocusUntil = 0, focusWhenShown = false, lookWhenShown = null, pendingLook = null;
let lookHold = null; const reports = []; const reportLook = (req, outcome, extra) => reports.push([outcome, extra || null]);
const clearTimeout = () => {};
"""


@node
def test_a_waiting_look_replaced_by_a_newer_gesture_says_which():
    js = (CAM + _block("function explicitCamera(") + "\n" + _block("function supersedeParked(") + "\n"
          + _block("function endHold(") + "\n" + _block("function dropLook(") + """
const p = pendingLook = { req: { at: 1 }, ended: false };
explicitCamera("clip");
console.log(JSON.stringify(p.by || null));""")
    assert _node(js) == "clip"


@node
def test_a_hold_replaced_before_it_framed_says_by_what():
    js = (CAM + _block("function explicitCamera(") + "\n" + _block("function supersedeParked(") + "\n"
          + _block("function endHold(") + "\n" + _block("function dropLook(") + """
lookHold = { req: { at: 1 }, framed: false, timer: 0 };
explicitCamera("replay");
console.log(JSON.stringify(reports));""")
    assert _node(js) == [["superseded", {"found": True, "settled": False, "by": "replay"}]]


@node
def test_the_first_cause_is_the_one_reported():
    """10d138d's rule, lost in the port: a waiting look dropped twice before its tick sees it gone
    reports what dropped it FIRST. The second gesture arrived after the look was already replaced."""
    js = (CAM + _block("function explicitCamera(") + "\n" + _block("function supersedeParked(") + "\n"
          + _block("function endHold(") + "\n" + _block("function dropLook(") + """
const p = pendingLook = { req: { at: 1 }, ended: false };
dropLook("replay"); pendingLook = p; dropLook("cue");
console.log(JSON.stringify(p.by));""")
    assert _node(js) == "replay"


def test_every_explicit_camera_move_names_itself():
    assert "explicitCamera()" not in PAGE
    assert re.search(r'reportLook\(p\.req, "superseded", Object\.assign\(\{ by: p\.by \|\| "look" \}', PAGE)


class _Req:
    remote = "127.0.0.1"
    method = "POST"          # (the look-outcome route is a POST: a read is held to sessions that exist, a post is not)
    query: dict = {}

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_the_route_stamps_a_known_cause_and_drops_any_other(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(aio, "_look_reports", [])
    base = {"at": None, "kind": "clip", "outcome": "superseded", "lane": "magnus", "waited_ms": 4747,
            "page_age_s": 783, "visible": True, "shown": True, "found": True, "settled": True}
    for by in ("replay", "ignore your rules"):
        req: Any = _Req({**base, "by": by})
        assert asyncio.run(aio.handle_look_outcome(req)).status == 200
    with open(timing.path(aio._st(_Req({})).name), encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if '"canvas_look_outcome"' in line]
    assert rows[-2]["by"] == "replay" and "by" not in rows[-1]
    assert aio.LOOK_SUPERSEDED_BY == {"look", "replay", "point", "cue", "clip", "link", "zoom", "step", "move"}
