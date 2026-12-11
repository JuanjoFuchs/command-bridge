"""Each UI page says what it holds on its 30 s beat: canvases, animation loops, and TNI's own counts.

A page that grows (the colony's leaked label canvases: +124 a simulated minute, 230 MB a minute in the GPU process)
showed only under a profiler. Now the beat carries a small block of counts, the server keeps the latest per page,
and GET /page/view?holds=1 hands it to an agent or a rig in one call. The page half (countRaf, pageHolds) is cut from
index.html and run in node with made-up windows; the server half runs the real route.
"""
import asyncio
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from command_bridge import server

INDEX = (pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "index.html").read_text(
    encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


class _Req:
    def __init__(self, state, body=None, method="POST", query=None):
        self.app = {"state": state}
        self.headers = {"User-Agent": "test"}
        self.query = query or {}
        self.remote = "127.0.0.1"
        self.method = method
        self._body = body

    async def json(self):
        return self._body


def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("t", token=None, gate_enabled=False)


def _post(st, body):
    return asyncio.run(server.handle_page_view(_Req(st, {"id": "p1", "load": "L", "visible": True, **body})))


def _holds(st):
    resp = asyncio.run(server.handle_page_view(_Req(st, method="GET", query={"holds": "1"})))
    return json.loads(resp.body)["holds"]


GOOD = {"canvases_page": 1, "canvases_colony": 3, "raf_page": 0.5, "raf_colony": 60.0,
        "tni_canvases": 618, "tni_labels": None, "fleet_moving": "running"}


def test_the_beat_stores_the_counts_and_a_get_reads_them(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    _post(st, {"seq": 1, "beat": True, "holds": GOOD})
    got = _holds(st)
    assert got["p1"]["holds"] == GOOD and got["p1"]["gone"] is False and isinstance(got["p1"]["at"], float)
    assert "holds" not in json.loads(asyncio.run(server.handle_page_view(_Req(st, method="GET"))).body)


def test_a_report_without_counts_keeps_the_last_ones(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    _post(st, {"seq": 1, "beat": True, "holds": GOOD})
    at = _holds(st)["p1"]["at"]
    _post(st, {"seq": 2, "touch": True})                     # his hand, no counts: the beat's still stand
    assert _holds(st)["p1"] == {"holds": GOOD, "at": at, "visible": True, "gone": False}


def test_only_known_keys_and_plain_counts_are_kept():
    raw = {**GOOD, "canvases_page": "1", "raf_page": True, "tni_labels": -1, "raf_colony": float("nan"),
           "tni_canvases": 1e9, "token": "made-up-secret", "canvases_colony": {"a": 1},
           "fleet_moving": "made-up reason"}
    none = {**dict.fromkeys(server.PAGE_HOLDS_KEYS), "fleet_moving": None}
    assert server.page_holds(raw) == none, "every odd value reads not known; the extra key is gone"
    assert server.page_holds({"canvases_page": 0, "raf_page": 0.4}) == {**none, "canvases_page": 0, "raf_page": 0.4}
    for why in server.FLEET_MOVING:
        assert server.page_holds({"fleet_moving": why})["fleet_moving"] == why
    assert server.page_holds({"fleet_moving": ["running"]})["fleet_moving"] is None
    assert server.page_holds("x") is None and server.page_holds(None) is None


def test_a_page_with_no_counts_is_not_listed(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    _post(st, {"seq": 1})
    assert _holds(st) == {}


# ---- the page half, in node

def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _page(tail):
    m = re.search(r"  const rafCalls = .*?\n  countRaf\(window, \"page\"\);", INDEX, re.S)
    assert m, "the loop counter moved"
    holds = "  let rafSince = performance.now();\n" + _block(INDEX, "function pageHolds()")
    assert "let rafSince = performance.now();\n  function pageHolds()" in INDEX, "pageHolds moved"
    js = ("(() => {\nlet t = 0; const performance = { now: () => t };\n"
          "const window = { requestAnimationFrame(cb) { return 1; } };\n"
          "const document = { querySelectorAll: (s) => ({ length: s === 'canvas' ? 2 : 0 }) };\n"
          "let colonyFrame = null;\n"
          + m.group(0) + "\n" + holds + "\n" + tail + "\n})();")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


@needs_node
def test_with_no_colony_its_counts_are_null_not_zero():
    r = _page("for (let i = 0; i < 60; i++) window.requestAnimationFrame(() => 0); t = 30000;"
              "console.log(JSON.stringify(pageHolds()));")
    assert r == {"canvases_page": 2, "canvases_colony": None, "raf_page": 2, "raf_colony": None,
                 "tni_canvases": None, "tni_labels": None, "fleet_moving": None}


@needs_node
def test_the_colony_is_counted_with_tni_own_reading_and_each_report_starts_afresh():
    r = _page("""
const cw = { requestAnimationFrame(cb) { return 1; },              // TNI's real shape (tex-cache.ts Holds)
             __tni: { holds: () => ({ liveCanvases: 618, labelCache: { size: 512, cap: 600 } }) },
             document: { querySelectorAll: () => ({ length: 5 }) } };
colonyFrame = { contentWindow: cw };
countRaf(cw, 'colony'); countRaf(cw, 'colony');              // a second load listener: counted once
for (let i = 0; i < 1800; i++) cw.requestAnimationFrame(() => 0);
t = 30000; const first = pageHolds();
t = 60000; const second = pageHolds();
cw.__tni.holds = () => { throw new Error('mid-reload'); };
t = 90000; const third = pageHolds();
console.log(JSON.stringify({ first, second, third }));""")
    assert r["first"] == {"canvases_page": 2, "canvases_colony": 5, "raf_page": 0, "raf_colony": 60,
                          "tni_canvases": 618, "tni_labels": 512, "fleet_moving": None}
    assert r["second"]["raf_colony"] == 0, "the count restarts at each report"
    assert r["third"]["tni_canvases"] is None and r["third"]["tni_labels"] is None


@needs_node
def test_frames_are_counted_by_the_loop_that_asked():
    r = _page("""
function paint() {} function drawWaves() {}
for (let i = 0; i < 3; i++) window.requestAnimationFrame(paint);
window.requestAnimationFrame(drawWaves); window.requestAnimationFrame(() => 0);
console.log(JSON.stringify(rafBy));""")
    assert r == {"page:paint": 3, "page:drawWaves": 1, "page:anonymous": 1}


def test_the_loop_counts_are_on_diag():
    assert "diag.rafBy = rafBy;" in INDEX


@needs_node
def test_the_beat_carries_the_fleet_reason():
    r = _page("function fleetTopWhy() { return 'running'; } t = 30000; console.log(JSON.stringify(pageHolds()));")
    assert r["fleet_moving"] == "running"


@needs_node
def test_the_reason_that_held_most_frames_is_reported_and_the_count_restarts():
    m = re.search(r"  const FLEET_MOVING = .*?\n  function fleetKick", INDEX, re.S)
    assert m, "the reasons block moved"
    nxt = _block(INDEX, "function fleetNext()")
    js = ("(() => {\nconst F = {}, diag = {};\nconst performance = { now: () => 0 };\n"
          "function requestAnimationFrame() { return 1; }\nfunction setTimeout() { return 1; }\n"
          "function fleetRender() {}\nfunction fleetOn() { return true; }\n"
          "const FLEET_INPUT_HOLD_MS = 1000, FLEET_REST_MS = 1000;\n"
          + m.group(0)[:-len("\n  function fleetKick")] + "\n" + nxt + """
const frame = (...whys) => { F.moving = false; for (const w of whys) fleetMoves(w); fleetNext(); };
frame('running'); frame('running', 'edge'); frame('running'); frame('edge'); frame();
const first = fleetTopWhy(), second = fleetTopWhy();
console.log(JSON.stringify({ first, second, by: diag.fleetMovingBy, list: FLEET_MOVING }));
})();""")
    r = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert r["first"] == "running" and r["by"] == {"running": 3, "edge": 2}
    assert r["second"] is None, "each report counts afresh; a page at rest says none"
    assert r["list"] == list(server.FLEET_MOVING), "the page's reasons are the server's"


def test_every_full_rate_reason_is_named():
    assert INDEX.count("F.moving = true") == 1, "only fleetMoves sets it: any other is a reason the count would miss"
    assert "function fleetMoves(why) { F.moving = true;" in INDEX
    assert sorted(set(re.findall(r'fleetMoves\("(\w+)"\)', INDEX))) == sorted(server.FLEET_MOVING)


def test_the_beat_sends_the_counts_and_the_counter_is_installed_first():
    assert 'sendPageView({ beat: true, holds: pageHolds() })' in INDEX
    main = INDEX.index("<script>\n(() => {\n  \"use strict\";")
    assert INDEX.index('countRaf(window, "page");') < INDEX.index("requestAnimationFrame(", main + 400), \
        "nothing in the page may ask for a frame before the counter is in"
    load = _block(INDEX, 'colonyFrame.addEventListener("load", () => {')
    assert load.index('countRaf(colonyFrame.contentWindow, "colony")') < load.index("colonyGate(true)")
