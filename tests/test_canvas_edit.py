"""He edits a markdown frame on the canvas, and the lane that owns it is told.

JJ: "It'd be great if we could edit right in the canvas." · "it would also be great if I
could highlight text to copy it in the canvas as well." On the plan (double-click to read, a plain markdown
text box with Save/Cancel/Ctrl+S, conflict-safe, the owning lane told): "Yeah, I agree with both."

The seam is the server: canvas.server.edit_frame on a real temp lane folder, and the /frame-edit handler on a stand-in
request (no server, no browser). The page half is a browser probe on an isolated server.
"""
from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path

import pytest

from command_bridge import alerts, server
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas

LANE = "_edit"


@pytest.fixture
def board(tmp_path, monkeypatch):
    root = tmp_path / "main.canvas"
    (root / LANE).mkdir(parents=True)
    st = canvas.state()
    monkeypatch.setattr(st, "store", fs.FolderStore(root))
    st.lanes.pop(LANE, None)
    yield root, st
    st.lanes.pop(LANE, None)


def _put(root: Path, st, name: str, text: str, kind: str = "markdown", raw: bytes | None = None) -> Path:
    p = root / LANE / name
    p.write_bytes(raw if raw is not None else text.encode("utf-8"))
    fid = name.split(".")[0]
    st.lanes.setdefault(LANE, {})[fid] = {"id": fid, "kind": kind, "file": name, "content": text}
    return p


def test_a_save_writes_his_text_over_the_frames_file(board):
    root, st = board
    p = _put(root, st, "plan.md", "# Plan\n\n- one\n")
    code, out = canvas.edit_frame(LANE, "plan", "# Plan\n\n- one\n", "# Plan\n\n- one\n- two\n")
    assert code == 200 and out["saved"] and out["file"] == "plan.md" and out["path"] == str(p), out
    assert p.read_text(encoding="utf-8") == "# Plan\n\n- one\n- two\n"


def test_a_save_is_not_recorded_as_already_rendered_so_every_page_redraws_it(board):
    root, st = board
    _put(root, st, "plan.md", "a\n")
    canvas.edit_frame(LANE, "plan", "a\n", "b\n")
    assert "plan.md" not in st.store.known.get(LANE, {})


def test_if_the_agent_changed_the_file_while_he_typed_nothing_is_written(board):
    root, st = board
    p = _put(root, st, "plan.md", "his start\n")
    p.write_text("the agent's rewrite\n", encoding="utf-8")
    code, out = canvas.edit_frame(LANE, "plan", "his start\n", "his edit\n")
    assert code == 409 and out["code"] == "conflict" and out["current"] == "the agent's rewrite\n", out
    assert p.read_text(encoding="utf-8") == "the agent's rewrite\n"


def test_save_anyway_overwrites_after_a_conflict(board):
    root, st = board
    p = _put(root, st, "plan.md", "his start\n")
    p.write_text("the agent's rewrite\n", encoding="utf-8")
    code, out = canvas.edit_frame(LANE, "plan", "his start\n", "his edit\n", force=True)
    assert code == 200 and out["forced"] is True
    assert p.read_text(encoding="utf-8") == "his edit\n"


def test_the_files_windows_line_endings_are_kept(board):
    root, st = board
    p = _put(root, st, "plan.md", "a\nb\n", raw=b"a\r\nb\r\n")
    code, _ = canvas.edit_frame(LANE, "plan", "a\nb\n", "a\nb\nc\n")      # a textarea always gives \n
    assert code == 200 and p.read_bytes() == b"a\r\nb\r\nc\r\n"


@pytest.mark.parametrize("name, kind", [("flow.mmd", "mermaid"), ("board.html", "html"), ("notes.txt", "text")])
def test_only_a_markdown_frame_can_be_edited(board, name, kind):
    root, st = board
    p = _put(root, st, name, "x", kind=kind)
    code, out = canvas.edit_frame(LANE, name.split(".")[0], "x", "y")
    assert code == 400 and out["code"] == "not_editable"
    assert p.read_text(encoding="utf-8") == "x"


def test_a_frame_is_named_by_lane_and_id_never_by_a_path(board, tmp_path):
    root, st = board
    outside = tmp_path / "secret.md"
    outside.write_text("keep\n", encoding="utf-8")
    st.lanes.setdefault(LANE, {})["evil"] = {"id": "evil", "kind": "markdown", "file": "../../secret.md"}
    code, out = canvas.edit_frame(LANE, "evil", "keep\n", "overwritten\n")
    assert code == 400 and out["code"] == "not_editable"
    assert outside.read_text(encoding="utf-8") == "keep\n"
    assert canvas.edit_frame(LANE, "nope", "", "x")[0] == 404
    assert canvas.edit_frame("no-such-lane", "plan", "", "x")[0] == 404


def test_a_deleted_file_is_not_recreated(board):
    root, st = board
    p = _put(root, st, "plan.md", "a\n")
    p.unlink()
    code, out = canvas.edit_frame(LANE, "plan", "a\n", "b\n")
    assert code == 404 and out["code"] == "no_file" and not p.exists()


def test_a_held_file_is_a_json_refusal_with_a_remedy_and_leaves_no_tmp(board, monkeypatch):
    """Review finding 6: Windows refuses a rename over a file another program holds, past replace()'s retries; that
    was an uncaught PermissionError, an HTML 500, and a plan.md.tmp left behind."""
    root, st = board
    p = _put(root, st, "plan.md", "a\n")

    def held(path, data):
        Path(str(path) + ".tmp").write_bytes(data)
        raise PermissionError(5, "Access is denied")
    monkeypatch.setattr(fs, "_atomic_write", held)
    code, out = canvas.edit_frame(LANE, "plan", "a\n", "b\n")
    assert code == 500 and out["code"] == "write_failed" and out["remedy"], out
    assert p.read_text(encoding="utf-8") == "a\n" and not (root / LANE / "plan.md.tmp").exists()


def test_every_refusal_carries_a_remedy(board):
    root, st = board
    p = _put(root, st, "plan.md", "a\n")
    p.write_text("changed\n", encoding="utf-8")
    _put(root, st, "flow.mmd", "graph TD", kind="mermaid")
    for got in (canvas.edit_frame(LANE, "plan", "a\n", "b\n"), canvas.edit_frame(LANE, "flow", "x", "y"),
                canvas.edit_frame(LANE, "nope", "", "x"), canvas.edit_frame(LANE, "plan", None, "x")):
        assert got[0] >= 400 and got[1].get("remedy"), got


def test_two_saves_from_the_same_start_cannot_both_win(board):
    """Review finding 8: the laptop and the phone save at once. One lands; the other is a conflict, never a silent
    overwrite of the first."""
    import threading
    root, st = board
    p = _put(root, st, "plan.md", "start\n")
    results: list[int] = []
    go = threading.Barrier(2)

    def save(text):
        go.wait()
        results.append(canvas.edit_frame(LANE, "plan", "start\n", text)[0])
    ts = [threading.Thread(target=save, args=(t,)) for t in ("laptop\n", "phone\n")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(results) == [200, 409], results
    assert p.read_text(encoding="utf-8") in ("laptop\n", "phone\n")


def test_an_edit_over_the_size_cap_is_refused(board):
    root, st = board
    _put(root, st, "plan.md", "a\n")
    from command_bridge.config import CANVAS_EDIT_MAX_BYTES
    code, out = canvas.edit_frame(LANE, "plan", "a\n", "x" * (CANVAS_EDIT_MAX_BYTES + 1))
    assert code == 413 and out["code"] == "too_big"


# ---- the route: the owning lane is told -----------------------------------------------------------------------------

class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.fixture
def route(board, monkeypatch):
    tunnel = types.SimpleNamespace(session="main", lane_briefs={}, lane_alerts={})
    monkeypatch.setattr(server, "_session_of", lambda request: tunnel)
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))
    monkeypatch.setattr(server, "notify_status", lambda state: None)
    stamps: list[dict] = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, event, **kw: stamps.append({"event": event, **kw}))
    return board, tunnel, stamps


def _post(body) -> tuple[int, dict]:
    resp = asyncio.run(server.handle_frame_edit(_Req(body)))
    return resp.status, json.loads(resp.body)


def test_a_save_tells_the_lane_that_owns_the_frame_on_any_watch(route):
    """An ALERT, not a brief (review of f79d329): a brief reaches only a `--context` watch, so a single agent on plain
    `watch` never heard of his edit and rewrote the frame over it. Every watch takes alerts, and this kind wakes it."""
    (root, st), tunnel, stamps = route
    _put(root, st, "plan.md", "a\n")
    code, out = _post({"lane": LANE, "id": "plan", "base": "a\n", "text": "b\n"})
    assert code == 200 and out["saved"], out
    assert tunnel.lane_briefs == {}
    [a] = tunnel.lane_alerts[LANE]
    assert a["kind"] == "frame_edited" and a["lane"] == a["lead"] == LANE and a["frame"] == "plan"
    assert a["path"] == str(root / LANE / "plan.md") and a["path"] in a["next"]     # where to re-read it
    assert a["kind"] in alerts.WAKE_KINDS
    assert [(s["event"], s["lane"], s["frame"], s["ok"]) for s in stamps if s["event"] == "frame_edited"] == \
        [("frame_edited", LANE, "plan", True)]


def test_a_refused_save_tells_no_one(route):
    (root, st), tunnel, stamps = route
    p = _put(root, st, "plan.md", "a\n")
    p.write_text("changed\n", encoding="utf-8")
    code, out = _post({"lane": LANE, "id": "plan", "base": "a\n", "text": "b\n"})
    assert code == 409 and out["code"] == "conflict"
    assert tunnel.lane_alerts == {} and tunnel.lane_briefs == {}
    assert stamps[0]["ok"] is False and stamps[0]["code"] == "conflict"


# ---- the edit alert's life: never stale, kept when the lanes or the mode change ---------------------------------------

def _edit(lane: str) -> dict:
    return alerts.frame_edited(lane, "plan", "plan.md", f"/c/{lane}/plan.md", 1_795_000_000.0)


def test_an_edit_alert_is_never_dropped_as_stale_at_take():
    assert alerts.Tracker().current(_edit("magnus"))


def test_liaison_mode_ending_keeps_every_lanes_edits():
    queues = {"magnus": [_edit("magnus"), {"kind": "worker_idle", "lane": "rigel", "lead": "magnus"}],
              "rigel": [_edit("rigel")]}
    out = alerts.hand_up(queues, "magnus", {}, None, ["rigel"], 2000.0)
    assert out == {"rigel": [_edit("rigel")]}        # the removed lane's own go with it; the worker alert goes too


def test_a_burst_of_edits_never_pushes_out_a_blocked_worker(monkeypatch):
    """Second review, finding 5: edits and a lead's worker alerts shared one cap of LIAISON_ALERTS_MAX."""
    from command_bridge import config
    tunnel = types.SimpleNamespace(session="main", lane_alerts={})
    monkeypatch.setattr(server, "notify_status", lambda state: None)
    monkeypatch.setattr(server.timing, "stamp", lambda *a, **k: None)
    blocked = {"kind": "worker_blocked", "lane": "rigel", "lead": "magnus", "_since": 1.0}
    server.queue_alerts(tunnel, [blocked])
    server.queue_alerts(tunnel, [_edit("magnus") for _ in range(config.LIAISON_ALERTS_MAX + 5)])
    q = tunnel.lane_alerts["magnus"]
    assert blocked in q
    assert sum(1 for a in q if a["kind"] == "frame_edited") == config.LIAISON_ALERTS_MAX


def test_removing_a_lane_keeps_the_other_lanes_edits_where_they_are():
    queues = {"magnus": [_edit("magnus")], "rigel": [_edit("rigel")], "vela": [_edit("vela")]}
    out = alerts.hand_up(queues, "vela", {"magnus": ["rigel"]}, None, ["magnus", "rigel"], 2000.0)
    assert out == {"magnus": [_edit("magnus")], "rigel": [_edit("rigel")]}


@pytest.mark.parametrize("body", [None, ValueError("bad json"), {"lane": LANE}, {"lane": 3, "id": "plan"},
                                  {"lane": LANE, "id": "x" * 200}])
def test_a_malformed_edit_is_a_400(route, body):
    code, out = _post(body)
    assert code == 400 and out["code"] == "bad_request"


def test_a_page_without_the_token_is_refused(route, monkeypatch):
    (root, st), tunnel, _ = route
    p = _put(root, st, "plan.md", "a\n")
    monkeypatch.setattr(server, "_check", lambda request, state: (False, "no token"))
    code, _ = _post({"lane": LANE, "id": "plan", "base": "a\n", "text": "b\n"})
    assert code == 403 and p.read_text(encoding="utf-8") == "a\n"
