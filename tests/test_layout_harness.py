"""`scripts/layout.py` survives a page that rebuilt its transcript, and its fixture is real history.

The 740x360 case crashed the whole sweep on 2026-11-10 with `Cannot read properties of undefined
(reading 'getBoundingClientRect')`: the page rebuilds #log from `/history` on every socket connect,
removing every row first, so when the connect landed after the harness's fixed 700 ms its appended
fixture rows were wiped and MEASURE read the last row of nothing. The fixture is now served AS
`/history`, the harness waits for the rows, and an empty log is a reported finding, not a crash.

No browser here: MEASURE runs under node against a stub document, `problems()` is pure, and the
fixture's shape is checked against what the server's own `transcript_history` sends.
"""
import importlib.util
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import server

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("layout_harness", ROOT / "scripts" / "layout.py")
assert _spec and _spec.loader
layout = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(layout)

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")

# A document with every element MEASURE asks for, and a #log holding `rows` rows.
_STUB = r"""
const box = { x: 0, y: 0, width: 300, height: 44, top: 0, right: 300, bottom: 44 };
const el = (extra) => {
  const e = Object.assign({ hidden: false, getBoundingClientRect: () => box,
    classList: { contains: () => false }, closest: () => null,
    querySelectorAll: () => [], scrollHeight: 0, scrollTop: 0, clientHeight: 0 }, extra || {});
  if (!e.contains) e.contains = (o) => o === e;
  return e;
};
const ROWS = Array.from({ length: __ROWS__ }, () => el());
const els = { log: el({ querySelectorAll: (q) => (q === '.row' ? ROWS : []) }) };
const document = {
  getElementById: (id) => els[id] || (els[id] = el()),
  querySelector: () => null, querySelectorAll: () => [],
  body: { scrollHeight: 360, scrollWidth: 740, classList: { contains: () => false } },
  // The hit test MEASURE's tapHeight walks down each control (mizar's triage, vela 10:26, items 4+5): #mute is
  // drawn 44 px tall, and its tap area is 60 px (y -10..49), so a reading of 60 can only come from the hit test.
  elementFromPoint: (x, y) => (y >= -10 && y < 50 ? document.getElementById('mute') : el()),
};
const window = { innerWidth: 740, innerHeight: 360 };
const getComputedStyle = () => ({ display: 'block' });
"""


def _measure(rows: int) -> dict:
    assert NODE is not None
    prog = _STUB.replace("__ROWS__", str(rows)) + "\nprocess.stdout.write(JSON.stringify((" + layout.MEASURE + ")()));"
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr.strip().splitlines()[-1] if out.stderr else out
    return json.loads(out.stdout)


@needs_node
def test_measure_reports_an_empty_transcript_instead_of_crashing():
    m = _measure(0)
    assert m["rowCount"] == 0 and m["lastRowBottom"] is None


@needs_node
def test_measure_still_reads_the_last_row_when_there_is_one():
    m = _measure(len(layout.FIXTURE_HISTORY))
    assert m["rowCount"] == 12 and m["lastRowBottom"] == 44


@needs_node
def test_the_tap_height_is_read_from_the_hit_test_not_the_drawn_box():
    """tapHeight counts the px down #mute's centre line where elementFromPoint lands on it: 60 here, around a box
    drawn 44 tall (JJ: the spot you can tap, not how it looks). The pills read their drawn box."""
    m = _measure(len(layout.FIXTURE_HISTORY))
    assert m["muteTouchHeight"] == 60, m


def _measure_appver(v_extra: str, parent_extra: str) -> list:
    """MEASURE's appVer for one #appver inside a clipping parent, under the stub document."""
    assert NODE is not None
    stub = _STUB.replace("__ROWS__", "0").replace(
        "querySelector: () => null, querySelectorAll: () => [],",
        "querySelector: () => null, querySelectorAll: (q) => (q.includes('appver') ? [APPVER] : []),")
    stub += ("\nconst PARENT = Object.assign(el(), {" + parent_extra + "});"
             "\nconst APPVER = Object.assign(el(), { parentElement: PARENT, textContent: 'v0.9.3 · home', "
             + v_extra + "});"
             "\nconst getComputedStyle2 = getComputedStyle;")
    stub = stub.replace("const getComputedStyle = () => ({ display: 'block' });",
                        "const getComputedStyle = (e) => ({ display: 'block', overflow: e && e.clip ? 'hidden' : 'visible' });")
    prog = stub + "\nprocess.stdout.write(JSON.stringify((" + layout.MEASURE + ")().appVer));"
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr.strip().splitlines()[-1] if out.stderr else out
    return json.loads(out.stdout)


@needs_node
def test_measure_finds_the_version_cut_by_its_clipping_title_cell():
    # The title cell clips (overflow hidden) at 30 px; the version line inside it is 90 px wide.
    cut = _measure_appver(
        "getBoundingClientRect: () => ({ left: 40, right: 130, width: 90, top: 0, bottom: 10 }),"
        " scrollWidth: 90, clientWidth: 90",
        "clip: true, getBoundingClientRect: () => ({ left: 40, right: 70, width: 30, top: 0, bottom: 44 })")
    assert cut == [{"shown": True, "cut": True, "text": "v0.9.3 · home", "w": 90}]
    # Text wider than its own box is cut too, even under a parent that does not clip.
    over = _measure_appver(
        "getBoundingClientRect: () => ({ left: 40, right: 70, width: 30, top: 0, bottom: 10 }),"
        " scrollWidth: 90, clientWidth: 30", "")
    assert over[0]["cut"] is True
    whole = _measure_appver(
        "getBoundingClientRect: () => ({ left: 40, right: 130, width: 90, top: 0, bottom: 10 }),"
        " scrollWidth: 90, clientWidth: 90",
        "clip: true, getBoundingClientRect: () => ({ left: 0, right: 300, width: 300, top: 0, bottom: 44 })")
    assert whole[0]["cut"] is False
    hidden = _measure_appver("hidden: true", "")
    assert hidden == [{"shown": False}]


def test_the_app_version_line_must_be_shown_somewhere_and_whole():
    ok = [{"shown": True, "cut": False, "text": "v0.9.3 · home", "w": 90}]
    assert layout.problems(_clean(app=True, appVer=ok)) == []
    assert any("shown nowhere" in f for f in layout.problems(_clean(app=True, appVer=[{"shown": False}])))
    cut = [{"shown": True, "cut": True, "text": "v0.9.3 · home", "w": 30}]
    assert any("is cut off" in f for f in layout.problems(_clean(app=True, appVer=cut)))
    # Moved to another place, whole there, with the bar's copy hidden: fine.
    assert layout.problems(_clean(app=True, appVer=[{"shown": False}] + ok)) == []
    # Outside the app the line is not shown at all, and that is right.
    assert layout.problems(_clean(appVer=[{"shown": False}])) == []


def test_the_harness_takes_only_a_command_bridge_scratch_port(monkeypatch, capsys):
    assert layout.PORT in layout.SCRATCH_PORTS and layout.SCRATCH_PORTS == range(8810, 8820)
    monkeypatch.setattr("sys.argv", ["layout.py", "--port", "8794"])     # inside TNI's test ports
    assert layout.main() == 2
    assert "port_outside_scratch" in capsys.readouterr().out


def test_a_bar_that_keeps_re_placing_itself_on_an_idle_page_fails():
    ok = [{"shown": True, "cut": False, "text": "v0.9.3 · home", "w": 90}]
    assert layout.problems(_clean(app=True, appVer=ok, placeHeadIdle=0)) == []
    assert layout.problems(_clean(app=True, appVer=ok, placeHeadIdle=layout.IDLE_PLACES_MAX)) == []
    found = layout.problems(_clean(app=True, appVer=ok, placeHeadIdle=40))
    assert any("re-placed itself 40 times" in f for f in found), found


def test_top_bar_controls_lying_on_each_other_fail():
    assert layout.problems(_clean(headOverlaps=[])) == []
    found = layout.problems(_clean(headOverlaps=[["repolayout", "power", 30]]))
    assert any("repolayout and power lie on each other (30 px)" in f for f in found), found


@needs_node
def test_measure_finds_two_header_boxes_that_overlap():
    assert NODE is not None
    stub = _STUB.replace("__ROWS__", "0")
    stub = stub.replace("getElementById: (id) => els[id] || (els[id] = el()),",
                        "getElementById: (id) => BAR[id] || els[id] || (els[id] = el()),")
    stub += """
const HEAD = el(); HEAD.contains = (o) => Object.values(BAR).includes(o);
const at = (l, r) => () => ({ left: l, right: r, top: 0, bottom: 36, width: r - l, height: 36 });
const BAR = { head: HEAD,
  power: Object.assign(el(), { id: 'power', getBoundingClientRect: at(10, 46) }),
  repolayout: Object.assign(el(), { id: 'repolayout', getBoundingClientRect: at(30, 200) }),
  controls: Object.assign(el(), { id: 'controls', children: [] }) };
"""
    prog = stub + "\nprocess.stdout.write(JSON.stringify((" + layout.MEASURE + ")().headOverlaps));"
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr.strip().splitlines()[-1] if out.stderr else out
    assert json.loads(out.stdout) == [["power", "repolayout", 16]]


def test_the_webview_font_is_a_licensed_fixture_and_the_run_waits_for_it():
    import hashlib
    font = pathlib.Path(layout.FONT_FILE)
    assert hashlib.sha256(font.read_bytes()).hexdigest() == \
        "d7598e12c5dbef095ff8272cfc55da0250bd07fbdecbac8a530b9b277872a134"
    assert "SIL Open Font License" in (font.parent / "OFL.txt").read_text(encoding="utf-8")
    assert "LayoutRoboto" in layout.FONT_FORCE and layout.FONT_URL in layout.FONT_FORCE
    src = (ROOT / "scripts" / "layout.py").read_text(encoding="utf-8")
    assert "page.wait_for_function(FONT_LOADED, timeout=15000)" in src
    # never on his page: only the harness names the route
    page = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
    assert "__layout_font" not in page and "LayoutRoboto" not in page


def test_the_app_cases_load_the_page_as_the_app_does():
    assert "native=1" in layout.APP_QUERY and "app=0.9.3" in layout.APP_QUERY and "path=home" in layout.APP_QUERY
    assert ("app, 390 phone", 390, 844) in layout.APP_VIEWPORTS
    src = (ROOT / "scripts" / "layout.py").read_text(encoding="utf-8")
    assert 'if args.only == "app":' in src and "runs = [r for r in runs if r[-1]]" in src


def _clean(**kw) -> dict:
    """A measurement that passes every check, at 740x360, with the fixture on screen."""
    m = {"innerWidth": 740, "innerHeight": 360, "bodyScrollHeight": 360, "bodyScrollWidth": 740,
         "logBottom": 300, "logHeight": 200, "rowCount": len(layout.FIXTURE_HISTORY), "lastRowBottom": 290,
         "logScrollsToEnd": True, "devTouchHeight": 44, "micTouchHeight": 0, "spkTouchHeight": 0,
         "muteTouchHeight": 44, "pillsShown": 1, "sharing": False, "fleet": False,
         "laneStripShown": False, "laneChips": 0, "laneTouchHeight": 0, "laneRows": 0, "wantLanes": False}
    m.update(kw)
    return m


def test_problems_passes_a_clean_measurement():
    assert layout.problems(_clean()) == []


@pytest.mark.parametrize("rows", [0, 11])
def test_problems_fails_a_case_whose_transcript_fixture_is_not_all_there(rows):
    found = layout.problems(_clean(rowCount=rows, lastRowBottom=None if rows == 0 else 290))
    assert any("fixture measured nothing" in f for f in found), found


# --- the fleet home's rules (spec 021), as the page lays it out today ------------------------------

def _box(x, y, w, h, disp="block"):
    return {"x": x, "y": y, "w": w, "h": h, "top": y, "right": x + w, "bottom": y + h,
            "hidden": False, "disp": disp}


def _fleet(w, h, graph, log, chips=1, **kw):
    """A fleet-home measurement (the page sets `sharing` with `fleet`), canvas closed, UNDER GLASS (JJ,
    merged with full-bleed-glass): the graph fills the page, the 40 px top bar and the transcript are glass
    over it, and the cards' strip is full-height glass under the bar. These cases were the padded layout's until
    procyon's suite run caught them red on main: the glass rules said, rightly, that its background showed."""
    fields = {"innerWidth": w, "innerHeight": h, "bodyScrollHeight": h, "bodyScrollWidth": w, "fleet": True,
              "sharing": True, "laneStripShown": True, "laneChips": chips, "laneTouchHeight": 58, "fleetBox": graph,
              "logBoxR": log, "orbsBox": _box(11, 60, 226, 0), "canvasBox": _box(0, 0, 0, 0, "none"),
              "headBox": _box(0, 0, w, 40), "headOnTop": True, "logOnTop": True,
              "strip": {"w": 226, "top": 40, "h": h - 40, "fill": "color(srgb 0.118 0.11 0.102 / 0.88)"}}
    fields.update(kw)
    return _clean(**fields)


def test_the_strip_is_glass_when_its_fill_is_translucent_not_when_it_is_blurred():
    # The page's glass is a translucent fill (the blur was taken off for the CPU it cost): 88% of the card colour.
    w, h = 1280, 900
    graph, log = _box(0, 0, w, h), _box(w - 360, 40, 360, h - 40)
    ok = layout.problems(_fleet(w, h, graph, log))
    assert not any("not glass" in f for f in ok), ok
    for fill in ("rgb(30, 28, 26)", "rgba(0, 0, 0, 0)", "", "none"):
        st = {"w": 226, "top": 40, "h": h - 40, "fill": fill}
        found = layout.problems(_fleet(w, h, graph, log, strip=st))
        assert any("not glass" in f for f in found), (fill, found)


def test_fill_alpha_reads_every_computed_colour_form():
    assert layout.fill_alpha("color(srgb 0.1 0.1 0.1 / 0.88)") == 0.88
    assert layout.fill_alpha("rgba(30, 28, 26, 0.5)") == 0.5
    assert layout.fill_alpha("rgb(30 28 26 / 50%)") == 0.5
    assert layout.fill_alpha("rgb(30, 28, 26)") == 1.0
    assert layout.fill_alpha("none") is None and layout.fill_alpha(None) is None


def test_one_agent_in_the_fleet_shows_one_card_and_that_is_right():
    m = _fleet(1280, 900, _box(0, 0, 1280, 900), _box(1090, 41, 190, 859))
    assert layout.problems(m) == []
    # Each half of the card rule on its own (mizar, 2026-11-12): the layer hidden, and the layer shown
    # with no card in it.
    assert any("no agent card" in f for f in layout.problems({**m, "laneStripShown": False}))
    assert any("no agent card" in f for f in layout.problems({**m, "laneChips": 0}))


def test_outside_the_fleet_one_lane_still_hides_the_strip():
    assert any("fewer than two" in f for f in layout.problems(_clean(laneStripShown=True, laneChips=1)))


def test_side_by_side_the_graph_fills_the_page_and_the_transcript_is_its_right_column():
    page, log = _box(0, 0, 740, 360), _box(539, 41, 201, 319)
    ok = _fleet(740, 360, page, log)
    assert layout.problems(ok) == []
    # (the padded layout's "not the main area" is the glass rule's "fill the page" now: a graph short of the page)
    narrow = _fleet(740, 360, _box(0, 54, 530, 300), log)
    assert any("fill the page" in f for f in layout.problems(narrow))
    under = _fleet(740, 360, page, _box(100, 41, 190, 319))
    assert any("not a column on the right" in f for f in layout.problems(under))
    # mizar's gaps, 2026-11-12: a short transcript, no transcript at all, and a hidden graph.
    short = _fleet(740, 360, page, _box(539, 41, 201, 150))
    assert any("not full height" in f for f in layout.problems(short))
    gone = _fleet(740, 360, page, {**log, "disp": "none"})
    assert any("transcript is not on screen" in f for f in layout.problems(gone))
    folded = _fleet(740, 360, page, {**log, "hidden": True})
    assert any("transcript is not on screen" in f for f in layout.problems(folded))


@pytest.mark.parametrize("w,h", [(740, 360), (412, 915)], ids=["side_by_side", "phone"])
def test_a_hidden_fleet_graph_fails_whatever_width_it_measures(w, h):
    hidden = {**_box(0, 54, w, 300), "disp": "none"}
    found = layout.problems(_fleet(w, h, hidden, _box(0, 360, w, 12) if h > w else _box(539, 54, 190, 298)))
    assert any("fleet graph is not on screen" in f for f in found), found


def test_on_a_phone_in_portrait_the_graph_fills_the_page_and_the_transcript_sits_at_the_bottom():
    page = _box(0, 0, 412, 915)
    ok = _fleet(412, 915, page, _box(0, 703, 412, 212))
    assert layout.problems(ok) == [], "the transcript over the bottom of the graph is the phone layout"
    # (the padded layout's "not below the fleet graph" is "not at the bottom of the screen" under glass)
    above = _fleet(412, 915, page, _box(0, 300, 412, 212))
    assert any("not at the bottom of the screen" in f for f in layout.problems(above))
    # (and its "span the width" is "fill the page")
    thin = _fleet(412, 915, _box(0, 60, 200, 640), _box(0, 703, 412, 212))
    assert any("fill the page" in f for f in layout.problems(thin))


def test_the_fixture_puts_its_rows_on_the_live_lane_and_leaves_the_fleets_sharing_alone():
    assert "default_lane: names[0]" in layout.POPULATE, "rows on the default lane are hidden off the live lane"
    assert "contains('fleet')) document.body.classList.remove('sharing')" in layout.POPULATE
    src = (ROOT / "scripts" / "layout.py").read_text(encoding="utf-8")
    assert "offscope" in src[src.index("def main("):], "main must wait for the rows to be on the live lane"


# --- the device pickers come from the page's own decision, not a hand-set `hidden` -------------------
# The first case of every run reported "no device picker is on screen": POPULATE unhid a picker by hand,
# and the page's `refreshDevices("attach")` (enumerateDevices, then applySink, then applyPills) re-hid
# it whenever it finished after POPULATE, which on a fresh browser's cold media stack it did. Now the
# harness hands the page a fixture device list and `pillsView` decides; every re-run gives the same.

INDEX = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")


def _page_fn(name: str) -> str:
    start = INDEX.rindex("\n", 0, INDEX.index(f"function {name}(")) + 1
    return INDEX[start:INDEX.index("\n  }\n", start) + len("\n  }")]


@needs_node
@pytest.mark.parametrize("lay,w,want", [
    ("grouped", 412, {"dev": True, "mic": False, "spk": False}),
    ("grouped", 1280, {"dev": True, "mic": False, "spk": False}),
    ("split", 1280, {"dev": False, "mic": True, "spk": True}),
    ("split", 412, {"dev": False, "mic": True, "spk": False}),   # a phone routes no output (no setSinkId)
])
def test_the_device_fixture_makes_the_page_show_the_pickers_each_layout_measures(lay, w, want):
    devices = layout.device_fixture(lay, w)
    prog = "\n".join([
        'const ALIAS_IDS = new Set(["default", "communications"]);',
        'const cleanLabel = (s) => (s || "").replace(/^(Default|Communications)\\s+-\\s+/i, "").trim();',
        "const normSink = (s) => s;",
        _page_fn("pairDevices"), _page_fn("distinctDevices"), _page_fn("pillsView"),
        f"const D = {json.dumps(devices)};",
        "const v = pillsView({ inputs: D.filter(d => d.kind === 'audioinput'),"
        " outputs: D.filter(d => d.kind === 'audiooutput'), sinkSupported: true, liveSink: null });",
        "process.stdout.write(JSON.stringify(v.show));"])
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == want


@needs_node
def test_two_entries_of_one_device_count_once_and_so_do_chromes_aliases():
    """mizar, 2026-11-12: counting every device by deviceId passed both test files, because no case had
    two real entries sharing a group, nor Chrome's `default` / `communications` aliases. A headset that
    enumerates twice under one groupId, plus the aliases pointing at it, is ONE device; with only it
    and the laptop card there are two choices, not five."""
    ins = [{"kind": "audioinput", "deviceId": "hs-a", "groupId": "g-hs", "label": "Headset (WH-1000XM4)"},
           {"kind": "audioinput", "deviceId": "hs-b", "groupId": "g-hs", "label": "Headset Hands-Free (WH-1000XM4)"},
           {"kind": "audioinput", "deviceId": "default", "groupId": "g-hs", "label": "Default - Headset (WH-1000XM4)"},
           {"kind": "audioinput", "deviceId": "communications", "groupId": "g-hs",
            "label": "Communications - Headset (WH-1000XM4)"},
           {"kind": "audioinput", "deviceId": "card", "groupId": "g-card", "label": "Microphone Array"}]
    prog = "\n".join([
        'const ALIAS_IDS = new Set(["default", "communications"]);',
        'const cleanLabel = (s) => (s || "").replace(/^(Default|Communications)\\s+-\\s+/i, "").trim();',
        _page_fn("distinctDevices"),
        f"const I = {json.dumps(ins)};",
        "process.stdout.write(JSON.stringify([distinctDevices(I), distinctDevices(I.slice(0, 4))]));"])
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [2, 1]


def test_the_harness_never_sets_a_pickers_hidden_and_waits_for_the_page_to_show_it():
    assert ".hidden = false" not in layout.POPULATE, "a hand-set picker is re-hidden by refreshDevices"
    src = (ROOT / "scripts" / "layout.py").read_text(encoding="utf-8")
    main = src[src.index("def main("):]
    assert "enumerateDevices" in main and "device_fixture(" in main
    assert "PICKER_SHOWN" in main, "main must wait for the page to show the fixture's picker"


def test_the_fixture_is_history_in_the_shape_the_server_sends(monkeypatch, tmp_path):
    """The page draws FIXTURE_HISTORY through `loadHistory`, so it must carry every field the server's
    own rows carry: one real turn and one real spoken reply, built by `transcript_history`."""
    monkeypatch.setattr(server.config, "session_dir", lambda: str(tmp_path))
    monkeypatch.setattr(server.store, "read_turns", lambda session: [
        {"id": 3, "text": "hello", "final": True, "lane": "magnus", "addressed": True, "wall": "a"}])
    server._log_said("s", {"id": "clip-1", "lane": "magnus", "text": "hi"})
    real = {r["from"]: set(r) for r in server.transcript_history("s")}
    assert set(real) == {"you", "agent"}
    fixture = {r["from"]: set(r) for r in layout.FIXTURE_HISTORY}
    assert fixture == real
    assert len(layout.FIXTURE_HISTORY) == 12 and len({r["key"] for r in layout.FIXTURE_HISTORY}) == 12


def test_the_harness_serves_the_fixture_as_history_and_waits_for_it_not_a_fixed_delay():
    """The race itself needs a browser to show; this pins the two lines that remove it."""
    src = (ROOT / "scripts" / "layout.py").read_text(encoding="utf-8")
    main = src[src.index("def main("):]
    assert 'route("**/history*"' in main and "FIXTURE_HISTORY" in main
    assert "wait_for_function" in main and "wait_for_timeout(700)" not in main
    assert "log.appendChild" not in layout.POPULATE, "POPULATE appends rows the page's rebuild wipes"
