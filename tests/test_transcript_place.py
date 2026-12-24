"""The transcript stays where he was: over a switch to another agent and back, and over the app coming back to the front.

JJ: "The transcript section in CB scrolls back up to the top when I switch screens on the phone". Two things change the
rows under him: the live agent changing hides and shows them, and a reconnect rebuilds all of them from /history. The
page's own functions run under node (skipped without it) over a stand-in log that lays rows out and, like the browser,
clamps the scroll when they get shorter. scripts/transcriptplace.py drives the real page.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

PAGE = (pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = PAGE.rindex("\n", 0, PAGE.index(f"function {name}(")) + 1
    return PAGE[start:PAGE.index("\n  }\n", start) + len("\n  }")]


def _line(start: str) -> str:
    assert PAGE.count(start) == 1, (PAGE.count(start), start)
    at = PAGE.index(start)
    return PAGE[at:PAGE.index("\n", at)]


# A log 200 high whose top edge is at 500 on the page. Rows know their lane; a row out of scope has no height. Every read
# of the scroll clamps it first, as the browser does when the content gets shorter: that clamp is the whole bug.
_SIM = r"""
const TOP = 500, frames = [];
const requestAnimationFrame = (fn) => frames.push(fn);
const settle = () => { while (frames.length) frames.shift()(); };
let rows = [], scroll = 0;
const high = (r) => (r.off ? 0 : r.h);
const total = () => rows.reduce((s, r) => s + high(r), 0);
const $log = { clientHeight: 200, hidden: false,
  get scrollHeight() { return Math.max(200, total()); },
  get scrollTop() { return scroll = Math.max(0, Math.min(scroll, $log.scrollHeight - $log.clientHeight)); },
  set scrollTop(v) { scroll = Math.max(0, Math.min(v, $log.scrollHeight - $log.clientHeight)); },
  getBoundingClientRect: () => ({ top: TOP }),
  querySelectorAll: () => rows.slice() };
function mkRow(id, lane, h) {
  const r = { dataset: { id: String(id), lane }, h: h || 40, off: false };
  r.classList = { contains: () => r.off, toggle: (c, on) => { r.off = on; } };
  r.remove = () => { rows = rows.filter((x) => x !== r); $log.scrollTop; };
  r.getBoundingClientRect = () => { let y = TOP - $log.scrollTop;
    for (const x of rows) { if (x === r) break; y += high(x); }
    return { top: y, bottom: y + high(r), height: high(r) }; };
  return r;
}
const rowsOf = (lane, from, n) => Array.from({ length: n }, (_, i) => ({ id: from + i, lane }));
const diag = {}, stored = {};
const localStorage = { getItem: (k) => (k in stored ? stored[k] : null), setItem: (k, v) => { stored[k] = v; } };
const document = { getElementById: () => null };
let lanes = ["atlas", "vega"], liveLane = "atlas", broadcastLane = "everyone", defaultLane = "atlas", activeSession = "main";
let bubblesMuted = false, insertingOlder = false, olderMaybe = false, logRows = [];
let server = [], older = [];
const withSession = (p) => p, tagView = () => "you", recolorRows = () => {}, stampHistory = () => {};
function paintReceipts() {}
async function fetch() { return { ok: true, status: 200, json: async () => ({ rows: server, more: older.length > 0 }) }; }
function addRow(tag, text, cls, id, lane) { const r = mkRow(id, lane); rows.push(r); scopeRow(r); if (!insertingOlder) scrollToEnd(); }
async function loadOlder() {
  if (!olderMaybe) return;
  const page = older.splice(-20), h0 = $log.scrollHeight;
  olderMaybe = older.length > 0;
  rows = [...page.map((h) => { const r = mkRow(h.id, h.lane); scopeRow(r); return r; }), ...rows];
  $log.scrollTop += $log.scrollHeight - h0;
}
function show(hist) { rows = hist.map((h) => mkRow(h.id, h.lane)); applyLogScope(); $log.scrollTop = 1e9; }
const go = (lane) => { liveLane = lane; applyLogScope(); settle(); };
// What he sees: the first row in view and how far down it sits, or "end".
const at = () => { if ($log.scrollHeight - $log.scrollTop - $log.clientHeight < 2) return "end";
  for (const r of rows) { const b = r.getBoundingClientRect(); if (b.height && b.bottom > TOP) return r.dataset.id + ":" + (b.top - TOP); } };
"""


def _run(steps: str):
    fns = "\n".join(_fn(n) for n in ("scrollToEnd", "logPlaceNow", "logPlaceRow", "goToLogPlace", "placeDivider",
                                     "logScopeView", "scopeRow", "getLogScope", "applyLogScope", "loadHistory", "saveLogPlace",
                                     "takeSavedLogPlace"))
    prog = (_SIM + _line("  const LOG_KEEP = ") + "\n" + _line("  var logView;") + "\n" + _line("  const LOG_PLACE_KEY = ") + "\nlet logPlaceSaved = null;\n" + fns
            + "\n(async () => {\n" + steps + "\n})().then((o) => console.log(JSON.stringify(o)));")
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog.replace("})().then", "return out;\n})().then")], capture_output=True, text=True,
                         timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


MIXED = "show([...rowsOf('atlas', 1, 60), ...rowsOf('vega', 100, 3)]);"


def test_the_newest_line_is_still_there_after_a_look_at_an_agent_with_little_to_show():
    assert _run(MIXED + "go('vega'); go('atlas'); const out = at();") == "end"


def test_a_place_he_scrolled_up_to_is_kept_over_the_same_trip_and_each_agent_keeps_its_own():
    out = _run("""
      show([...rowsOf('atlas', 1, 60), ...rowsOf('vega', 100, 60)]);
      $log.scrollTop = 410; const was = at();
      go('vega'); const first = at(); $log.scrollTop = 810; const vega = at();
      go('atlas'); const back = at(); go('vega');
      const out = { was, first, back, vega, vegaBack: at() };
    """)
    assert out["first"] == "end", "an agent he had not looked at opens at its newest line"
    assert out["back"] == out["was"] == "11:-10"
    assert out["vegaBack"] == out["vega"] == "120:-10"


def test_a_message_that_leaves_him_on_the_same_agent_moves_nothing():
    assert _run(MIXED + "$log.scrollTop = 410; applyLogScope(); applyLogScope(); settle(); const out = at();") == "11:-10"


@pytest.mark.parametrize("scrolled,want", [("", "end"), ("$log.scrollTop = 410;", "11:-10")])
def test_coming_back_to_the_app_rebuilds_the_log_and_leaves_him_where_he_was(scrolled, want):
    out = _run("""
      server = rowsOf('atlas', 1, 60); applyLogScope(); await loadHistory(); settle();
    """ + scrolled + """
      placeDivider(); await loadHistory(); placeDivider(); settle(); const out = at();
    """)
    assert out == want


def test_a_line_said_while_he_was_away_is_on_screen_if_he_was_at_the_end_and_moves_nothing_if_not():
    steps = """
      server = rowsOf('atlas', 1, 60); applyLogScope(); await loadHistory(); settle();
      %s
      server = rowsOf('atlas', 1, 61); await loadHistory(); settle(); const out = at();
    """
    assert _run(steps % "") == "end"
    assert _run(steps % "$log.scrollTop = 410;") == "11:-10"


def test_a_place_in_the_older_rows_he_had_loaded_is_found_again():
    out = _run("""
      older = rowsOf('atlas', 1, 40); server = rowsOf('atlas', 41, 60); applyLogScope(); await loadHistory(); settle();
      await loadOlder(); await loadOlder(); $log.scrollTop = 410; const was = at();
      older = rowsOf('atlas', 1, 40); await loadHistory(); settle(); const out = [was, at()];
    """)
    assert out == ["11:-10", "11:-10"]


def test_a_place_the_server_no_longer_has_ends_at_the_newest_line():
    out = _run("""
      server = rowsOf('atlas', 1, 60); applyLogScope(); await loadHistory(); settle(); $log.scrollTop = 410;
      server = rowsOf('atlas', 200, 60); await loadHistory(); settle(); const out = at();
    """)
    assert out == "end"


def test_another_conversation_opens_at_its_newest_line():
    out = _run("""
      server = rowsOf('atlas', 1, 60); applyLogScope(); await loadHistory(); settle(); $log.scrollTop = 410;
      activeSession = "other"; await loadHistory(); settle(); const out = at();
    """)
    assert out == "end"


def test_another_conversation_keeps_no_place_from_the_last_one():
    """Its turns are numbered from 0 again, so a saved row id would name some other line."""
    out = _run("""
      server = [...rowsOf('atlas', 1, 60), ...rowsOf('vega', 100, 60)]; applyLogScope(); await loadHistory(); settle();
      $log.scrollTop = 410; go('vega'); const out = [];
      activeSession = "other"; await loadHistory(); settle(); go('atlas'); out.push(at());
    """)
    assert out == ["end"]


def test_an_agent_reading_a_turn_does_not_pull_him_to_the_end():
    assert _run(MIXED + "$log.scrollTop = 410; placeDivider(); settle(); const out = at();") == "11:-10"
    assert _run(MIXED + "placeDivider(); settle(); const out = at();") == "end"


# The page goes away and a new one starts: what it saved is all that is left.
_RELOAD = """
      server = rowsOf('atlas', 1, 60); applyLogScope(); await loadHistory(); settle(); %s saveLogPlace();
      const kept = JSON.parse(stored[LOG_PLACE_KEY]); logView = undefined; rows = []; scroll = 0; logPlaceSaved = kept;
      %s applyLogScope(); await loadHistory(); settle(); const out = at();
"""


@pytest.mark.parametrize("scrolled,meanwhile,want", [
    ("$log.scrollTop = 410;", "", "11:-10"),
    ("", "", "end"),
    ("$log.scrollTop = 410;", "kept.at -= LOG_PLACE_MS;", "end"),
    ("$log.scrollTop = 410;", "activeSession = 'other';", "end"),
    ("$log.scrollTop = 410;", "liveLane = 'vega'; server = rowsOf('vega', 1, 60);", "end"),
    ("$log.scrollTop = 410;", "kept.place.off = 'x';", "end"),
])
def test_a_page_started_again_puts_him_back_where_he_was(scrolled, meanwhile, want):
    assert _run(_RELOAD % (scrolled, meanwhile)) == want


def test_a_page_that_starts_on_another_agent_finds_his_place_when_it_reaches_the_one_he_was_on():
    out = _run("server = [...rowsOf('atlas', 1, 60), ...rowsOf('vega', 100, 60)];"
               + (_RELOAD % ("$log.scrollTop = 410;", "liveLane = 'vega';")).replace("server = rowsOf('atlas', 1, 60);", "")
               + "go('atlas'); await loadHistory(); settle(); const then = [out, at()]; return then;")
    assert out == ["end", "11:-10"]


def test_a_saved_place_is_used_once():
    out = _run(_RELOAD % ("$log.scrollTop = 410;", "") + "$log.scrollTop = 1e9; await loadHistory(); settle();"
               " out2 = at();".replace("out2 = at();", "const out2 = [out, at()];") + " return out2;")
    assert out == ["11:-10", "end"]


def test_a_page_that_never_showed_a_conversation_saves_nothing_over_the_place():
    assert _run("saveLogPlace(); const out = LOG_PLACE_KEY in stored;") is False


def test_a_message_that_leaves_him_on_the_same_agent_does_not_finish_a_small_scroll_for_him():
    """Near the end counts as at it when the log changes; nothing changed here."""
    out = _run(MIXED + "$log.scrollTop -= 40; const was = at(); applyLogScope(); settle(); const out = [was, at()];")
    assert out[0] == out[1] != "end"


def test_a_receipt_that_makes_the_last_line_taller_does_not_push_it_out_of_view():
    steps = "paintReceipts = () => { rows[rows.length - 1].h += 30; };"
    assert _run("show(rowsOf('atlas', 1, 60));" + steps + "placeDivider(); settle(); const out = at();") == "end"


def test_a_place_whose_row_is_now_another_agents_ends_at_the_newest_line():
    out = _run("""
      server = rowsOf('atlas', 1, 60); applyLogScope(); await loadHistory(); settle(); $log.scrollTop = 410;
      server = [...rowsOf('vega', 1, 20), ...rowsOf('atlas', 21, 60)]; await loadHistory(); settle(); const out = at();
    """)
    assert out == "end"


def test_a_place_used_once_is_not_waiting_when_he_comes_back_from_another_conversation():
    out = _run((_RELOAD % ("$log.scrollTop = 410;", "")) + """
      for (const s of ['other', 'main']) { activeSession = s; await loadHistory(); settle(); }
      const then = [out, at()]; return then;
    """)
    assert out == ["11:-10", "end"]
