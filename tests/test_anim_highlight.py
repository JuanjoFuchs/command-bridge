"""A point reaches INSIDE an animation: the frame lights the element it names (vela's design, approved 2026-11-19 15:38).

Why: on 2026-11-19 at 15:01 magnus narrated the stack animation with [point:#v3-mic] marks and nothing lit, because a
selector cannot reach into a sandboxed iframe. JJ: "You are not highlighting. I would like you to highlight.
Can you highlight in animations?" The fix that night made every stop a BEAT, which also moves the clock. This is the
general one: an animation may declare what it can light, and a point at that name lights it without touching time.

The contract, opt in, beside `window.beats`:
  window.highlights = ["mic", "server", ...]     short names the file can light
  window.highlight(name | null)                  light one, or clear; seek(t) keeps drawing, so the flow keeps moving

Three halves, all light here (node for the driver, in-process for the server; the page's resolution is in
tests/test_anim_highlight_page.py, a browser run):
  1. ANIM_DRIVER checks the contract at load and lists the names in its ok message; missing is not an error. A
     {cbAnim: "highlight", name} message from the page calls window.highlight and re-seeks the current t so it paints
     now; only declared names pass; a throw clears it and is reported once. Nothing else from the frame is trusted.
  2. /rendered carries the declared names onto the frame, so the server knows them.
  3. A point or a cue mark that reaches into an animation says what happened in its result (`inside`): the name it
     lights, or why not (not_declared, no_highlight_api, not_loaded) with the names it could have used, so an agent
     learns instead of narrating to nothing.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

from command_bridge.canvas import server as canvas

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANVAS = (ROOT / "command_bridge" / "canvas" / "page.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


# ---- 1. the driver, under node ---------------------------------------------------------------------

def _driver_js() -> str:
    m = re.search(r'const ANIM_DRIVER = ("<script>.*?<" \+ "/script>");', CANVAS, re.S)
    assert m, "no ANIM_DRIVER in canvas/page.py"
    return m.group(1)


def _run(file_js: str, after_load: str = "") -> dict:
    """Run ANIM_DRIVER in a fake frame whose own script is `file_js`; fire load; run `after_load` (which may call
    `fromParent(msg)` / `fromElsewhere(msg)` and `tick(ms)`); return what was posted and what the file recorded."""
    prog = r"""
const posted = [], listeners = {}, calls = [];
let rafs = [];
globalThis.window = globalThis;
let clock = 0;
globalThis.performance = { now: () => clock };
const docEl = { scrollWidth: 100, scrollHeight: 100, clientWidth: 100, clientHeight: 100, style: {} };
globalThis.document = { documentElement: docEl, body: { style: {} } };
const PARENT = { postMessage: (m) => posted.push(m) };
globalThis.parent = PARENT;
globalThis.addEventListener = (t, f) => { (listeners[t] = listeners[t] || []).push(f); };
globalThis.requestAnimationFrame = (f) => { rafs.push(f); return rafs.length; };
globalThis.ResizeObserver = class { observe() {} };
globalThis.duration = 10;
globalThis.seek = (t) => calls.push(["seek", Math.round(t * 1000) / 1000]);
%s
const fromParent = (data) => (listeners.message || []).forEach(f => f({ source: PARENT, data }));
const fromElsewhere = (data) => (listeners.message || []).forEach(f => f({ source: {}, data }));
const tick = (ms) => { clock += ms; const q = rafs; rafs = []; q.forEach(f => f(clock)); };
const html = %s;
(0, eval)(html.replace(/^<script>/, "").replace(/<\/script>$/, ""));
(listeners.load || []).forEach(f => f());
%s
process.stdout.write(JSON.stringify({ posted, calls }));
""" % (file_js, _driver_js(), after_load)
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


LIGHTS = """
globalThis.highlights = ["mic", "server"];
globalThis.highlight = (n) => calls.push(["highlight", n]);
"""


def _ok(out: dict) -> dict:
    oks = [m for m in out["posted"] if m.get("ok")]
    assert len(oks) == 1, out
    return oks[0]


@needs_node
def test_the_ok_message_lists_what_the_file_can_light():
    assert _ok(_run(LIGHTS))["highlights"] == ["mic", "server"]


@needs_node
def test_a_file_without_the_api_still_plays_and_says_it_has_none():
    out = _run("")
    ok = _ok(out)
    assert ok["highlights"] is None, ok              # null: no API, as opposed to an empty list
    assert not [m for m in out["posted"] if m.get("error")], out


@pytest.mark.parametrize("bad, why", [
    ('globalThis.highlights = ["mic"];', "highlights without a highlight() function"),
    ('globalThis.highlights = "mic"; globalThis.highlight = () => {};', "highlights is not an array"),
    ('globalThis.highlights = ["mic", 3]; globalThis.highlight = () => {};', "a name is not a string"),
    ('globalThis.highlights = ["has space"]; globalThis.highlight = () => {};', "a name is not a short name"),
])
@needs_node
def test_a_broken_declaration_is_a_render_error_the_agent_hears(bad, why):
    out = _run(bad)
    errs = [m["error"] for m in out["posted"] if m.get("error")]
    assert errs and "highlight" in errs[0], (why, out)


@needs_node
def test_the_page_lights_a_declared_name_and_the_frame_repaints_at_the_current_time():
    out = _run(LIGHTS, after_load="tick(16); tick(2000); fromParent({cbAnim: 'highlight', name: 'mic'});")
    hi = [c for c in out["calls"] if c[0] == "highlight"]
    assert hi == [["highlight", "mic"]], out["calls"]
    # Repainted right away at the clock's current t (about 2 s), not at 0 and not on the next frame only.
    last = out["calls"][-1]
    assert last[0] == "seek" and 1.9 <= last[1] <= 2.1, out["calls"]


@needs_node
def test_null_clears_it():
    out = _run(LIGHTS, after_load="fromParent({cbAnim: 'highlight', name: 'mic'}); fromParent({cbAnim: 'highlight', name: null});")
    assert [c[1] for c in out["calls"] if c[0] == "highlight"] == ["mic", None], out["calls"]


@needs_node
def test_a_name_the_file_did_not_declare_never_reaches_it():
    out = _run(LIGHTS, after_load="fromParent({cbAnim: 'highlight', name: 'kokoro'});")
    assert not [c for c in out["calls"] if c[0] == "highlight"], out["calls"]


@needs_node
def test_only_the_page_can_ask():
    out = _run(LIGHTS, after_load="fromElsewhere({cbAnim: 'highlight', name: 'mic'});")
    assert not [c for c in out["calls"] if c[0] == "highlight"], out["calls"]


@needs_node
def test_a_file_without_the_api_ignores_the_message():
    out = _run("", after_load="fromParent({cbAnim: 'highlight', name: 'mic'});")
    assert not [m for m in out["posted"] if m.get("error") or m.get("highlightError")], out


@needs_node
def test_a_throw_clears_the_highlight_and_is_reported_once():
    throws = """
globalThis.highlights = ["mic"];
globalThis.highlight = (n) => { calls.push(["highlight", n]); if (n) throw new Error("boom"); };
"""
    out = _run(throws, after_load="fromParent({cbAnim: 'highlight', name: 'mic'}); fromParent({cbAnim: 'highlight', name: 'mic'});")
    reported = [m for m in out["posted"] if m.get("highlightError")]
    assert len(reported) == 1 and "boom" in reported[0]["highlightError"], out["posted"]
    assert ["highlight", None] in out["calls"], out["calls"]   # cleared after the throw


@needs_node
def test_a_beat_still_works_beside_a_highlight():
    both = LIGHTS + "globalThis.beats = { mic: 2 };"
    out = _run(both, after_load="fromParent({cbAnim: 'beat', name: 'mic'}); tick(16);")
    assert _ok(out)["beats"] == ["mic"]
    seeks = [c[1] for c in out["calls"] if c[0] == "seek"]
    assert seeks and abs(seeks[-1] - 2.0) < 0.05, out["calls"]


# ---- 2 and 3. the server: what the page reported, and what a point says ----------------------------

LANE = "_hl"


@pytest.fixture
def lane():
    canvas.set_live(LANE)
    canvas.apply("/frame", {"id": "stack", "kind": "anim", "lane": LANE, "file": "stack.anim.html",
                            "content": '<div id="v3-mic"></div><script>window.highlights=["mic","server"];'
                                       'window.beats={"mic":2}</script>'})
    canvas.apply("/frame", {"id": "plain", "kind": "anim", "lane": LANE, "file": "plain.anim.html",
                            "content": '<div id="dot"></div>'})
    yield LANE
    canvas.state().lanes.pop(LANE, None)
    canvas.state().point.pop(LANE, None)


def _rendered(fid: str, highlights, beats=()):
    return canvas.apply("/rendered", {"lane": LANE, "id": fid, "error": None,
                                      "highlights": highlights, "beats": list(beats)})


def test_the_page_report_puts_the_names_on_the_frame(lane):
    code, _ = _rendered("stack", ["mic", "server"], ["mic"])
    assert code == 200
    f = canvas.state().lanes[LANE]["stack"]
    assert f["highlights"] == ["mic", "server"] and f["beats"] == ["mic"]


def test_the_report_keeps_only_short_names_and_caps_them(lane):
    _rendered("stack", ["ok", "has space", 3, "x" * 200] + ["n%d" % i for i in range(200)])
    names = canvas.state().lanes[LANE]["stack"]["highlights"]
    assert names[0] == "ok" and "has space" not in names and 3 not in names
    assert all(len(n) <= 40 for n in names) and len(names) <= 64


def test_a_scoped_point_at_a_declared_name_says_it_lights_it(lane):
    _rendered("stack", ["mic", "server"], ["mic"])
    code, out = canvas.apply("/point", {"selector": "stack:server", "lane": LANE})
    assert code == 200 and out["inside"] == {"frame": "stack", "highlight": "server", "beat": False}, out


def test_a_name_that_is_both_a_beat_and_a_highlight_does_both(lane):
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": "stack:mic", "lane": LANE})
    assert out["inside"] == {"frame": "stack", "highlight": "mic", "beat": True}, out


def test_an_undeclared_name_says_why_and_lists_what_it_could_use(lane):
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": "stack:kokoro", "lane": LANE})
    assert out["inside"]["reason"] == "not_declared", out
    assert out["inside"]["highlights"] == ["mic", "server"] and out["inside"]["beats"] == ["mic"]


def test_a_frame_with_no_api_says_so(lane):
    _rendered("plain", None)
    _, out = canvas.apply("/point", {"selector": "plain:dot", "lane": LANE})
    assert out["inside"]["reason"] == "no_highlight_api", out


def test_a_frame_the_page_has_not_reported_says_not_loaded(lane):
    _, out = canvas.apply("/point", {"selector": "stack:mic", "lane": LANE})
    assert out["inside"]["reason"] == "not_loaded", out


def test_an_unscoped_name_found_only_inside_an_animation_is_looked_up_there(lane):
    # magnus's #v3-mic: the id is in the file's source, so the point was accepted, and lit nothing in particular.
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": "#v3-mic", "lane": LANE})
    assert out["inside"]["reason"] == "not_declared" and out["inside"]["frame"] == "stack", out
    _, out = canvas.apply("/point", {"selector": "#server", "lane": LANE})
    assert out["inside"] == {"frame": "stack", "highlight": "server", "beat": False}, out


def test_a_name_on_an_ordinary_frame_says_nothing_about_animations(lane):
    canvas.apply("/frame", {"id": "notes", "kind": "html", "lane": LANE, "content": '<p id="mic">mic</p>'})
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": "#mic", "lane": LANE})
    assert "inside" not in out, out          # the DOM wins: the page lights the <p>, not the animation


def test_a_name_two_animations_declare_names_both(lane):
    # The page prefers the focused one, which the server does not know, so it names the other too.
    canvas.apply("/frame", {"id": "stack2", "kind": "anim", "lane": LANE, "file": "stack2.anim.html",
                            "content": "<script>window.highlights=['server']</script>"})
    _rendered("stack", ["mic", "server"], ["mic"])
    _rendered("stack2", ["server"])
    _, out = canvas.apply("/point", {"selector": "#server", "lane": LANE})
    assert out["inside"]["highlight"] == "server" and out["inside"]["frame"] == "stack", out
    assert out["inside"]["also_in"] == ["stack2"], out


# The DOM wins only when the page's DOM would really answer the name: an element id or alias, a mermaid node, an arrow
# label. Prose that merely contains the word does not (mizar on a1e7cc4: "the mic is on" silenced the report while the
# page lit `mic` inside the animation).
@pytest.mark.parametrize("kind, content", [
    ("markdown", "The mic is on, and the microphone works."),
    ("html", "<p>the mic is on</p>"),
    ("mermaid", "flowchart LR\n  a[the mic] --> b[speaker]"),
])
def test_prose_that_only_mentions_the_name_does_not_stop_the_report(lane, kind, content):
    canvas.apply("/frame", {"id": "notes", "kind": kind, "lane": LANE, "content": content})
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": "#mic", "lane": LANE})
    assert out.get("inside") == {"frame": "stack", "highlight": "mic", "beat": True}, out


# The page's own lookups are case-sensitive (querySelector, and findIn's id, alias and mermaid-node matches), so an
# element that differs only in case does not answer the name there, and must not silence the report here (mizar on
# afccd6f). An arrow label is matched case-insensitively on both sides (messageEls lowercases).
@pytest.mark.parametrize("kind, content, sel", [
    ("html", '<div id="Mic">x</div>', "#mic"),
    ("html", '<g data-id="MIC">x</g>', "#mic"),
    ("html", '<p class="MIC">x</p>', ".mic"),
    ("mermaid", "flowchart LR\n  Mic[Microphone] --> srv", "#mic"),
])
def test_an_element_that_differs_only_in_case_does_not_answer(lane, kind, content, sel):
    canvas.apply("/frame", {"id": "notes", "kind": kind, "lane": LANE, "content": content})
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": sel, "lane": LANE})
    assert out.get("inside") == {"frame": "stack", "highlight": "mic", "beat": True}, (content, out)


def test_an_arrow_label_matches_in_any_case(lane):
    canvas.apply("/frame", {"id": "notes", "kind": "mermaid", "lane": LANE, "content": "sequenceDiagram\n  A->>B: Send to MIC"})
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": "#mic", "lane": LANE})
    assert "inside" not in out, out


@pytest.mark.parametrize("kind, content", [
    ("html", '<div id="mic-box">x</div>'),                     # an id that contains it (the page's substring tier)
    ("html", '<g data-id="mic">x</g>'),                        # an alias
    ("svg", "<svg><rect id='mic'/></svg>"),
    ("mermaid", "flowchart LR\n  mic[Microphone] --> srv"),    # a node id
    ("mermaid", "sequenceDiagram\n  A->>B: send to mic"),      # an arrow label the page matches
])
def test_an_element_the_page_would_light_still_wins(lane, kind, content):
    canvas.apply("/frame", {"id": "notes", "kind": kind, "lane": LANE, "content": content})
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": "#mic", "lane": LANE})
    assert "inside" not in out, (kind, content, out)


def test_a_point_at_the_frame_itself_or_a_clear_says_nothing(lane):
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/point", {"selector": "stack", "lane": LANE})
    assert "inside" not in out
    _, out = canvas.apply("/point", {"selector": "", "lane": LANE})
    assert "inside" not in out


def test_each_cue_mark_that_reaches_inside_says_what_it_did(lane):
    _rendered("stack", ["mic", "server"], ["mic"])
    _, out = canvas.apply("/cue", {"text": "the mic [point:stack:mic] then nothing [point:stack:kokoro]",
                                   "lane": LANE, "seconds": 3})
    inside = [m.get("inside") for m in out["marks"]]
    assert inside[0] == {"frame": "stack", "highlight": "mic", "beat": True}, out["marks"]
    assert inside[1]["reason"] == "not_declared", out["marks"]


def test_the_timing_log_stamps_why(lane, monkeypatch):
    from command_bridge import timing
    stamps = []
    monkeypatch.setattr(timing, "stamp", lambda name, event, **kw: stamps.append((event, kw)))
    st = canvas.state()
    monkeypatch.setattr(st, "name", "main", raising=False)
    _rendered("stack", ["mic", "server"], ["mic"])
    canvas.apply("/point", {"selector": "stack:kokoro", "lane": LANE})
    got = [kw for ev, kw in stamps if ev == "canvas_point_inside"]
    assert got and got[-1]["reason"] == "not_declared" and got[-1]["frame"] == "stack", stamps
