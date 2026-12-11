"""The colony tab's switch is MEASURED before it is fixed.

JJ: "Also, why does the colony take so long to render? Initially, when I switched tabs. · Is that
something we can optimize? I've noticed it in the phone and in the computer." The page builds the colony iframe on the
FIRST switch (colonySync), so that one pays TNI's whole boot, and a phone page reloads on every lock. Nothing measured
it, so any fix would have been a guess (vela: measure first).

Each switch to the tab is stamped `colony_switch`: cold (the frame built now) or warm, ms until TNI booted
(`window.__tni` exists) and until it is ready (its snapshot has agents, as scripts/tnitab.py waits for), and how it
ended (ready | left | timeout). The page's step is pure and run here in node; the server handler is driven directly.
"""
import asyncio
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import server

INDEX = (pathlib.Path(server.WEB_DIR) / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _steps(calls, split=False, sw=None):
    """Run colonySwitchStep over [(now, probe), ...] from a switch at t=1000, cold; return each step's output (without
    its `split`, which the split tests read: `split=True` returns each report's split alone)."""
    start = {"t0": 1000, "cold": True, "boot_ms": None, **(sw or {})}
    js = ("const COLONY_SWITCH_MAX_MS = 60000;\n" + _block(INDEX, "function colonySwitchStep(") +
          f"\nlet sw = {json.dumps(start)}; const out = [];\n"
          f"for (const [now, probe] of {json.dumps(calls)}) {{ const r = colonySwitchStep(sw, now, probe);"
          " sw = r.sw; out.push(r.report); if (r.report) break; }\nconsole.log(JSON.stringify(out));")
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    if split:
        return [r and r["split"] for r in out]
    return [r and {k: v for k, v in r.items() if k != "split"} for r in out]


@needs_node
def test_a_cold_switch_reports_when_tni_booted_and_when_it_was_ready():
    out = _steps([(1100, {"shown": True, "booted": False, "ready": False, "fresh": False}),
                  (2400, {"shown": True, "booted": True, "ready": False, "fresh": False}),
                  (3900, {"shown": True, "booted": True, "ready": True, "fresh": True})])
    assert out[:2] == [None, None], "nothing is reported until it ends"
    assert out[2] == {"cold": True, "world_ms": None, "boot_ms": 1400, "ready_ms": 2900, "fresh_ms": 2900, "outcome": "ready"}


@needs_node
def test_a_stale_picture_then_a_new_world_reports_both_marks():
    """vela: we don't know if his 'takes so long' is blankness or staleness. A kept frame shows its last picture
    at once (ready) and only shows NOW once a /world asked after the tab showed comes back (fresh)."""
    out = _steps([(1050, {"shown": True, "booted": True, "ready": True, "fresh": False}),
                  (1900, {"shown": True, "booted": True, "ready": True, "fresh": True})])
    assert out[0] is None, "something on screen is not the end while it's the old picture"
    assert out[1] == {"cold": True, "world_ms": None, "boot_ms": 50, "ready_ms": 50, "fresh_ms": 900, "outcome": "ready"}


@needs_node
def test_a_picture_that_never_gets_a_new_world_ends_stale_at_the_cap():
    out = _steps([(1050, {"shown": True, "booted": True, "ready": True, "fresh": False}),
                  (61001, {"shown": True, "booted": True, "ready": True, "fresh": False})])
    assert out[-1] == {"cold": True, "world_ms": None, "boot_ms": 50, "ready_ms": 50, "fresh_ms": None, "outcome": "stale", "ms": 60001}


@needs_node
def test_leaving_the_tab_before_it_is_ready_is_reported_as_left_not_dropped():
    out = _steps([(1500, {"shown": True, "booted": True, "ready": False, "fresh": False}),
                  (2200, {"shown": False, "booted": True, "ready": False, "fresh": False})])
    assert out[-1] == {"cold": True, "world_ms": None, "boot_ms": 500, "ready_ms": None, "fresh_ms": None, "outcome": "left", "ms": 1200}


@needs_node
def test_a_switch_that_never_gets_ready_ends_at_the_cap():
    out = _steps([(30000, {"shown": True, "booted": False, "ready": False, "fresh": False}),
                  (61001, {"shown": True, "booted": False, "ready": False, "fresh": False})])
    assert out[-1] == {"cold": True, "world_ms": None, "boot_ms": None, "ready_ms": None, "fresh_ms": None, "outcome": "timeout",
                       "ms": 60001}


@needs_node
def test_a_ready_on_the_first_look_counts_its_boot_too():
    """A warm frame: TNI is already up, so booted, ready and fresh can arrive on the same look."""
    out = _steps([(1080, {"shown": True, "booted": True, "ready": True, "fresh": True})])
    assert out[-1] == {"cold": True, "world_ms": None, "boot_ms": 80, "ready_ms": 80, "fresh_ms": 80, "outcome": "ready"}


@needs_node
def test_the_marks_say_what_their_names_say_world_then_boot_then_fresh():
    """vela: fresh_ms landed before boot_ms in 7 of 9 cold switches. TNI (src/web/main.ts) fetches a
    world and sets __tniWorld before its view exists, then mounts the view (its art) and only then sets __tni. So the
    first world FETCHED is `world_ms`, the view mounted is `boot_ms`, and fresh is a new world DRAWN by that view: never
    before boot."""
    out = _steps([(1500, {"shown": True, "booted": False, "ready": False, "fresh": True, "world": True}),
                  (2000, {"shown": True, "booted": True, "ready": False, "fresh": True, "world": True}),
                  (4600, {"shown": True, "booted": True, "ready": True, "fresh": True, "world": True})])
    assert out[-1] == {"cold": True, "world_ms": 500, "boot_ms": 1000, "ready_ms": 3600, "fresh_ms": 1000,
                       "outcome": "ready"}, out


@needs_node
def test_the_record_splits_the_wait_after_the_first_agent():
    """vela, from colony-marks' first record: TNI's first agent at 1979 ms, ready at 4177. The record says when a look
    first saw agents, when the paint was asked and answered, how many snapshots threw, and the slowest one."""
    W = {"shown": True, "booted": True, "world": True, "fresh": True}
    out = _steps([(1500, {**W, "ready": False, "workers": False, "error": True, "cost": 3}),
                  (2000, {**W, "ready": False, "workers": True, "cost": 41.6}),
                  (4000, {**W, "ready": True, "workers": True, "cost": 7})],
                 split=True, sw={"paintAskedAt": 3000.4, "paintedAt": 4950})
    assert out[-1] == {"workers_ms": 1000, "probe_errors": 1, "probe_max_ms": 42, "paint_asked_ms": 2000,
                       "painted_ms": 3950}


@needs_node
def test_a_paint_never_asked_or_never_answered_reads_none():
    out = _steps([(1500, {"shown": False, "booted": True, "ready": False, "workers": False})], split=True)
    assert out[-1] == {"workers_ms": None, "probe_errors": 0, "probe_max_ms": 0, "paint_asked_ms": None,
                       "painted_ms": None}


def _probe(snap, shown=True, painted=False, after=""):
    """Run colonyProbe itself in node over a fake TNI frame (zosma's harness, folded in): `snap` is what the frame's
    snapshot does ("throw", "empty", "agents", or "none" for no TNI yet). Two looks; a requested animation frame is
    queued and runs only at `flush()`, as a real one waits for the frame's paint. `after` runs between the looks."""
    fns = "\n".join(_block(INDEX, f"function {f}(") for f in ("colonyReady", "colonyFresh", "colonyProbe"))
    js = f"""
const queued = []; let rafs = 0;
const kind = {json.dumps(snap)};
const tni = kind === "none" ? undefined : {{ snapshot() {{
  if (kind === "throw") throw new Error("boom");
  return kind === "agents" ? {{ workers: [{{id: 1}}] }} : {{ workers: [] }};
}} }};
const win = {{ __tni: tni, __tniWorld: {{n: 1}}, requestAnimationFrame(cb) {{ rafs++; queued.push(cb); }} }};
const flush = () => {{ while (queued.length) queued.shift()(); }};
var colonyFrame = {{ contentWindow: win }}, colonyShown = {json.dumps(shown)}, F = {{ mode: "colony" }};
var document = {{ visibilityState: "visible" }};
let clock = 1234; var performance = {{ now: () => clock }};
var colonySwitch = {{ t0: 1000, cold: true, paintAsked: {json.dumps(painted)}, painted: {json.dumps(painted)},
                     paintAskedAt: null, paintedAt: null, worldMarked: false, worldAtShow: undefined, split: null }};
{fns}
const r1 = colonyProbe();
{after}
const r2 = colonyProbe();
console.log(JSON.stringify({{ r1, r2, rafs, sw: colonySwitch }}));
"""
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_a_snapshot_that_throws_is_never_ready_and_asks_no_paint():
    """zosma's F1: a throwing snapshot counted as ready would end a switch on a frame that can't say it drew."""
    for painted in (False, True):
        got = _probe("throw", painted=painted, after="flush();")
        assert got["r1"]["error"] is True and got["r1"]["booted"] is True
        assert got["r1"]["ready"] is False and got["r2"]["ready"] is False, painted
    assert _probe("throw")["rafs"] == 0


@needs_node
def test_the_paint_is_asked_once_when_agents_exist_and_ready_follows_its_answer():
    got = _probe("agents", after="flush();")
    assert got["r1"]["workers"] is True and got["r1"]["ready"] is False, "asked, not answered yet"
    assert got["r2"]["ready"] is True and got["rafs"] == 1, "answered by the frame's paint; asked once"
    assert got["sw"]["paintAskedAt"] == 1234 and got["sw"]["paintedAt"] == 1234
    none = _probe("empty", after="flush();")
    assert none["rafs"] == 0 and none["r2"]["ready"] is False, "no agents: nothing to ask"
    early = _probe("none")
    assert early["r1"]["booted"] is False and early["r2"]["ready"] is False


@needs_node
def test_no_paint_is_asked_while_the_tab_is_hidden():
    """zosma's F2: an animation frame asked of a hidden tab answers late or never, and a hidden tab is not his look."""
    got = _probe("agents", shown=False, after="flush();")
    assert got["rafs"] == 0 and got["sw"]["paintAsked"] is False and got["r2"]["ready"] is False


@needs_node
def test_a_paint_answered_for_an_earlier_switch_never_stamps_this_one():
    """zosma's F5: the paint asked on one switch answers after he left and came back; that answer is the old switch's."""
    got = _probe("agents", after=("colonySwitch = { ...colonySwitch, t0: 5000, paintAsked: true, painted: false, "
                                  "paintAskedAt: null, paintedAt: null }; clock = 5100; flush();"))
    assert got["sw"]["t0"] == 5000 and got["sw"]["painted"] is False and got["sw"]["paintedAt"] is None
    assert got["r2"]["ready"] is False


def test_the_probe_times_the_snapshot_counts_its_throws_and_stamps_the_paint():
    probe = _block(INDEX, "function colonyProbe(")
    assert "error = true" in probe and "cost = performance.now() - c0" in probe
    assert "sw.paintAskedAt = performance.now()" in probe and "colonySwitch.paintedAt = performance.now()" in probe
    assert "return { shown, booted, ready, fresh, world, workers, error, cost }" in probe


NOW = 1795000000000   # ms, the page's Date.now() in these runs


def _why(note, now=NOW):
    start = INDEX.index("const UI_LOAD_WHY")
    names = INDEX[start:INDEX.index("];", start) + 2]
    js = ("const UI_LOAD_NOTE_MAX_MS = " + INDEX.split("const UI_LOAD_NOTE_MAX_MS = ")[1].split(";")[0] + ";\n"
          if "const UI_LOAD_NOTE_MAX_MS = " in INDEX else "")
    js += (names + "\n" + _block(INDEX, "function uiLoadWhy(")
           + f"\nconsole.log(JSON.stringify(uiLoadWhy({json.dumps(note)}, {now})));")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_a_cold_switch_says_why_this_page_is_new():
    """vela: 15 of 19 switches were cold, and a kept frame is 40x faster. The frame lives as long as the UI page,
    so cold means a new UI page: whoever replaced it leaves the reason, and the first switch carries it."""
    for why in ("ui_pushed", "ui_stale_on_return", "shell_pushed", "shell_quiet", "shell_orb_off",
                "shell_stale_on_return", "opened", "refreshed", "back_forward", "discarded"):
        assert _why({"why": why, "at": NOW - 2000}) == why, why
    assert _why(None) == "unknown", "a new page nobody explained (the browser or the WebView did it)"
    assert _why({"why": "<script>", "at": NOW}) == "unknown"


@needs_node
def test_a_note_left_over_from_an_earlier_page_does_not_label_a_later_one():
    """mizar's E1 (vela): a note the next page never read (it failed to load, or an older build) was read by a
    later, unexplained page as its own reason. A note says when it was written; one older than the bound is stale."""
    assert _why({"why": "ui_pushed", "at": NOW - 60_000}) == "unknown"
    assert _why({"why": "ui_pushed"}) == "unknown", "a note with no time can't be trusted to be this page's"
    assert _why({"why": "ui_pushed", "at": NOW + 5_000}) == "unknown", "nor one from the future (a clock jump)"
    assert "UI_LOAD_NOTE_MAX_MS = 15000" in INDEX


def test_the_reload_counter_counts_only_loads_while_he_is_away():
    """mizar's E2 (vela): `colonyReloadsAway` must count TNI documents loaded while the tab is hidden, never one
    loaded while he is looking at it."""
    sync = _block(INDEX, "function colonySync(")
    listener = sync[sync.index('colonyFrame.addEventListener("load"'):]
    assert listener.index("if (colonyShown) return;") < listener.index("colonyReloadsAway++"), listener[:400]


def test_every_path_that_makes_a_new_ui_page_leaves_its_reason():
    shell = (pathlib.Path(server.WEB_DIR) / "shell.html").read_text(encoding="utf-8")
    assert "UI_LOAD_KEY" in shell and "UI_LOAD_KEY" in INDEX
    reload_ui = _block(shell, "function reloadUiFrame(")
    assert "noteUiLoad(\"ui_stale_on_return\")" in reload_ui
    assert reload_ui.index("noteUiLoad(") < reload_ui.index(".src ="), "the note is written before the new page starts"
    assert shell.index("noteUiLoad(") < shell.index('frame.src = "/ui"'), "the shell's own boot says why first"
    assert "wasDiscarded" in shell
    assert "noteUiLoad(\"ui_pushed\")" in _block(INDEX, "function hardReload(")


def _fresh(case):
    js = (_block(INDEX, "function colonyFresh(") +
          "\nconst a = {t: 1}, b = {t: 1};\n"
          f"const c = {json.dumps(case)}; const at = c.at === 'a' ? a : undefined;"
          " const now = c.now === 'a' ? a : c.now === 'b' ? b : null;"
          "\nconsole.log(JSON.stringify(colonyFresh(at, now, c.marked)));")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_fresh_is_a_world_drawn_after_the_tab_showed_not_the_one_it_kept():
    """TNI's page sets window.__tniWorld to every world it draws, a new object per /world (main.ts). Fresh: a world
    other than the one there when the tab showed, even with the same content."""
    assert _fresh({"at": "a", "now": "a", "marked": True}) is False, "the kept picture's world"
    assert _fresh({"at": "a", "now": "b", "marked": True}) is True, "a new /world, same t or not"
    assert _fresh({"at": None, "now": "b", "marked": True}) is True, "a cold frame: its first world is fresh"
    assert _fresh({"at": "a", "now": "b", "marked": False}) is False, "nothing counts before the show was marked"
    assert _fresh({"at": "a", "now": None, "marked": True}) is False


def test_the_probe_marks_the_world_at_show_and_reads_tni_s_drawn_world():
    probe = _block(INDEX, "function colonyProbe(")
    assert "__tniWorld" in probe and "colonyFresh(" in probe


def _ready(snap, painted):
    js = (_block(INDEX, "function colonyReady(") +
          f"\nconsole.log(JSON.stringify(colonyReady({json.dumps(snap)}, {json.dumps(painted)})));")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_a_snapshot_with_only_the_cafe_and_the_bed_is_not_ready():
    """found on 6c177b2: ready was `order.length > 0`, and TNI's order starts as [cafe, sleep] (colony.ts:394) before
    any /world, so 'ready' fired at boot: cold timed the boot and warm read ~50 ms, hiding the wait he complained of."""
    assert _ready({"order": ["cafe", "sleep"], "workers": []}, True) is False


@needs_node
def test_ready_means_agents_drawn_and_a_frame_painted_after_it_was_shown():
    drawn = {"order": ["cafe", "sleep", "procyon"], "workers": [{"id": "procyon"}]}
    assert _ready(drawn, False) is False, "agents in the snapshot, but no frame painted since the tab showed"
    assert _ready(drawn, True) is True
    assert _ready({"order": ["cafe"]}, True) is False, "a snapshot without workers is not ready"


def test_the_paint_is_asked_of_the_frame_s_own_window_and_only_once_agents_are_drawn():
    """As scripts/tnitab.py's __cbFirst: a requestAnimationFrame from the colony frame's window fires only when that
    document paints; asked once workers exist, so the blank document a cold frame starts with can't answer it."""
    probe = _block(INDEX, "function colonyProbe(")
    assert "colonyReady(" in probe and "order" not in probe
    assert "contentWindow.requestAnimationFrame" in probe or "w.requestAnimationFrame" in probe
    assert probe.index("workers") < probe.index("requestAnimationFrame"), "the paint is asked for after agents exist"


def _marks(entries, frame_origin, t0_abs):
    start = INDEX.index("const TNI_STAGES")
    js = (INDEX[start:INDEX.index(";", start) + 1] + "\n" + _block(INDEX, "function colonyMarks(") +
          f"\nconsole.log(JSON.stringify(colonyMarks({json.dumps(entries)}, {json.dumps(frame_origin)}, {json.dumps(t0_abs)})));")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_tni_s_marks_land_on_the_switch_s_clock_with_when_its_document_began():
    """vela, from electra's cold_boot: the switch is 1.8 s after the world and TNI's marks explain about 0.9 s. With TNI's
    stages (performance.mark("tni:<stage>") on the frame's own clock) in the same record, ms after the tab showed, and
    `doc` when TNI's document began, one record splits CB's part from TNI's."""
    # the tab showed at 10000 ms on the parent's absolute clock; TNI's document began 300 ms later
    entries = [{"name": "tni:run", "startTime": 100}, {"name": "tni:world", "startTime": 700},
               {"name": "tni:mounted", "startTime": 1200}, {"name": "tni:agent", "startTime": 1900},
               {"name": "tni:floors", "startTime": 2100}, {"name": "other:mark", "startTime": 5},
               {"name": "tni:made-up", "startTime": 50}]
    assert _marks(entries, 10300, 10000) == {"doc": 300, "run": 400, "world": 1000, "mounted": 1500, "agent": 2200,
                                             "floors": 2400}


@needs_node
def test_a_kept_frame_s_old_marks_are_not_this_switch_s():
    """A warm switch: the frame and its marks are from an earlier load, before the tab showed. None is this switch's."""
    entries = [{"name": "tni:world", "startTime": 700}, {"name": "tni:floors", "startTime": 2100}]
    assert _marks(entries, 1000, 90000) == {}
    assert _marks(entries, None, 90000) == {}, "no frame clock (a document mid-load): no marks, not a guess"


@needs_node
def test_the_marks_that_split_the_floors_wait_are_read_too():
    """A slow switch's floors wait (mounted -> floors, 1.8-2.2 s in 2 of his 8) can't be placed from the boot stages
    alone: TNI marks when the first agent's still is in (still), when its stills gate opens (gate) and when every floor
    sheet is in (rest)."""
    entries = [{"name": "tni:mounted", "startTime": 70}, {"name": "tni:still", "startTime": 900},
               {"name": "tni:gate", "startTime": 1500}, {"name": "tni:rest", "startTime": 1900},
               {"name": "tni:floors", "startTime": 1950}]
    assert _marks(entries, 10300, 10000) == {"doc": 300, "mounted": 370, "still": 1200, "gate": 1800, "rest": 2200,
                                             "floors": 2250}


def _stills(entries, frame_origin, t0_abs):
    js = (_block(INDEX, "function colonyStills(") +
          f"\nconsole.log(JSON.stringify(colonyStills({json.dumps(entries)}, {json.dumps(frame_origin)}, {json.dumps(t0_abs)})));")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_each_still_says_how_long_its_fetch_decode_and_clean_took_and_when_it_was_done():
    """TNI measures each sheet (performance.measure tni:fetch|decode|clean:<file>); the stills (char-*.webp) are what
    the gate waits on. Each still: the three durations, and when its last step ended on the switch's clock, earliest
    first. A floor sheet, another measure, and one from before this switch are not this record's."""
    m = lambda name, start, dur: {"name": name, "startTime": start, "duration": dur}   # noqa: E731
    entries = [m("tni:fetch:char-vela.webp", 100, 40), m("tni:decode:char-vela.webp", 140, 20),
               m("tni:clean:char-vela.webp", 900, 110),
               m("tni:fetch:char-rigel.webp", 100, 60), m("tni:clean:char-rigel.webp", 1010, 100),
               m("tni:fetch:floor-cafe.webp", 100, 30), m("tni:other", 5, 5),
               m("tni:fetch:char-old.webp", -400, 10)]
    got = _stills(entries, 10300, 10000)
    assert got == [{"file": "char-vela.webp", "fetch_ms": 40, "decode_ms": 20, "clean_ms": 110, "done_ms": 1310},
                   {"file": "char-rigel.webp", "fetch_ms": 60, "decode_ms": None, "clean_ms": 100, "done_ms": 1410}]
    assert _stills(entries, None, 10000) == [], "no frame clock: nothing, not a guess"


@needs_node
def test_the_page_sends_at_most_24_stills_the_earliest_done():
    """The server caps the list too; the page keeps the record small before it leaves, and keeps the earliest."""
    entries = [{"name": f"tni:clean:char-a{n}.webp", "startTime": 1000 - n * 10, "duration": 5} for n in range(30)]
    got = _stills(entries, 10000, 10000)
    assert len(got) == 24 and got[0]["file"] == "char-a29.webp" and got[-1]["file"] == "char-a6.webp"


def test_the_stills_ride_in_the_switch_s_own_record():
    start = _block(INDEX, "function colonySwitchStart(")
    assert 'getEntriesByType("measure")' in start and "colonyStills(" in start
    report = start[start.index('tellServer("colony_switch"'):]
    assert "tni_stills: tniStills" in report[:report.index("});")]


def test_the_switch_reads_the_frame_s_own_clock_when_it_reports():
    start = _block(INDEX, "function colonySwitchStart(")
    assert "contentWindow.performance" in start and 'getEntriesByType("mark")' in start
    assert "performance.timeOrigin + r.sw.t0" in start, "the switch's t0 on the absolute clock, as the frame's is"
    assert start.index("colonyMarks(") < start.index('tellServer("colony_switch"')
    report = start[start.index('tellServer("colony_switch"'):]
    assert "tni_marks: tniMarks" in report[:report.index("});")], "the marks ride in the switch's own record"


def test_the_tab_starts_the_measure_on_entering_and_says_cold_before_building_the_frame():
    sync = _block(INDEX, "function colonySync(")
    assert "colonySwitchStart(" in sync, "every switch INTO the tab is measured"
    start = sync.index("colonySwitchStart(")
    assert start < sync.index('colonyFrame = document.createElement("iframe")'), \
        "cold is read before the frame is built, or every switch reads warm"
    assert 'tellServer("colony_switch"' in INDEX


# --- the server's half ---------------------------------------------------------------------------------

class _Sock:
    async def send_json(self, _obj):
        pass


@pytest.fixture
def stamps(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    return got


def _send(value):
    state = server.TunnelState("t", token=None)
    asyncio.run(server._on_control(state, json.dumps({"type": "colony_switch", "value": value}),
                                   _Sock()))  # type: ignore[arg-type]


def test_the_server_stamps_a_switch_with_what_it_can_trust(stamps):
    _send({"cold": True, "world_ms": None, "boot_ms": 1400, "ready_ms": 2900, "fresh_ms": 3300, "outcome": "ready", "width": 390,
           "native": True})
    [(stage, kw)] = [s for s in stamps if s[0] == "colony_switch"]
    assert kw["cold"] is True and kw["boot_ms"] == 1400 and kw["ready_ms"] == 2900 and kw["outcome"] == "ready"
    assert kw["fresh_ms"] == 3300
    assert kw["width"] == 390 and kw["native"] is True
    assert "client" in kw, "which socket said it (the app's WebView or a page), from the server's own record"


def test_the_server_stamps_why_the_page_was_new_and_the_world_mark(stamps):
    _send({"cold": True, "world_ms": 480, "boot_ms": 990, "ready_ms": 3681, "fresh_ms": 990, "outcome": "ready",
           "rebuilt": "shell_orb_off", "doc_age_s": 3.2, "tni_reloads": 0})
    [(_, kw)] = [s for s in stamps if s[0] == "colony_switch"]
    assert kw["world_ms"] == 480 and kw["rebuilt"] == "shell_orb_off" and kw["doc_age_s"] == 3.2
    assert kw["tni_reloads"] == 0
    _send({"cold": False, "rebuilt": "rm -rf", "doc_age_s": "old", "tni_reloads": -1})
    kw = [s for s in stamps if s[0] == "colony_switch"][-1][1]
    assert kw["rebuilt"] == "unknown" and kw["doc_age_s"] is None and kw["tni_reloads"] is None


def test_page_text_never_lands_in_the_log_as_is(stamps):
    _send({"cold": "yes", "boot_ms": "lots", "ready_ms": -5, "fresh_ms": "soon", "outcome": "<script>", "width": 1e12,
           "extra": "x" * 999})
    [(_, kw)] = [s for s in stamps if s[0] == "colony_switch"]
    assert kw["cold"] is None and kw["boot_ms"] is None and kw["ready_ms"] is None and kw["fresh_ms"] is None
    assert kw["outcome"] == "unknown"
    assert kw["width"] is None
    assert "extra" not in kw


def test_stale_is_an_outcome_the_server_keeps(stamps):
    _send({"cold": False, "ready_ms": 40, "fresh_ms": None, "outcome": "stale", "ms": 60001})
    [(_, kw)] = [s for s in stamps if s[0] == "colony_switch"]
    assert kw["outcome"] == "stale" and kw["fresh_ms"] is None


def test_the_server_stamps_tni_s_marks_by_name_and_drops_the_rest(stamps):
    _send({"cold": True, "outcome": "ready", "ready_ms": 3100,
           "tni_marks": {"doc": 300, "world": 1000, "mounted": 1500, "agent": 2200, "floors": 2400,
                         "run": "soon", "bar": -1, "<script>": 5}})
    [(_, kw)] = [s for s in stamps if s[0] == "colony_switch"]
    assert kw["tni_doc_ms"] == 300 and kw["tni_world_ms"] == 1000 and kw["tni_mounted_ms"] == 1500
    assert kw["tni_agent_ms"] == 2200 and kw["tni_floors_ms"] == 2400
    assert kw["tni_run_ms"] is None and kw["tni_bar_ms"] is None and kw["tni_sheet_ms"] is None
    assert not any("script" in k for k in kw)
    _send({"cold": False, "outcome": "ready", "tni_marks": "lots"})
    kw = [s for s in stamps if s[0] == "colony_switch"][-1][1]
    assert kw["tni_world_ms"] is None, "marks that are not an object stamp nothing"


def test_the_server_stamps_the_split_checked(stamps):
    _send({"cold": True, "outcome": "ready", "ready_ms": 4177,
           "split": {"workers_ms": 2000, "paint_asked_ms": 2010, "painted_ms": 4150, "probe_errors": 3,
                     "probe_max_ms": 38, "extra": "x"}})
    [(_, kw)] = [s for s in stamps if s[0] == "colony_switch"]
    assert (kw["workers_ms"], kw["paint_asked_ms"], kw["painted_ms"], kw["probe_errors"], kw["probe_max_ms"]) == \
        (2000, 2010, 4150, 3, 38)
    assert "extra" not in kw
    _send({"cold": True, "outcome": "ready", "split": {"workers_ms": "soon", "probe_errors": True, "probe_max_ms": -1}})
    kw = [s for s in stamps if s[0] == "colony_switch"][-1][1]
    assert kw["workers_ms"] is None and kw["probe_errors"] is None and kw["probe_max_ms"] is None
    _send({"cold": True, "outcome": "ready", "split": "lots"})
    assert [s for s in stamps if s[0] == "colony_switch"][-1][1]["painted_ms"] is None


def test_the_server_stamps_the_new_marks_and_the_stills_checked(stamps):
    stills = [{"file": "char-vela.webp", "fetch_ms": 40, "decode_ms": 20, "clean_ms": 110, "done_ms": 1310},
              {"file": "char-rigel.webp", "fetch_ms": "soon", "decode_ms": None, "clean_ms": 100, "done_ms": 1410,
               "extra": "x"},
              {"file": "<script>.webp", "fetch_ms": 1, "done_ms": 2},
              {"file": "floor-cafe.webp", "fetch_ms": 1, "done_ms": 2}, "char-x.webp"]
    _send({"cold": True, "outcome": "ready", "tni_marks": {"still": 1200, "gate": 1800, "rest": 2200},
           "tni_stills": stills})
    [(_, kw)] = [s for s in stamps if s[0] == "colony_switch"]
    assert (kw["tni_still_ms"], kw["tni_gate_ms"], kw["tni_rest_ms"]) == (1200, 1800, 2200)
    assert kw["tni_stills"] == [
        {"file": "char-vela.webp", "fetch_ms": 40, "decode_ms": 20, "clean_ms": 110, "done_ms": 1310},
        {"file": "char-rigel.webp", "fetch_ms": None, "decode_ms": None, "clean_ms": 100, "done_ms": 1410}], \
        "only char-*.webp by a plain name, only the four numbers, each checked"
    _send({"cold": True, "outcome": "ready",
           "tni_stills": [{"file": f"char-a{n}.webp", "done_ms": n} for n in range(100)]})
    assert len([s for s in stamps if s[0] == "colony_switch"][-1][1]["tni_stills"]) == server.COLONY_STILLS_MAX
    _send({"cold": True, "outcome": "ready", "tni_stills": "lots"})
    assert [s for s in stamps if s[0] == "colony_switch"][-1][1]["tni_stills"] is None


def test_a_switch_message_that_is_not_an_object_is_ignored(stamps):
    _send("hello")
    assert [s for s in stamps if s[0] == "colony_switch"] == []
