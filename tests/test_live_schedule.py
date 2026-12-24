"""A live board keeps itself current while hidden, and counts fresh from its last refresh.

JJ: "make sure that the task frame We have one that is recent and works and is using
the live frames." The tasks board refreshed itself only while drawn, and the canvas stops drawing a frame 24 h stale, so
a board nobody looked at froze and stayed frozen. Now a manifest action may carry `every_s`, which the server
runs on that schedule as `schedule`; a refresh whose data is unchanged touches data.json, and the watcher counts a live
frame's age from its files, so a current board never ages off. Light: real temp folders, a real python subprocess per
act, the server's schedule pass on a stand-in session. No server, no browser.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import types
from pathlib import Path

import pytest

from command_bridge import live, server
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas import watcher as watcher_mod
from command_bridge.canvas.watcher import SETTLE, Watcher


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_LIVE_HOME", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    live._acts.clear()


# Data is the count of runs so far plus a fixed board, so the same board can be returned unchanged on request.
SCRIPT = """import json, sys
req = json.loads(sys.stdin.read())
same = (req["data"] or {}).get("board") == "b" and req["action"] == "refresh_same"
sys.stdout.write(json.dumps({"data": {"board": "b"} if same else {"board": "b", "n": (req["data"] or {}).get("n", 0) + 1},
                             "result": {"who": req["who"]}}))
"""
CTX = {"session": "main", "who": "test", "lanes": [], "roster": {}, "session_dir": "x"}


def _frame(root: Path, lane: str = "magnus", fid: str = "board", actions: dict | None = None, trust: bool = True) -> Path:
    folder = root / lane / f"{fid}{live.FOLDER_SUFFIX}"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("<p>board</p>", encoding="utf-8")
    (folder / "board.py").write_text(SCRIPT, encoding="utf-8")
    (folder / live.MANIFEST).write_text(json.dumps({"page": "index.html", "actions": actions or {
        "refresh": {"argv": ["{python}", "board.py"], "args": [], "every_s": 120}}}), encoding="utf-8")
    if trust:
        assert live.trust(root / lane, fid, CTX)["trusted"]
    return folder


# ---- the manifest ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("given, args, want", [
    (600, [], 600.0),
    (5, [], live.EVERY_MIN_S),            # a board can't ask for more than one run a minute
    (None, [], None),
    (0, [], None),
    (-60, [], None),
    (True, [], None),                     # a bool is not a number of seconds
    ("600", [], None),
    (600, ["cell"], None),                # nobody is there to supply its args
])
def test_every_s_is_read_only_as_a_number_for_an_action_without_args(tmp_path, given, args, want):
    a = {"argv": ["{python}", "board.py"], "args": args}
    if given is not None:
        a["every_s"] = given
    f = tmp_path / "x.live"
    f.mkdir()
    (f / live.MANIFEST).write_text(json.dumps({"actions": {"refresh": a}}), encoding="utf-8")
    m = live.manifest(f)
    assert m is not None and m["actions"]["refresh"]["every_s"] == want


def test_schedule_lists_each_scheduled_action_of_each_live_frame(tmp_path):
    root = tmp_path / "main.canvas"
    _frame(root, "magnus", "tasks", trust=False)
    _frame(root, "vela", "tasks", trust=False, actions={
        "refresh": {"argv": ["{python}", "board.py"], "every_s": 600},
        "move": {"argv": ["{python}", "board.py"], "args": ["cell"], "every_s": 600}})      # has args: never
    _frame(root, "rigel", "chart", trust=False, actions={"refresh": {"argv": ["{python}", "board.py"]}})
    (root / "rigel" / "notes.md").write_text("# not live", encoding="utf-8")
    (root / "magnus" / "2026-11-01").mkdir()                                                # an archive folder
    assert live.schedule(root) == [("magnus", "tasks", "refresh", 120.0), ("vela", "tasks", "refresh", 600.0)]


def test_schedule_of_a_missing_canvas_is_empty(tmp_path):
    assert live.schedule(tmp_path / "nope") == []


# ---- the server's pass ----------------------------------------------------------------------------------------------

@pytest.fixture
def room(tmp_path, monkeypatch):
    root = tmp_path / "main.canvas"
    monkeypatch.setattr(canvas, "canvas_root", lambda session: root)
    monkeypatch.setattr(server, "_live_ctx", lambda st: {"lanes": [], "roster": {}, "session_dir": "x"})
    monkeypatch.setattr(server, "_live_viewport", lambda session, lane: None)
    stamps: list[dict] = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, event, **kw: stamps.append({"event": event, **kw}))
    # (a page of his connected and on screen, never having said otherwise: every frame runs at its own every_s)
    return root, types.SimpleNamespace(session="main", clients={"page"}, native_clients={}, page_views={}), stamps


def _pass(st, last, now):
    return asyncio.run(server._live_schedule_pass(st, last, now=now))


def _age(folder: Path, seconds: float) -> None:
    """Every file of the frame, and the folder, last written `seconds` ago."""
    t = time.time() - seconds
    for p in [*folder.iterdir(), folder]:
        os.utime(p, (t, t))


def test_a_scheduled_action_runs_once_its_data_is_every_s_old(room):
    root, st, stamps = room
    folder = _frame(root)                                                 # every_s 120
    last: dict = {}
    _age(folder, 60)
    assert _pass(st, last, 1000.0) == []                                  # 60 s old: not yet
    _age(folder, 200)
    ran = _pass(st, last, 1001.0)
    assert [r["ok"] for r in ran] == [True] and ran[0]["data"] == {"who": live.SCHEDULE_WHO}
    assert live.read_data(folder) == {"version": 1, "data": {"board": "b", "n": 1}}
    assert _pass(st, last, 1002.0) == []                                  # just written: fresh
    assert [(s["who"], s["lane"], s["frame"], s["ok"]) for s in stamps if s["event"] == "live_action"] == \
        [("schedule", "magnus", "board", True)]


def test_a_restart_neither_resets_the_clock_nor_reruns_a_fresh_board(room):
    """Review of a47a763: the clock lived only in memory, so a server restarted more often than every_s never ran a
    board. Now a fresh process (an empty `last`) runs a stale board at once and leaves a fresh one alone."""
    root, st, _ = room
    folder = _frame(root)
    _age(folder, 200)
    assert len(_pass(st, {}, 5.0)) == 1                                   # just started, board stale: runs
    assert _pass(st, {}, 6.0) == []                                       # restarted again, board fresh: doesn't


def test_a_board_dated_in_the_future_is_due_not_fresh(room):
    root, st, _ = room
    folder = _frame(root)
    _age(folder, -86400)                                                  # a day ahead of the clock
    assert len(_pass(st, {}, 0.0)) == 1


def test_a_refresh_his_page_made_counts(room):
    root, st, _ = room
    folder = _frame(root)
    _age(folder, 200)
    assert live.act(root / "magnus", "board", "refresh", {}, CTX, 0)["ok"]   # his open page refreshed it
    assert _pass(st, {}, 1.0) == []


def test_an_untrusted_frame_never_runs_and_is_retried_only_every_s(room):
    root, st, stamps = room
    folder = _frame(root, trust=False)
    _age(folder, 200)
    last: dict = {}
    assert [r["error"]["code"] for r in _pass(st, last, 0.0)] == ["not_trusted"]
    assert _pass(st, last, 30.0) == []                                    # the next tick: not again
    assert [r["error"]["code"] for r in _pass(st, last, 121.0)] == ["not_trusted"]
    assert not (folder / live.DATA).exists()                              # nothing written
    assert [s["code"] for s in stamps if s["event"] == "live_action"] == ["not_trusted"] * 2


def test_a_frame_edited_after_its_pin_stops_running(room):
    root, st, _ = room
    folder = _frame(root)
    (folder / "board.py").write_text(SCRIPT + "\n# changed\n", encoding="utf-8")
    _age(folder, 200)
    assert [r["error"]["code"] for r in _pass(st, {}, 0.0)] == ["not_trusted"]


def test_trust_says_what_it_will_run_unattended(tmp_path):
    root = tmp_path / "main.canvas"
    _frame(root, trust=False)
    r = live.trust(root / "magnus", "board", CTX)
    assert r["trusted"] and r["schedule"] == {"refresh": 120.0}


def test_with_no_page_on_screen_a_frame_runs_at_most_every_unseen_period(room):
    """Nobody can see a board while no page of his is on screen: it still keeps itself current, ten minutes apart."""
    root, st, _ = room
    st.clients = set()                                                    # no page connected
    folder = _frame(root)                                                 # every_s 120
    last: dict = {}
    _age(folder, 200)
    assert _pass(st, last, 1000.0) == [], "120 s old is not due while nobody sees it"
    _age(folder, server.config.LIVE_UNSEEN_EVERY_S + 10)
    assert [r["ok"] for r in _pass(st, last, 1001.0)] == [True], "it still keeps itself current while hidden"
    st.clients, st.page_views = {"page"}, {"p": {"visible": False, "at": time.time()}}     # a page, hidden
    _age(folder, 200)
    assert _pass(st, last, 2000.0) == []


def test_a_page_that_comes_on_screen_gets_every_stale_frame_at_once_not_at_the_next_tick(room, monkeypatch):
    """Through the schedule loop itself: with no page, a 200 s old frame waits; a page connects and calls
    _live_wake (the socket handler and a view report back on screen both do) and the frame runs at once."""
    root, st, _ = room
    st.clients = set()
    folder = _frame(root)                                                 # every_s 120
    _age(folder, 200)
    hub = types.SimpleNamespace(sessions={"main": st}, live_wake=None)
    st.hub = hub
    monkeypatch.setattr(server.config, "LIVE_SCHEDULE_TICK_S", 60.0)

    async def go():
        hub.live_wake = asyncio.Event()
        task = asyncio.create_task(server._live_schedule_loop({"state": st}))
        await asyncio.sleep(0.5)
        before = live.read_data(folder)
        st.clients = {"page"}                                             # a page connects
        server._live_wake(st)
        for _ in range(100):
            if live.read_data(folder) != before:
                break
            await asyncio.sleep(0.1)
        task.cancel()
        return before, live.read_data(folder)
    before, after = asyncio.run(go())
    assert before != after and after["data"]["n"] == 1, "it ran within seconds of the page, not at the 60 s tick"


def test_a_view_report_back_on_screen_wakes_the_schedule(monkeypatch):
    st = server.TunnelState("lw", token=None)
    monkeypatch.setattr(server, "_session_of", lambda r: st)
    monkeypatch.setattr(server, "_check", lambda r, s: (True, ""))
    st.page_views["p"] = {"visible": False, "at": time.time(), "seq": 1}

    class _Req:
        def __init__(self, body):
            self._body = body
            self.method = "POST"
            self.query = {}
            self.app = {}

        async def json(self):
            return self._body
    st.hub.live_wake.clear()
    asyncio.run(server.handle_page_view(_Req({"id": "p", "load": "l", "visible": True, "open": False, "lane": None,
                                              "frame": None, "seq": 2})))
    assert st.hub.live_wake.is_set()


def test_a_page_socket_that_connects_wakes_the_schedule(monkeypatch, tmp_path):
    """The socket handler itself, over a real in-process socket: connecting is enough, no view report needed."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("lw", token=None)
    app = web.Application()
    app["state"], app["lan"] = st, None
    app.router.add_get("/ws", server.handle_ws)

    async def go():
        async with TestClient(TestServer(app)) as c:
            assert not st.hub.live_wake.is_set()
            ws = await c.ws_connect("/ws")
            await ws.receive_json(timeout=5)
            woke = st.hub.live_wake.is_set()
            await ws.close()
            return woke
    assert asyncio.run(go()), "a page connected and the live schedule was left asleep"


def test_the_schedule_loop_starts_with_the_server():
    app = server.build_app(session="live-schedule-test", token="t")
    assert server._start_live_schedule in app.on_startup
    assert server._stop_live_schedule in app.on_cleanup


# ---- freshness: an unchanged refresh counts, and the watcher reads it -----------------------------------------------

def test_the_watcher_dates_a_touched_live_folder_by_its_files(tmp_path):
    folder = _frame(tmp_path, trust=False)
    old = time.time() - 3 * 86400
    for p in [folder, *folder.iterdir()]:
        os.utime(p, (old, old))
    (folder / live.DATA).write_text(json.dumps({"version": 1, "data": {}}), encoding="utf-8")   # new file: dir moves
    os.utime(folder, (old, old))                                                                # ...put it back
    now = time.time()
    os.utime(folder / live.DATA, (now, now))
    assert abs(watcher_mod._touched_at(folder) - now) < 1
    assert watcher_mod._touched_at(folder) - folder.stat().st_mtime > 86400


def test_a_stale_hidden_board_comes_back_when_a_refresh_finds_it_unchanged(tmp_path, monkeypatch):
    """The whole loop: a board last written 3 days ago is hidden; a refresh returns the same data, so nothing is written,
    yet the frame is drawn again, because the touch made it fresh."""
    root = tmp_path / "main.canvas"
    folder = _frame(root, actions={"refresh_same": {"argv": ["{python}", "board.py"], "every_s": 600}})
    (folder / live.DATA).write_text(json.dumps({"version": 3, "data": {"board": "b"}}), encoding="utf-8")
    old = time.time() - 3 * 86400
    for p in [*folder.iterdir(), folder]:          # the folder too: a fresh folder date would hide a watcher fault
        os.utime(p, (old, old))
    store = fs.FolderStore(root)
    st = canvas.state()
    monkeypatch.setattr(st, "store", store)
    monkeypatch.setattr(canvas, "_store", store)
    st.lanes.pop("magnus", None)
    try:
        lanes, _, _ = store.load()
        st.lanes["magnus"] = lanes["magnus"]
        assert st.lanes["magnus"]["board"].get("hidden"), "a 3-day-old board should start hidden"
        w = Watcher(store, canvas._on_file_upsert, canvas._on_file_delete, canvas._on_lane_shrunk,
                    on_touched=canvas._on_file_touched)
        w.scan(0.0)
        r = live.act(root / "magnus", "board", "refresh_same", {}, CTX, 3)
        assert r["ok"] and r["changed"] is False, r
        w.scan(1.0)
        w.scan(1.0 + SETTLE + 0.01)
        assert not st.lanes["magnus"]["board"].get("hidden"), "the refreshed board is still hidden"
        assert live.read_data(folder)["version"] == 3
        assert w.ingested == 0, "an unchanged refresh re-rendered the board on every page"
    finally:
        st.lanes.pop("magnus", None)
