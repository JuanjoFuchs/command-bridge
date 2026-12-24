"""The open text box hides nothing: the room it takes is measured, and the page ends above it.

JJ: "The input box on CB covers other things". The page's functions run under node (skipped without it); the page itself
is measured in a browser by scripts/typebox.py, whose judgment is tested here on made-up measurements.
"""
import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _between(start: str, end: str) -> str:
    assert PAGE.count(start) == 1, (PAGE.count(start), start)
    at = PAGE.index(start)
    return PAGE[at:PAGE.index(end, at)]


def _rule(selector: str) -> str:
    """The body of the one CSS rule whose selector starts a line as written here."""
    return _between("\n  " + selector + " {", "}")


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


# The page's own block, from the measuring to the box opening and closing, on a page that records what it is told.
_SIM = """
const vars = {}, events = {}, observed = [];
let resizes = 0;
const window = { innerHeight: 740, addEventListener: (k, fn) => { (events[k] = events[k] || []).push(fn); },
  dispatchEvent: (e) => { resizes++; for (const fn of events[e.type] || []) fn(); } };
class Event { constructor(type) { this.type = type; } }
class ResizeObserver { constructor(fn) { this.fn = fn; } observe(el) { observed.push([el, this.fn]); } }
const document = { documentElement: { style: { setProperty: (k, v) => { vars[k] = v; } } } };
const $typebox = { hidden: true, high: 50,
  getBoundingClientRect() { return { top: this.hidden ? 0 : window.innerHeight - 8 - this.high }; } };
const $typebtn = { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, focus() {} };
const $typein = { focus() {} };
function setTypeState() {}
const NEAR_END_PX = 80;
const $log = { hidden: false, scrollTop: 800, scrollHeight: 1000, clientHeight: 200, on: {},
  addEventListener(k, fn) { this.on[k] = fn; } };
const observe = (el) => { for (const [seen, fn] of observed) if (seen === el) fn(); };
"""


def _sim(steps: str):
    return _node(_SIM + _between("  const TYPE_GAP = ", "  // THE SEND BUTTON IS HELD") + steps)


@needs_node
def test_opening_the_box_makes_room_for_it_and_closing_gives_the_room_back():
    got = _sim("""
      setTypeOpen(true); const open = vars["--type-h"], told = resizes;
      $typebox.high = 80; observe($typebox); const taller = vars["--type-h"];
      setTypeOpen(false);
      console.log(JSON.stringify({ open, told, taller, closed: vars["--type-h"] }));
    """)
    assert got == {"open": "64px", "told": 1, "taller": "94px", "closed": "0px"}


@needs_node
def test_the_room_is_the_same_with_the_keyboard_up_and_is_announced_only_when_it_changes():
    """A resize that changes nothing must not answer with another: the sync listens for the event it sends."""
    got = _sim("""
      setTypeOpen(true); window.innerHeight = 410; window.dispatchEvent(new Event("resize"));
      console.log(JSON.stringify({ room: vars["--type-h"], resizes }));
    """)
    assert got == {"room": "64px", "resizes": 2}, "the box's own announcement, and the keyboard's"


@needs_node
def test_a_transcript_at_its_end_stays_there_when_it_gets_shorter_and_one_he_scrolled_up_does_not_move():
    got = _sim("""
      $log.on.scroll(); $log.clientHeight = 100; observe($log); const end = $log.scrollTop;
      $log.scrollTop = 300; $log.on.scroll(); $log.clientHeight = 60; observe($log); const read = $log.scrollTop;
      $log.scrollTop = 940; $log.on.scroll(); $log.hidden = true; observe($log);
      console.log(JSON.stringify({ end, read, folded: $log.scrollTop }));
    """)
    assert got == {"end": 1000, "read": 300, "folded": 940}


def test_what_reaches_the_bottom_of_the_page_stops_above_the_box():
    heights = re.findall(r"height:calc\((100d?vh) - var\(--type-h, 0px\)\)", _rule("body"))
    assert heights == ["100vh", "100dvh"]
    assert "inset:0 0 var(--type-h, 0px) 0" in _rule("body.sharing.fleet #stage")
    assert "bottom:calc(var(--type-h, 0px) + 64px)" in _rule("#heardbubble")


def test_what_became_of_his_line_is_inside_the_box_and_sending_shares_the_inputs_row():
    assert "position" not in _rule("#typestate"), "in the box's own flow, so the box's height counts it"
    assert "flex:1 0 100%" in _rule("#typestate")
    assert "flex:0 0 auto" in _rule('#typebox:has(#typesend[aria-busy="true"]) #typestate')


@needs_node
@pytest.mark.parametrize("stage_bottom,log_top,want", [(740, 486, 254), (680, 426, 254)])
def test_the_view_measures_a_phones_transcript_from_the_views_own_bottom(stage_bottom, log_top, want):
    """The view ends above an open box, so the transcript over it is measured from there, not from the window's edge."""
    fn = _between("  function glassParts() {", "\n  const glassNow")
    got = _node("""
      const rect = (top, bottom) => ({ getBoundingClientRect: () => ({ top, bottom, left: 0 }) });
      const els = { head: rect(0, 44), stage: rect(0, %d) };
      const document = { getElementById: (id) => els[id], body: { classList: { contains: (c) => c !== "wvtree" } } };
      const window = { innerWidth: 360, innerHeight: 740 }, wvBand = () => true, wvTop = () => 40;
      const $log = { hidden: false, offsetParent: {}, ...rect(%d, 0) };
    """ % (stage_bottom, log_top) + fn + "\nconsole.log(JSON.stringify(glassParts()));")
    assert got["logBottom"] == want


def _harness(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("cb_typebox_harness", ROOT / "scripts" / "typebox.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "cb_typebox_harness", mod)
    spec.loader.exec_module(mod)
    return mod


def _measured(**over) -> dict:
    part = lambda name, bottom: {"name": name, "top": 0, "bottom": bottom, "left": 0, "right": 360, "w": 360, "h": bottom}  # noqa: E731
    m = {"winH": 410, "box": {"top": 352, "bottom": 402, "left": 8, "right": 352, "w": 344, "h": 50}, "state": "",
         "parts": [part("#head", 44), part("#stage", 346), part("#typebtn", 40)],
         "logTop": 220, "logBottom": 346, "logShown": True, "rows": 12, "lastBottom": 338, "bodyH": 346}
    m.update(over)
    return m


def test_the_browser_check_names_each_thing_the_box_hides(monkeypatch):
    problems = _harness(monkeypatch).problems
    assert problems(_measured(), True) == []
    covered = _measured()
    covered["parts"][1]["bottom"] = 410
    assert any("#stage" in f for f in problems(covered, True))
    assert any("newest row" in f for f in problems(_measured(lastBottom=400), True)), "scrolled under the fold"
    assert any("newest row" in f for f in problems(_measured(lastBottom=200), True)), "scrolled off the top"
    assert problems(_measured(lastBottom=400), False) == [], "a folded transcript has no newest row to show"


def test_the_browser_check_never_passes_having_measured_nothing(monkeypatch):
    problems = _harness(monkeypatch).problems
    assert problems(_measured(parts=[]), False)
    assert problems(_measured(rows=0), True) and problems(_measured(logShown=False), True)
    assert problems(_measured(box={"top": 0, "bottom": 0, "left": 0, "right": 0, "w": 0, "h": 0}), False), "never opened"
    assert problems(_measured(box={"top": 380, "bottom": 440, "left": 8, "right": 352, "w": 344, "h": 60}), False)
