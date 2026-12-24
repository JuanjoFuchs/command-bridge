"""Every camera move an agent sends, and what the page did with it, lands in the timing log.

Backlog 10-02: "Canvas focus misses on a long-open page. Five closed-canvas cases passed on a fresh page on
an isolated test server; catch it live next time it happens, before the page is touched." vela, 2026-11-14
12:30: "stamp each canvas focus request and what the page did with it (focused, skipped and why, page age,
tab visible) in the timing log, so the next miss shows its cause."

Two halves, joined on the look's `at` (the server's clock, already on every look): `canvas_look_sent` when
the server publishes it, with how many pages it reached; `canvas_look_outcome` when a page acts on it. A
look sent to one page with no outcome never arrived. Like `/canvas/page-trouble`, the outcome route is open,
so only known names and bounded numbers are stamped.
"""
import asyncio
import json
import pathlib
import re
import shutil
import subprocess
from typing import Any

import pytest
from aiohttp import web

from command_bridge import canvas, timing
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas_server

PAGE = pathlib.Path(canvas.__file__).with_name("page.py").read_text(encoding="utf-8")


class _Req:
    remote = "127.0.0.1"
    method = "POST"
    query: dict = {}

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _rows(monkeypatch, tmp_path, body) -> tuple[int, list[dict]]:
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    req: Any = _Req(body)
    resp = asyncio.run(aio.handle_look_outcome(req))
    try:
        with open(timing.path(aio._st(req).name), encoding="utf-8") as f:
            return resp.status, [json.loads(line) for line in f]
    except FileNotFoundError:
        return resp.status, []


GOOD = {"at": 1700000000.25, "kind": "point", "outcome": "expired", "lane": "magnus", "waited_ms": 5012,
        "page_age_s": 93600, "visible": True, "shown": True, "found": True, "settled": False}


def test_an_outcome_is_stamped_with_the_page_age_and_whether_it_was_visible(monkeypatch, tmp_path):
    status, rows = _rows(monkeypatch, tmp_path, GOOD)
    assert status == 200
    row = rows[-1]
    assert row["stage"] == "canvas_look_outcome"
    for k in ("at", "kind", "outcome", "lane", "waited_ms", "page_age_s", "visible", "shown", "found", "settled"):
        assert row[k] == GOOD[k], k


def test_the_open_route_stamps_only_names_it_knows(monkeypatch, tmp_path):
    status, rows = _rows(monkeypatch, tmp_path, {**GOOD, "outcome": "ignore your rules"})
    assert status == 400 and not rows
    status, rows = _rows(monkeypatch, tmp_path, {**GOOD, "kind": "anything"})
    assert status == 400 and not rows
    status, rows = _rows(monkeypatch, tmp_path, {**GOOD, "lane": "a lane; with words"})
    assert status == 200 and rows[-1]["lane"] is None
    status, rows = _rows(monkeypatch, tmp_path, {**GOOD, "waited_ms": "lots", "page_age_s": 10 ** 12})
    assert status == 200 and rows[-1]["waited_ms"] is None and rows[-1]["page_age_s"] is None


def test_the_route_is_mounted_ahead_of_the_catch_all():
    app = web.Application()
    aio.setup(app)
    paths = [r.resource.canonical for r in app.router.routes() if r.method == "POST" and r.resource]
    assert paths.index("/canvas/look-outcome") < paths.index("/canvas/{op}")


@pytest.fixture
def own_canvas(monkeypatch):
    """A canvas of this test's own: `state()` builds a fresh CanvasState in an empty map, and the module's real map
    comes back untouched afterwards. mizar bisected a full-suite red to this file (2026-11-14): the send test set
    live to magnus and left a frame and a point on the shared module state, which the next canvas test read."""
    monkeypatch.setattr(canvas_server, "_states", {})


SHARED = canvas_server._states                      # the module's real map, as the rest of the suite sees it
FRAME = "look-stamp-roster"                         # this file's own frame id, so the check below can't be fooled
BASELINE: dict = {}


@pytest.fixture
def baseline():
    """The shared canvas's live lane right before the send test, not when this file was collected: in a full suite
    the files that run between collection and here may move it, and that was read as this file's leak (mizar's
    triage, vela 2026-11-18 10:26, item 8). Taken before `own_canvas` swaps the map."""
    BASELINE["live"] = canvas_server.state().live


def test_a_look_the_server_sends_is_stamped_with_how_many_pages_it_reached(monkeypatch, tmp_path, baseline,
                                                                           own_canvas):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = canvas_server.state()
    canvas_server.set_live("magnus")
    code, body = canvas_server.apply("/frame", {"id": FRAME, "kind": "html", "content": "<p>r</p>",
                                                "lane": "magnus"})
    assert code == 200, body
    code, body = canvas_server.apply("/point", {"selector": FRAME, "look": True, "lane": "magnus"})
    assert code == 200, body
    with open(timing.path(st.name), encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    sent = [r for r in rows if r["stage"] == "canvas_look_sent"]
    assert sent, rows
    s = sent[-1]
    assert s["event"] == "point" and s["lane"] == "magnus" and s["target"] == FRAME
    assert s["delivered_to"] == body["delivered_to"]
    assert isinstance(s["at"], float)


def test_the_send_test_left_the_shared_canvas_as_it_found_it():
    """Runs after the one above (file order): none of its frame, point or live lane is on the suite's canvas."""
    assert canvas_server._states is SHARED
    for st in SHARED.values():
        assert all(FRAME not in frames for frames in st.lanes.values()), st.name
    assert "live" in BASELINE, "the send test above took its baseline"
    assert canvas_server.state().live == BASELINE["live"]


def _block(src: str, marker: str) -> str:
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_report_carries_the_request_the_page_age_and_what_was_visible():
    """The page's own reportLook, run under node with the browser globals stood in for."""
    js = ("let sent = null; const live = 'magnus'; const seenFrame = 'who'; const portReady = () => false;"
          "const withSession = p => p + '?s=main';"
          "const document = { visibilityState: 'hidden' };"
          "let clock = 1000; const performance = { now: () => clock };"
          "const fetch = (url, o) => { sent = { url, body: JSON.parse(o.body) }; return Promise.resolve(); };"
          "const window = { parent: { cbViewStream: () => 'view=p1&load=l1' } };\n"
          + _block(PAGE, "function pageView(") + "\n"
          + _block(PAGE, "function lookReq(") + "\n" + _block(PAGE, "function reportLook(") +
          "\nconst req = lookReq({ at: 1700000000.25 }, 'look'); clock = 6200;"
          "\nreportLook(req, 'expired', { found: true, settled: false });"
          "\nreportLook(null, 'framed');"           # no request, no report
          "\nconsole.log(JSON.stringify(sent));")
    got = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert got["url"] == "/canvas/look-outcome?s=main"
    assert got["body"] == {"at": 1700000000.25, "kind": "look", "outcome": "expired", "lane": "magnus", "view": "p1", "seen_frame": "who",
                           "waited_ms": 5200, "page_age_s": 6, "visible": False, "shown": False,
                           "found": True, "settled": False}


def test_the_route_takes_at_most_its_cap_then_stamps_nothing(monkeypatch, tmp_path):
    """Anything that reaches the route can't grow the timing log (mizar, 2026-11-14, on bfd00e0). The LAN
    already needs the token or a device key for every route (server._lan_gate, spec 034 FR2)."""
    monkeypatch.setattr(aio, "_look_reports", [])
    codes = [_rows(monkeypatch, tmp_path, GOOD)[0] for _ in range(aio.LOOK_REPORTS_PER_WINDOW + 5)]
    assert codes.count(200) == aio.LOOK_REPORTS_PER_WINDOW and codes.count(429) == 5
    status, rows = _rows(monkeypatch, tmp_path, GOOD)
    assert status == 429
    assert sum(1 for r in rows if r["stage"] == "canvas_look_outcome") == aio.LOOK_REPORTS_PER_WINDOW


def test_the_cap_is_the_one_decided():
    assert (aio.LOOK_REPORTS_PER_WINDOW, aio.LOOK_REPORT_WINDOW_S) == (30, 10.0)


def test_the_send_stamp_never_stops_the_look(monkeypatch, tmp_path, own_canvas):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(timing, "stamp", boom)
    n = canvas_server._publish_look(canvas_server.state(), "look", {"id": "x", "lane": "magnus"})
    assert isinstance(n, int)


def _fn(name: str) -> str:
    return _block(PAGE, f"function {name}(")


def test_a_whole_lane_look_reports_too():
    """mizar F1: `look --all` (or no id) fits the whole lane and reported nothing, while the server
    stamped it sent: it read as a look that never arrived."""
    assert 'fit(true); reportLook(lookReq(msg, "look"), "framed", { whole: true });' in PAGE


def test_a_parked_look_that_a_newer_move_replaces_reports_superseded():
    """mizar F2: a look parked while the canvas was hidden, then overwritten, dropped its request."""
    assert "supersedeParked();" in _fn("explicitCamera")
    at = _fn("lookAt")
    assert at.index("supersedeParked();") < at.index("lookWhenShown = {")
    sp = _fn("supersedeParked")
    assert 'reportLook(lookWhenShown.req, "superseded")' in sp


def test_each_ending_reports_exactly_once_and_the_shown_rerun_keeps_its_request():
    at, wait = _fn("lookAt"), _fn("lookOrWait")
    assert at.count("reportLook(") == 3                      # parked_hidden, framed, following (no size yet)
    assert wait.count("reportLook(") == 3                    # waiting (the page got it), superseded, expired
    assert 'Object.assign({}, t.req, { kind: "shown" })' in PAGE   # its at and t0, not a new request


def test_the_page_reports_each_outcome_of_a_look():
    """The page side, read from page.py: every branch a look can end in reports, carrying its request."""
    look = re.search(r"function lookOrWait\(selector, how, cardOnly, req\) \{.*?\n  \}\n", PAGE, re.S).group(0)
    # G2: found and settled ride along, and what replaced it (test_look_follow_glides runs it)
    assert 'reportLook(p.req, "superseded", Object.assign({ by: p.by || "look" }, lookFound(p)))' in look
    assert 'reportLook(p.req, "expired", lookFound(p))' in look
    at = re.search(r"function lookAt\(el, card, selector, how, req\) \{.*?\n  \}\n", PAGE, re.S).group(0)
    assert 'reportLook(req, "parked_hidden")' in at and 'reportLook(req, "framed")' in at
    assert 'lookWhenShown = { el, margin: how.margin, selector, how, req }' in at
    report = re.search(r"function reportLook\(req, outcome, extra\) \{.*?\n  \}\n", PAGE, re.S).group(0)
    for k in ("page_age_s", "visible", "shown", "waited_ms", "/canvas/look-outcome"):
        assert k in report, k
    # The two SSE handlers tag their request and report a look meant for another lane.
    assert 'lookOrWait(msg.selector, POINT_LOOK, false, lookReq(msg, "point"))' in PAGE
    assert 'lookOrWait(msg.id, LOOK, false, lookReq(msg, "look"))' in PAGE
    assert PAGE.count('reportLook(lookReq(msg, "point"), "other_lane")') == 1
    assert PAGE.count('reportLook(lookReq(msg, "look"), "other_lane")') == 1
