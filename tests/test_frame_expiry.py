"""A frame last edited more than a day ago is not rendered; showing it brings it back.

JJ: *"Twenty-four hour old frames should archive automatically."* · *"Or like we
should f maybe not archive, we should filter out frames that are older than twenty-four hours and not
render them."* The canvas page held every lane's frames (1,344 files, 62,000 DOM nodes, 215 MB of heap in
the iframe), and his long-open page sat at "Nothing drawn yet" until a full refresh.

The seam is the server's canvas: real files in a temp lane folder, the real watcher driven with an explicit
clock, the real `apply` ops and the SSE events they fan out. The page half is
`test_frame_expiry_page.py`. No server is started, so a live session on :8765 is untouched.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import queue
import time
import types
from pathlib import Path
from typing import Any

import pytest

from command_bridge import cli, config, server
from command_bridge.canvas import aio
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas import watcher as watcher_mod
from command_bridge.canvas.watcher import SETTLE, Watcher

LANE, BG = "expirelive", "expirebg"
HOUR = 3600.0
DAY = 24 * HOUR


def _forget() -> None:
    st = canvas.state()
    for lane in (LANE, BG):
        for d in (st.lanes, st.look_held, st.point, st.shown, st.geometry, st.viewport, st.armed):
            d.pop(lane, None)


class Board:
    """A lane folder on disk, a watcher driven by hand, and what his page would have been sent."""

    def __init__(self, root: Path, store: fs.FolderStore, q: queue.Queue) -> None:
        self.root, self.store, self.q = root, store, q
        self.t = 1.0
        self.watcher = Watcher(store, canvas._on_file_upsert, canvas._on_file_delete, canvas._on_lane_shrunk,
                               on_touched=canvas._on_file_touched)
        self.watcher.scan(0.0)

    def path(self, name: str, lane: str = LANE) -> Path:
        return self.root / lane / name

    def put(self, name: str, age_s: float = 0.0, text: str | None = None, lane: str = LANE) -> Path:
        """A frame file, last edited `age_s` ago."""
        p = self.path(name, lane)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text if text is not None else "# %s" % name, encoding="utf-8")
        if age_s:
            then = time.time() - age_s
            os.utime(p, (then, then))
        return p

    def restart(self) -> None:
        """What a server restart does: the lanes come back from disk and nothing else survives."""
        self.events()
        _forget()
        lanes, _, _ = self.store.load()
        canvas.state().lanes.update(lanes)
        for lane in lanes:
            canvas._on_lane_shrunk(lane)

    def persist(self) -> None:
        self.store.write(canvas._canvas_snapshot())

    def scan(self) -> None:
        self.watcher.scan(self.t)
        self.t += SETTLE + 0.01
        self.watcher.scan(self.t)
        self.t += 1.0

    def events(self) -> list[tuple[str, dict]]:
        out = []
        while True:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                return out

    def sent(self, lane: str = LANE) -> list[str]:
        """The ids a page connecting now is sent: what its canvas holds."""
        backlog, lane_ids, _ = canvas.replay(canvas.state())
        ids = [f["id"] for ln, f in backlog if ln == lane]
        assert sorted(ids) == sorted(lane_ids.get(lane, [])), "sync and the backlog must agree"
        return ids


@contextlib.contextmanager
def open_board(tmp_path, monkeypatch):
    """The board, plain, so test_image_sidecars builds the same fixture in its own scope instead of importing it."""
    root = tmp_path / "expiry.canvas"
    store = fs.FolderStore(root)
    monkeypatch.setattr(canvas, "_store", store)
    monkeypatch.setattr(canvas, "_live", LANE)
    # A clean board, not just this module's two lanes: the canvas state is shared, and lanes another test file
    # left in it (test_canvas, test_canvas_folder) were written into this folder's index by `persist`, with
    # no files, so `doctor` counted them (test_the_index_keeps_every_hidden_frame failed in that order only).
    st = canvas.state()
    for name in ("lanes", "geometry"):
        monkeypatch.setattr(st, name, {})
    _forget()
    q: queue.Queue = queue.Queue()
    canvas.state().subscribers.append(q)
    try:
        yield Board(root, store, q)
    finally:
        canvas.state().subscribers.remove(q)
        _forget()


@pytest.fixture()
def board(tmp_path, monkeypatch):
    with open_board(tmp_path, monkeypatch) as b:
        yield b


def swept(now: float, lane: str = LANE) -> list[str]:
    """What one sweep hid on `lane`. The session's other lanes may hold what earlier tests left."""
    return canvas.sweep_expired(canvas.state(), now=now).get(lane, [])


def snapshot(root: Path) -> dict[str, tuple[int, bytes]]:
    """Every frame file with its mtime and bytes. The index is the tool's own and is left out."""
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes())
            for p in sorted(root.rglob("*")) if p.is_file() and p.name != fs.INDEX}


def status(lane: str | None = None, clients: bool = False) -> dict:
    """`GET /canvas/status` through the real handler, with a real (mocked) request: the handler reads `request.app`
    for the pages showing a lane, which a bare stand-in for the query does not have."""
    from aiohttp.test_utils import make_mocked_request
    req: Any = make_mocked_request("GET", "/canvas/status" + (f"?lane={lane}" if lane else ""))
    resp: Any = asyncio.run(aio.handle_canvas_status(req))
    return json.loads(resp.text)


# ---- 1. an old frame is not sent to the page ------------------------------------------------------

def test_the_age_is_a_setting_documented_in_env_example(monkeypatch):
    key = "COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H"
    assert key in {s["key"] for s in config.SETTINGS}
    assert key in (Path(__file__).parent.parent / ".env.example").read_text(encoding="utf-8")
    monkeypatch.delenv(key, raising=False)
    assert config.canvas_frame_max_age_s() == DAY
    monkeypatch.setenv(key, "0.5")
    assert config.canvas_frame_max_age_s() == 1800
    monkeypatch.setenv(key, "not a number")
    assert config.canvas_frame_max_age_s() == DAY


def test_an_old_file_is_not_sent_to_a_page_connecting(board):
    board.put("old.md", age_s=DAY + 60)
    board.put("new.md", age_s=60)
    board.restart()
    assert board.sent() == ["new"]


def test_a_file_dropped_in_with_an_old_mtime_is_never_sent(board):
    board.put("old.md", age_s=2 * DAY)
    board.scan()
    assert [e for e, _ in board.events() if e == "frame"] == []
    assert board.sent() == []
    assert canvas.state().lanes[LANE]["old"]["hidden"] is True


def test_zero_turns_the_expiry_off(board, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H", "0")
    board.put("ancient.md", age_s=400 * DAY)
    board.restart()
    canvas.sweep_expired(canvas.state())
    assert board.sent() == ["ancient"]


# ---- 2. crossing the line while a page is open ----------------------------------------------------

def test_a_frame_crossing_the_line_drops_off_an_open_page(board):
    board.put("a.md")
    board.put("b.md")
    board.scan()
    board.events()
    a = canvas.state().lanes[LANE]["a"]
    then = time.time() + DAY + 60
    a["mtime"] = time.time() + 2 * DAY     # `a` was edited later than `b`: only `b` crosses
    assert swept(now=then) == ["b"]
    events = [(e, p) for e, p in board.events() if p.get("lane") == LANE]
    assert [p["id"] for e, p in events if e == "remove"] == ["b"]
    assert [p["count"] for e, p in events if e == "hidden"] == [1]
    assert board.sent() == ["a"]
    assert swept(now=then) == [], "one drop per crossing"


def test_backdating_a_rendered_file_drops_it(board):
    p = board.put("a.md")
    board.scan()
    board.events()
    then = time.time() - DAY - 60
    os.utime(p, (then, then))
    board.scan()
    assert [p["id"] for e, p in board.events() if e == "remove"] == ["a"]
    assert board.sent() == []


def test_the_watcher_thread_runs_the_sweep(board, monkeypatch):
    monkeypatch.setattr(watcher_mod, "FALLBACK_POLL", 0.02)
    monkeypatch.setattr(watcher_mod, "POLL", 0.02)
    monkeypatch.setattr(watcher_mod, "CANVAS_FRAME_SWEEP_S", 0.0)
    ticks: list[int] = []
    w = Watcher(board.store, canvas._on_file_upsert, canvas._on_file_delete, on_tick=lambda: ticks.append(1))
    w.start()
    try:
        deadline = time.monotonic() + 5
        while not ticks and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        w.stop()
    assert ticks, "the running watcher never swept"


def test_a_page_connecting_after_the_line_gets_no_stale_frame(board):
    """The stream sweeps first, so a page connecting between two sweeps is not sent a frame it would
    have to drop a moment later."""
    board.put("a.md")
    board.scan()
    board.events()
    canvas.state().lanes[LANE]["a"]["mtime"] = time.time() - DAY - 60
    assert board.sent() == []
    assert [m["id"] for e, m in board.events() if e == "remove"] == ["a"], "and the pages already open drop it"


# ---- 3. showing it brings it back -----------------------------------------------------------------

def old_board(board) -> None:
    board.put("old.md", age_s=2 * DAY)
    board.put("new.md")
    board.restart()
    assert board.sent() == ["new"]


def frame_then(events: list[tuple[str, dict]], then: str) -> None:
    """The frame's event reached the page before the camera's, so the camera has a card to go to."""
    names = [e for e, _ in events]
    assert "frame" in names and then in names, names
    assert names.index("frame") < names.index(then), names


@pytest.mark.parametrize("route,payload,then", [
    ("/point", {"selector": "old"}, "point"),
    ("/point", {"selector": "old", "look": True}, "point"),
    ("/point", {"selector": "old:some-node", "look": True}, "point"),
    ("/look", {"id": "old"}, "look"),
])
def test_point_and_look_bring_a_hidden_frame_back(board, route, payload, then):
    old_board(board)
    code, body = canvas.apply(route, {**payload, "lane": LANE})
    assert code == 200, body
    frame_then(board.events(), then)
    assert sorted(board.sent()) == ["new", "old"]


def test_it_counts_as_fresh_for_another_day_without_touching_the_file(board):
    """The record, not the file: `os.utime` would trip the writing agent's "file changed since read"
    guard (the reason `folder.py` gives for never stamping an id into a frame file), and it would read as
    an edit to `canvas_check` and to the landing on the latest edited frame."""
    old_board(board)
    before = snapshot(board.root)
    canvas.apply("/point", {"selector": "old", "lane": LANE})
    assert snapshot(board.root) == before
    now = time.time()
    assert swept(now=now + 23 * HOUR) == []
    assert sorted(swept(now=now + 25 * HOUR)) == ["new", "old"]


def test_a_show_survives_a_restart_at_once(board):
    """Written straight away, not on the debounce: a stop right after a show must not lose it."""
    old_board(board)
    canvas.apply("/point", {"selector": "old", "lane": LANE})
    entries = {e["id"]: e for e in board.store.read_index(LANE) or []}
    assert entries["old"]["shown"] > time.time() - 60
    board.restart()
    assert sorted(board.sent()) == ["new", "old"]


def test_a_returning_frame_takes_a_free_spot(board):
    """Its old position is days stale and the board may have been re-packed around the gap: like a new
    frame, it goes where the page has room."""
    board.put("old.md", age_s=2 * DAY)
    board.path(fs.INDEX).write_text(json.dumps({"version": 1, "frames": [
        {"id": "old", "file": "old.md", "x": 90000, "y": 90000}]}), encoding="utf-8")
    board.restart()
    assert canvas.state().lanes[LANE]["old"]["at"] == [90000, 90000], "kept while hidden"
    canvas.apply("/point", {"selector": "old", "lane": LANE})
    sent = next(p for e, p in board.events() if e == "frame")
    assert "at" not in sent


def test_a_cue_mark_at_a_hidden_frame_brings_it_back(board):
    old_board(board)
    code, body = canvas.apply("/cue", {"text": "the [point:old] frame", "seconds": 2, "lane": LANE})
    assert code == 200, body
    frame_then(board.events(), "cue")


def test_a_point_at_a_node_only_a_hidden_frame_names_says_which_frame(board):
    board.put("old.md", age_s=2 * DAY, text="# the rare-node here")
    board.put("new.md")
    board.restart()
    code, body = canvas.apply("/point", {"selector": "rare-node", "lane": LANE})
    assert code == 404
    assert body["code"] == "in_hidden_frame"
    assert body["named_in"] == ["old"]
    assert "old:rare-node" in body["remedy"]


def test_a_link_click_can_bring_a_frame_back(board):
    old_board(board)
    code, body = canvas.apply("/reveal", {"id": "old", "lane": LANE})
    assert (code, body["ok"]) == (200, True)
    assert sorted(board.sent()) == ["new", "old"]
    assert canvas.apply("/reveal", {"id": "never", "lane": LANE})[0] == 404


# ---- `say --show`, through the real handler -------------------------------------------------------

class _Sock:
    def __init__(self) -> None:
        self.seq: list[dict] = []

    async def send_json(self, payload):
        self.seq.append(payload)

    async def send_bytes(self, data):
        pass


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self.remote = "127.0.0.1"
        self.headers: dict = {}
        self.query: dict = {}
        self.cookies: dict = {}
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture()
def voice(board, monkeypatch, tmp_path):
    monkeypatch.setattr(server.tts, "synthesize", lambda *a, **k: (b"\x00\x00" * 400, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    st = server.TunnelState(canvas.default_session(), token=None)
    st.lanes = server.lanes_mod.LaneRegistry(LANE)
    st.lanes.add(BG)
    st.lanes.switch(LANE)
    st.channel_open = True
    st.cues_enabled = False
    st.consumed_cursor = -1
    canvas.set_live(LANE)
    sock = _Sock()
    st.clients.add(sock)
    return st, sock


def say(state, lane: str, show: str) -> tuple[int, dict]:
    body = {"text": "on screen, the old one", "lane": lane, "show": show}
    resp: Any = asyncio.run(server.handle_say(_Req(state, body)))    # type: ignore[arg-type]
    return resp.status, json.loads(resp.text or "{}")


def test_say_show_brings_a_hidden_frame_back(board, voice):
    state, _ = voice
    board.put("old.md", age_s=2 * DAY)
    board.restart()
    status_, body = say(state, LANE, "old")
    assert status_ == 200, body
    assert board.sent() == ["old"]


def test_a_held_clip_replaying_on_an_expired_frame_brings_it_back(board, voice):
    """Said off-lane (which brought it back), then he stays away past another 24 h. When he switches
    the clip plays, and its frame has to be there."""
    state, sock = voice
    board.put("old.md", age_s=2 * DAY, lane=BG)
    board.restart()
    status_, body = say(state, BG, "old")
    assert status_ == 200 and body["held_off_lane"] is True, body
    assert board.sent(BG) == ["old"]

    later = time.time() + DAY + 60
    assert canvas.sweep_expired(canvas.state(), now=later)[BG] == ["old"]
    assert board.sent(BG) == []
    board.events()
    sock.seq.clear()

    asyncio.run(server._set_lane(state, BG, why="tap"))

    assert board.sent(BG) == ["old"], "the frame the clip is about must be on his canvas"
    assert any(e == "frame" and p["id"] == "old" for e, p in board.events())
    clips = [p for p in sock.seq if p.get("type") == "audio_header" and p.get("show") == "old"]
    assert clips, "the clip still played with its frame"


def test_a_held_look_replays_onto_a_frame_that_is_there(board):
    board.put("old.md", age_s=2 * DAY, lane=BG)
    board.restart()
    assert canvas.apply("/look", {"id": "old", "lane": BG})[1]["held"] is True
    canvas.sweep_expired(canvas.state(), now=time.time() + DAY + 60)
    board.events()
    canvas.set_live(BG)
    frame_then(board.events(), "look")
    assert board.sent(BG) == ["old"]


def test_handle_say_itself_brings_a_held_clips_frame_back(board, voice):
    """Off-lane nothing plays, so `_send_clip` has not run: the accepted say is what revived it."""
    state, _ = voice
    board.put("old.md", age_s=2 * DAY, lane=BG)
    board.restart()
    status_, body = say(state, BG, "old")
    assert status_ == 200 and body["held_off_lane"] is True, body
    assert any(e == "frame" and p["id"] == "old" for e, p in board.events())
    assert canvas.shown_frame(BG)["id"] == "old"     # type: ignore[index]  # the next say's gate measures it


def cli_say(state, monkeypatch, lane: str, show: str) -> dict:
    """`command-bridge say --show` through the real `cmd_say`: its look and its /say reach the real
    handlers. Nothing but the HTTP hop is cut."""
    def route(session, path, payload=None):
        if path.startswith("/canvas/status"):
            return status(lane)
        if path.startswith("/canvas/"):
            return canvas.apply(path[len("/canvas"):], payload or {})[1]
        assert path == "/say", path
        resp: Any = asyncio.run(server.handle_say(_Req(state, payload)))     # type: ignore[arg-type]
        return json.loads(resp.text or "{}")
    monkeypatch.setattr(cli, "_request", route)
    args = types.SimpleNamespace(session=state.session, text="on screen, the old one", voice=None, now=False,
                                 lane=lane, timings=False, show=show, verify=False)
    return cli.cmd_say(args)


def test_an_accepted_cli_say_moves_the_camera_on_a_visible_frame(board, voice, monkeypatch):
    """On the live lane the look goes out when the say is accepted, ahead of the clip; off it is
    `rides_clip`."""
    state, _ = voice
    board.put("new.md")
    board.restart()
    out = cli_say(state, monkeypatch, LANE, "new")
    assert not out.get("error"), out
    names = [e for e, _ in board.events()]
    assert "look" in names, names
    assert canvas.shown_frame(LANE)["id"] == "new"   # type: ignore[index]


def test_cli_say_show_brings_a_hidden_frame_back_and_the_clip_carries_it(board, voice, monkeypatch):
    state, sock = voice
    board.put("old.md", age_s=2 * DAY)
    board.restart()
    out = cli_say(state, monkeypatch, LANE, "old")
    assert not out.get("error"), out
    assert any(e == "frame" and p["id"] == "old" for e, p in board.events())
    assert board.sent() == ["old"]
    assert [p["show"] for p in sock.seq if p.get("type") == "audio_header" and p.get("show")] == ["old"]


def unread_turn(state, lane: str) -> None:
    now = time.time()
    server.store.append_turn(session=state.session, text="wait, one more thing", t_start=now, t_end=now,
                             addressed=True, reason="test", lane=lane, stamp_lane=True)


def assert_untouched(board, before: dict) -> None:
    assert [e for e, p in board.events() if e in ("frame", "look")] == [], "his board changed"
    assert board.sent() == []
    assert canvas.state().lanes[LANE]["old"]["hidden"] is True
    assert "shown_at" not in canvas.state().lanes[LANE]["old"]
    assert snapshot(board.root) == before


def test_a_say_refused_for_an_unread_turn_changes_nothing_on_his_board(board, voice, monkeypatch):
    state, _ = voice
    board.put("old.md", age_s=2 * DAY)
    board.restart()
    before = snapshot(board.root)
    unread_turn(state, LANE)
    out = cli_say(state, monkeypatch, LANE, "old")
    assert out["code"] == config.UNREAD_REFUSAL_CODE, out
    assert_untouched(board, before)


def test_a_say_refused_while_he_speaks_changes_nothing_on_his_board(board, voice, monkeypatch):
    state, _ = voice
    board.put("old.md", age_s=2 * DAY)
    board.restart()
    before = snapshot(board.root)
    monkeypatch.setattr(state, "talking", lambda amplitude=True: True)
    out = cli_say(state, monkeypatch, LANE, "old")
    assert out["code"] == config.SPEAKING_REFUSAL_CODE, out
    assert_untouched(board, before)


def test_handle_say_refused_changes_nothing_either(board, voice):
    """The server half alone, for a caller that posts /say with no look ahead of it."""
    state, _ = voice
    board.put("old.md", age_s=2 * DAY)
    board.restart()
    before = snapshot(board.root)
    unread_turn(state, LANE)
    status_, body = say(state, LANE, "old")
    assert status_ == 428 and body["code"] == config.UNREAD_REFUSAL_CODE, body
    assert_untouched(board, before)


@pytest.mark.parametrize("lane", [LANE, BG], ids=["live", "off_lane"])
def test_a_say_about_a_returning_frame_is_not_gated_on_the_last_one_shown(board, voice, monkeypatch, lane):
    """The verifier at 61f8938: `say --show oldB` refused `frame_not_landing`, "badold.mmd failed to
    render", and an agent following that remedy would redraw the wrong frame. `badold` was shown last and
    is inside the gate window, and this say is not about it."""
    state, sock = voice
    board.put("badold.mmd", text="graph LR; a-->b", lane=lane)
    board.put("oldb.md", age_s=2 * DAY, lane=lane)
    board.restart()
    code, body = canvas.apply("/look", {"id": "badold", "lane": lane})
    assert code == 200, body
    canvas.apply("/rendered", {"id": "badold", "error": "Parse error on line 1", "lane": lane})
    assert canvas.shown_frame(lane)["id"] == "badold"      # type: ignore[index]

    out = cli_say(state, monkeypatch, lane, "oldb")

    assert not out.get("error"), out
    assert sorted(board.sent(lane)) == ["badold", "oldb"]
    assert canvas.shown_frame(lane)["id"] == "oldb"        # type: ignore[index]


def test_a_say_about_the_bad_frame_itself_is_still_refused(board, voice, monkeypatch):
    """The gate is not switched off: it judges the frame the say is about, once that one is on the page."""
    state, _ = voice
    board.put("badold.mmd", text="graph LR; a-->b")
    board.restart()
    canvas.apply("/rendered", {"id": "badold", "error": "Parse error on line 1", "lane": LANE})
    out = cli_say(state, monkeypatch, LANE, "badold")
    assert out["code"] == config.FRAME_REFUSAL_CODE and out["frame"] == "badold", out


def test_a_clip_look_off_lane_leaves_a_hidden_frame_hidden(board):
    """`say --show`'s look from a lane he is not on, ahead of a say that may yet be refused."""
    board.put("old.md", age_s=2 * DAY, lane=BG)
    board.restart()
    code, body = canvas.apply("/look", {"id": "old", "clip": True, "lane": BG})
    assert code == 200 and body["held"] is True and body["deferred"], body
    assert [e for e, _ in board.events() if e == "frame"] == []
    assert board.sent(BG) == []
    assert "shown_at" not in canvas.state().lanes[BG]["old"]


def test_a_clip_look_off_lane_at_a_hidden_frame_leaves_the_shown_one(board):
    board.put("prev.md", lane=BG)
    board.put("old.md", age_s=2 * DAY, lane=BG)
    board.restart()
    canvas.apply("/look", {"id": "prev", "lane": BG})
    canvas.apply("/look", {"id": "old", "clip": True, "lane": BG})
    assert canvas.state().shown[BG]["id"] == "prev"


def test_a_say_at_a_frame_that_does_not_exist_is_still_refused(board, voice):
    state, _ = voice
    status_, body = say(state, LANE, "never")
    assert status_ == 404 and body["code"] == "no_such_frame"


# ---- 4. `_` files are exempt ----------------------------------------------------------------------

def test_an_underscore_file_always_renders(board):
    board.put("_status.md", age_s=30 * DAY)
    board.put("old.md", age_s=30 * DAY)
    board.restart()
    assert board.sent() == ["_status"]
    assert swept(now=time.time() + 90 * DAY) == []
    assert board.sent() == ["_status"]


# ---- 5. everything else that names a frame --------------------------------------------------------

def test_status_lists_hidden_frames_as_hidden(board):
    board.put("old.md", age_s=2 * DAY)
    board.put("new.md")
    board.restart()
    st = status(LANE)
    assert [f["id"] for f in st["lanes"][LANE]] == ["new"]
    hidden = st["hidden"][LANE]
    assert [h["id"] for h in hidden] == ["old"]
    assert hidden[0]["file"] == "old.md"
    assert hidden[0]["idle_h"] == pytest.approx(48, abs=0.5)
    assert st["hide_after_h"] == 24


def test_status_canvas_summary_says_which_are_hidden(board):
    board.put("old.md", age_s=2 * DAY)
    board.put("new.md")
    board.restart()
    args = types.SimpleNamespace(session=canvas.default_session(), lane=LANE, canvas=True, phone=False)
    out = cli._status_summary({"canvas": status(LANE)}, args)["canvas"]
    assert [f["id"] for f in out["frames"]] == ["new"]
    assert out["hidden"]["count"] == 1
    assert out["hidden"]["ids"] == ["old"]
    assert "point" in out["hidden"]["note"]


def test_canvas_check_says_nothing_about_a_frame_nobody_can_see(board):
    wall = "word " * 200
    board.put("old.md", age_s=2 * DAY, text=wall)
    board.put("new.md", text=wall)
    board.restart()
    issues = cli._canvas_issues(status(LANE), LANE)
    assert [i["id"] for i in issues] == ["new"]


def test_the_say_gate_reads_a_returned_frame_as_shown(board):
    old_board(board)
    assert canvas.shown_frame(LANE) is None
    canvas.apply("/point", {"selector": "old", "lane": LANE})
    assert canvas.shown_frame(LANE)["id"] == "old"          # type: ignore[index]
    assert "old" in [f["id"] for f in status(LANE)["lanes"][LANE]]


def test_relayout_leaves_hidden_frames_alone_and_says_so(board):
    board.put("old.md", age_s=2 * DAY)
    board.put("new.md")
    board.path(fs.INDEX).write_text(json.dumps({"version": 1, "frames": [
        {"id": "old", "file": "old.md", "x": 10, "y": 10},
        {"id": "new", "file": "new.md", "x": 20, "y": 20}]}), encoding="utf-8")
    board.restart()
    code, body = canvas.apply("/relayout", {"lane": LANE})
    assert code == 200
    assert body["hidden_untouched"] == 1
    assert canvas.state().lanes[LANE]["old"]["at"] == [10, 10]
    assert "at" not in canvas.state().lanes[LANE]["new"]


def test_lanes_gaps_only_count_what_is_rendered(board):
    """A lane whose survivors are left far apart re-packs, exactly as after a mass archive; the hidden
    frames between them do not hold the board open."""
    board.put("old.md", age_s=2 * DAY)
    board.put("a.md")
    board.put("b.md")
    board.path(fs.INDEX).write_text(json.dumps({"version": 1, "frames": [
        {"id": "a", "file": "a.md", "x": 0, "y": 0, "w": 100, "h": 100},
        {"id": "old", "file": "old.md", "x": 0, "y": 3000, "w": 100, "h": 100},
        {"id": "b", "file": "b.md", "x": 0, "y": 40000, "w": 100, "h": 100}]}), encoding="utf-8")
    board.restart()
    assert "at" not in canvas.state().lanes[LANE]["b"], "scattered survivors re-pack"
    assert canvas.state().lanes[LANE]["old"]["at"] == [0, 3000], "a hidden frame keeps its recorded place"


def test_the_gate_for_the_opening_canvas_counts_only_rendered_frames(board):
    """`has_frame` on a card means there is something to open: a lane of only old frames has nothing."""
    board.put("old.md", age_s=2 * DAY, lane=BG)
    board.restart()
    assert BG not in server._canvas_frame_lanes()
    assert BG not in {row["lane"] for row in canvas._lane_summary()}


def test_a_copy_of_an_old_frame_works_and_the_copy_is_fresh(board, monkeypatch):
    src = board.put("old.md", age_s=2 * DAY, lane=BG)
    before = src.stat().st_mtime_ns
    monkeypatch.setattr(canvas, "canvas_root", lambda session: board.root)
    args = types.SimpleNamespace(session="x", lane=LANE, from_lane=BG, frame="old", as_id="")
    out = cli._canvas_copy(args)
    assert out["copied"] is True, out
    dst = Path(out["path"])
    assert time.time() - dst.stat().st_mtime < 60
    assert src.stat().st_mtime_ns == before
    board.watcher.scan(board.t)
    board.scan()
    assert board.sent() == ["old"]
    assert fs.expired(canvas.state().lanes[LANE]["old"], time.time(), DAY) is False


def test_the_doctor_finds_nothing_wrong_with_a_hidden_frame_and_counts_it(board):
    board.put("old.md", age_s=2 * DAY)
    board.put("new.md")
    board.path(fs.INDEX).write_text(json.dumps({"version": 1, "frames": [
        {"id": "old", "file": "old.md"}, {"id": "new", "file": "new.md"}]}), encoding="utf-8")
    report = fs.doctor(board.root)
    assert report["ok"] is True and report["findings"] == 0
    assert report["hidden"] == {LANE: 1}


def test_the_doctor_reads_a_show_from_the_index(board):
    board.put("old.md", age_s=2 * DAY)
    board.path(fs.INDEX).write_text(json.dumps({"version": 1, "frames": [
        {"id": "old", "file": "old.md", "shown": time.time()}]}), encoding="utf-8")
    assert fs.doctor(board.root).get("hidden", {}) == {}


def test_shot_says_when_frames_are_not_in_the_picture(board, monkeypatch):
    from command_bridge import shot as shot_mod
    board.put("old.md", age_s=2 * DAY)
    board.restart()
    monkeypatch.setattr(cli, "read_runtime", lambda session: {"port": 1, "token": "t"})
    monkeypatch.setattr(cli, "_url_for", lambda rt, path: "http://x" + path)
    monkeypatch.setattr(shot_mod, "capture", lambda *a, **k: {"ok": True, "path": "p.png"})
    monkeypatch.setattr(cli, "_request", lambda session, path, *a: status(LANE))
    args = types.SimpleNamespace(session="s", url="", lane=LANE, out="p.png", viewport="1200x800",
                                 settle=0, color_scheme="")
    out = cli.cmd_shot(args)
    assert out["hidden_frames"] == 1
    assert "point" in out["hidden_note"]


def test_describe_says_it_for_each_command():
    commands = cli.DESCRIBE["commands"]
    for command, needle in (("relayout", "hidden_untouched"), ("point", "in_hidden_frame"),
                            ("point", "brings it back"), ("shot", "hidden_frames"),
                            ("canvas", "copy of a hidden frame"), ("canvas-doctor", "hidden"),
                            ("say", "hidden frame"), ("status", "canvas.hidden")):
        assert needle in json.dumps(commands[command]), (command, needle)


# ---- 7. nothing on disk moves ---------------------------------------------------------------------

def test_expiry_leaves_every_file_as_it_was(board):
    board.put("old.md", age_s=2 * DAY)
    board.put("new.md", age_s=60)
    board.put("_status.md", age_s=2 * DAY)
    before = snapshot(board.root)
    board.restart()
    canvas.sweep_expired(canvas.state(), now=time.time() + 30 * DAY)
    canvas.apply("/point", {"selector": "old", "lane": LANE})
    board.persist()
    assert snapshot(board.root) == before


# ---- 8. the edges ---------------------------------------------------------------------------------

def test_a_restart_brings_nothing_back_and_loses_nothing_shown(board):
    board.put("hidden.md", age_s=2 * DAY)
    board.put("shown.md", age_s=2 * DAY)
    board.put("fresh.md")
    board.restart()
    canvas.apply("/point", {"selector": "shown", "lane": LANE})
    board.persist()
    board.restart()
    assert sorted(board.sent()) == ["fresh", "shown"]
    board.persist()
    board.restart()
    assert sorted(board.sent()) == ["fresh", "shown"], "a second restart reads what the first wrote"
    assert canvas.state().lanes[LANE]["hidden"]["hidden"] is True


def counts(board, lane: str = LANE) -> list[int]:
    """The empty state's number, as each change told the page."""
    return [p["count"] for e, p in board.events() if e == "hidden" and p["lane"] == lane]


def test_every_change_to_the_hidden_set_sends_the_count(board):
    p = board.put("a.md")
    board.put("b.md", age_s=2 * DAY)
    board.put("c.md", age_s=2 * DAY)
    board.scan()
    assert counts(board)[-1] == 2, "old files arriving"

    canvas.apply("/point", {"selector": "b", "lane": LANE})
    assert counts(board) == [1], "a bring-back"

    canvas.apply("/remove", {"id": "c", "lane": LANE, "file_gone": True})
    assert counts(board) == [0], "a hidden file deleted"

    assert "a" in swept(now=time.time() + DAY + 60)
    assert counts(board)[-1] >= 1, "a crossing"

    os.utime(p, None)
    board.scan()
    assert counts(board), "a touch back"


def test_clear_leaves_hidden_files_where_they_are(board):
    """"Files stay in the lane folder": nothing on his page asked for the old ones to go."""
    old = board.put("old.md", age_s=2 * DAY)
    new = board.put("new.md")
    board.restart()
    code, body = canvas.apply("/clear", {"lane": LANE})
    assert code == 200
    assert body["hidden_kept"] == 1
    assert old.exists() and not new.exists()
    assert list(canvas.state().lanes[LANE]) == ["old"]
    assert counts(board) == [1]
    assert canvas.apply("/point", {"selector": "old", "lane": LANE})[0] == 200, "still reachable"


# ---- the wiring and the small rules, each of which a mutant once survived ---------------------------

@pytest.fixture()
def served(monkeypatch):
    """A real `start_folder` with a real watcher thread, on a session of its own, polling fast."""
    monkeypatch.setattr(watcher_mod, "FALLBACK_POLL", 0.02)
    monkeypatch.setattr(watcher_mod, "POLL", 0.02)
    monkeypatch.setattr(watcher_mod, "CANVAS_FRAME_SWEEP_S", 0.0)
    name = "expirewired"
    st = canvas._unstarted(name)
    yield name, st
    if st.watcher is not None:
        st.watcher.stop()
    with canvas._states_lock:
        canvas._states.pop(name, None)


def wait(test, seconds: float = 8.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if test():
            return True
        time.sleep(0.02)
    return test()


def test_start_folder_wires_the_sweep(served, monkeypatch):
    """The feature itself: with nothing else happening, a frame ages off the board."""
    name, st = served
    monkeypatch.setenv("COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H", "0.0005")     # 1.8 s
    p = canvas.canvas_root(name) / LANE / "a.md"
    p.parent.mkdir(parents=True)
    p.write_text("# a", encoding="utf-8")
    canvas.start_folder(name, st=st)
    assert not st.lanes[LANE]["a"].get("hidden")
    assert wait(lambda: st.lanes[LANE]["a"].get("hidden") is True), "the running server never swept"


def test_start_folder_wires_the_touch(served):
    name, st = served
    p = canvas.canvas_root(name) / LANE / "a.md"
    p.parent.mkdir(parents=True)
    p.write_text("# a", encoding="utf-8")
    canvas.start_folder(name, st=st)
    then = time.time() - 2 * DAY
    os.utime(p, (then, then))
    assert wait(lambda: st.lanes[LANE]["a"].get("mtime") == pytest.approx(then, abs=1))


def test_the_standalone_stream_leaves_hidden_frames_out(board):
    """The legacy threaded canvas has its own copy of the replay."""
    import threading

    board.put("old.md", age_s=2 * DAY)
    board.put("new.md")
    board.restart()

    class Wire:
        def __init__(self) -> None:
            self.data = b""

        def write(self, b: bytes) -> None:
            self.data += b
            if b"ping" in b:
                raise BrokenPipeError

        def flush(self) -> None:
            pass

    h: Any = canvas.Handler.__new__(canvas.Handler)
    h.wfile = Wire()
    h.send_response = h.send_header = lambda *a: None
    h.end_headers = lambda: None
    t = threading.Thread(target=h._stream, daemon=True)
    t.start()
    assert wait(lambda: b'"new"' in h.wfile.data)
    canvas.publish("ping", {})
    t.join(5)
    sent = [json.loads(line[6:]) for line in h.wfile.data.decode().splitlines() if line.startswith("data: ")]
    assert [m["id"] for m in sent if m.get("lane") == LANE and "kind" in m] == ["new"]
    sync = next(m for m in sent if "hands" in m)
    assert sync["lanes"][LANE] == ["new"] and sync["hidden"][LANE] == 1


def test_a_switch_brings_back_what_an_armed_cue_looks_at(board):
    board.put("old.md", age_s=2 * DAY, lane=BG)
    board.restart()
    code, body = canvas.apply("/cue", {"text": "the [point:old] frame", "seconds": 2, "arm": True,
                                       "look": "old", "lane": BG})
    assert code == 200, body
    assert swept(now=time.time() + DAY + 60, lane=BG) == ["old"]
    board.events()
    canvas.set_live(BG)
    frame_then(board.events(), "switch")
    assert board.sent(BG) == ["old"]


def test_showing_a_visible_frame_extends_it(board):
    p = board.put("a.md", age_s=23 * HOUR)
    board.restart()
    canvas.apply("/point", {"selector": "a", "lane": LANE})
    assert swept(now=time.time() + 2 * HOUR) == [], "shown just now: a day from now, not an hour"
    assert p.exists()


def test_a_chart_taking_rows_stays_fresh(board):
    board.put("costs.vl.json", age_s=23 * HOUR, text="{}")
    board.restart()
    code, body = canvas.apply("/rows", {"id": "costs", "insert": [{"x": 1}], "lane": LANE})
    assert code == 200, body
    assert swept(now=time.time() + 2 * HOUR) == []


def test_an_edit_keeps_the_show(board):
    """Shown just now, then restored with an old mtime: the show still counts."""
    p = board.put("a.md")
    board.scan()
    canvas.apply("/point", {"selector": "a", "lane": LANE})
    p.write_text("# restored", encoding="utf-8")
    then = time.time() - 2 * DAY
    os.utime(p, (then, then))
    board.scan()
    assert not canvas.state().lanes[LANE]["a"].get("hidden")
    assert canvas.state().lanes[LANE]["a"]["content"] == "# restored"


def test_a_returning_edit_takes_a_free_spot(board):
    p = board.put("old.md", age_s=2 * DAY)
    board.path(fs.INDEX).write_text(json.dumps({"version": 1, "frames": [
        {"id": "old", "file": "old.md", "x": 90000, "y": 90000}]}), encoding="utf-8")
    board.restart()
    board.scan()
    board.events()
    p.write_text("# edited", encoding="utf-8")
    board.scan()
    sent = next(m for e, m in board.events() if e == "frame")
    assert "at" not in sent and "at" not in canvas.state().lanes[LANE]["old"]


def test_doctor_fix_keeps_the_show(board):
    board.put("old.md", age_s=2 * DAY)
    board.put("orphan.md")
    shown = time.time()
    board.path(fs.INDEX).write_text(json.dumps({"version": 1, "frames": [
        {"id": "old", "file": "old.md", "shown": shown}]}), encoding="utf-8")
    assert fs.doctor(board.root, fix=True)["lanes"][LANE]["orphan"] == ["orphan.md"]
    entries = {e["id"]: e for e in board.store.read_index(LANE) or []}
    assert entries["old"]["shown"] == shown


def test_a_sweep_re_packs_the_survivors(board):
    """`mid` was what kept the other two within a re-pack's reach."""
    board.put("a.md")
    board.put("mid.md", age_s=23 * HOUR)
    board.put("b.md")
    board.path(fs.INDEX).write_text(json.dumps({"version": 1, "frames": [
        {"id": "a", "file": "a.md", "x": 0, "y": 0, "w": 100, "h": 100},
        {"id": "mid", "file": "mid.md", "x": 0, "y": 3000, "w": 100, "h": 100},
        {"id": "b", "file": "b.md", "x": 0, "y": 6000, "w": 100, "h": 100}]}), encoding="utf-8")
    board.restart()
    assert "at" in canvas.state().lanes[LANE]["b"], "not scattered yet"
    board.events()
    assert swept(now=time.time() + 2 * HOUR) == ["mid"]
    assert [e for e, p in board.events() if e == "relayout" and p["lane"] == LANE] == ["relayout"]


def test_the_lane_summary_counts_only_what_renders(board):
    board.put("old.md", age_s=2 * DAY, lane=BG)
    board.put("new.md", lane=BG)
    board.restart()
    row = next(r for r in canvas._lane_summary() if r["lane"] == BG)
    assert row["frames"] == 1


def test_a_lane_of_hidden_frames_is_not_being_shared(board, monkeypatch):
    from command_bridge import meeting
    st = canvas.state()
    monkeypatch.setattr(st, "lanes", {})
    board.put("old.md", age_s=2 * DAY)
    st.lanes.update(board.store.load()[0])
    assert meeting._canvas_is_shared() is False
    st.lanes[LANE]["fresh"] = {"id": "fresh", "updated": time.time()}
    assert meeting._canvas_is_shared() is True


def test_a_frame_hidden_since_is_no_longer_the_shown_one(board):
    old_board(board)
    canvas.apply("/point", {"selector": "old", "lane": LANE})
    assert canvas.shown_frame(LANE)["id"] == "old"       # type: ignore[index]
    swept(now=time.time() + DAY + 60)
    assert canvas.shown_frame(LANE) is None


def test_the_index_keeps_every_hidden_frame(board):
    """A hidden frame stays on the record: it is a frame, off the page."""
    board.put("old.md", age_s=2 * DAY)
    board.restart()
    board.persist()
    assert [e["id"] for e in board.store.read_index(LANE) or []] == ["old"]
    assert fs.doctor(board.root)["findings"] == 0


def test_exactly_at_the_line_it_still_renders():
    frame = {"id": "a", "mtime": 1000.0}
    assert fs.expired(frame, 1000.0 + DAY, DAY) is False
    assert fs.expired(frame, 1000.0 + DAY + 0.001, DAY) is True


def test_a_frame_with_no_timestamp_is_not_guessed_old():
    assert fs.expired({"id": "a"}, 1e10, DAY) is False


def test_editing_a_hidden_file_brings_it_back_as_fresh(board):
    p = board.put("old.md", age_s=2 * DAY)
    board.restart()
    assert board.sent() == []
    board.scan()                # the watcher's seed knows nothing of the restart: it saw this file as new
    board.events()
    p.write_text("# edited", encoding="utf-8")
    board.scan()
    frames = [m for e, m in board.events() if e == "frame"]
    assert [m["content"] for m in frames] == ["# edited"]
    assert "hidden" not in frames[0]
    assert board.sent() == ["old"]


def test_touching_a_hidden_file_brings_it_back(board):
    """The bytes are the same, so there is nothing to re-render, but its last-edited time moved and a
    restart would show it: a running server has to agree with a restarted one."""
    p = board.put("old.md", age_s=2 * DAY)
    board.scan()
    assert board.sent() == []
    board.events()
    os.utime(p, None)
    board.scan()
    assert [m["id"] for e, m in board.events() if e == "frame"] == ["old"]
    assert board.sent() == ["old"]
