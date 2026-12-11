"""The `lane_activity` push as the lanes that changed, for a page that says it can merge them (lane_delta).

Measured idle on 81f8413: each push was 469 KB of JSON, every ~2.8 s, to one page (about 10 MB a minute), while between
two pushes only the working lane and a few clocks had moved. A socket that opts in now gets only the changed lanes; one
that never asks keeps the whole board. The page's merge is the page's own function, run in node against the server's.
Light: made-up boards, fake sockets, no server started.
"""
import asyncio
import copy
import json
import re
import shutil
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest

from command_bridge import lane_delta, server

UI = (Path(__file__).resolve().parent.parent / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")


def _board(n_lanes=32, n_files=120, epoch=1000.0):
    """A made-up board the size of his: 32 lanes, each with files and commands, about 470 KB of JSON."""
    lanes = {}
    for i in range(n_lanes):
        files = {f"D:/x/repo{i % 12}/dir{j % 9}/file{j}.py": {"read": j % 3, "edit": j % 2, "write": 0, "t": epoch - j,
                                                             "repo": f"repo{i % 12}", "in_repo": True, "dirty": j % 5 == 0,
                                                             "rel": f"dir{j % 9}/file{j}.py"}
                 for j in range(n_files)}
        commands = {f"cmd{k}": {"n": k, "t": epoch - k, "out_chars": 100 * k, "last_out_t": epoch - k}
                    for k in range(15)}
        lanes[f"lane{i}"] = {"files": files, "commands": commands, "counts": {"edit": i, "read": 2 * i},
                             "last_activity_epoch": epoch - i, "state": "idle", "attention": {"idle_s": 60 + i}}
    return {"type": "lane_activity", "server_epoch": epoch, "lanes": lanes, "retain_since": epoch - 86400,
            "source": "gatherer", "pins": {}, "fleet_state": {f"lane{i}": {"state": "idle", "idle_s": i} for i in
                                                                  range(8)}, "agent_state_t": epoch}


def _tick(board, dt=2.8):
    """The next push of an idle fleet: the clocks move and the one working lane's command row and activity change."""
    b = copy.deepcopy(board)
    b["server_epoch"] += dt
    b["agent_state_t"] += dt
    for row in b["fleet_state"].values():
        row["idle_s"] += 3
    w = b["lanes"]["lane3"]
    w["last_activity_epoch"] = b["server_epoch"]
    w["commands"]["cmd1"]["out_chars"] += 40
    w["attention"]["idle_s"] = 0
    return b


def _strip(msg):
    return {k: v for k, v in msg.items() if k not in ("seq", "type")}


# ---------------------------------------------------------------------- the delta (pure)
def test_a_merged_delta_is_the_full_board():
    a = _board()
    b = _tick(a)
    del b["lanes"]["lane31"]
    b["lanes"]["new"] = {"files": {}, "commands": {}}
    a["seq"], b["seq"] = 1, 2
    d = lane_delta.delta(a, b)
    assert set(d["lanes"]) == {"lane3", "new"} and d["removed"] == ["lane31"] and d["base"] == 1 and d["delta"]
    assert _strip(lane_delta.merge(a, d)) == _strip(b)


def test_an_unchanged_board_sends_no_lanes():
    a = _board()
    a["seq"] = 1
    b = copy.deepcopy(a)
    b["seq"] = 2
    d = lane_delta.delta(a, b)
    assert d["lanes"] == {} and d["removed"] == []


def test_an_idle_minute_of_deltas_is_a_small_fraction_of_full_pushes():
    sent = lane_delta.Sent()
    ws = object.__new__(type("WS", (), {}))
    sent.opt_in(ws)
    board = _board()
    full_bytes = delta_bytes = 0
    first = sent.stamp(copy.deepcopy(board))
    sent.sent_full(ws, first)
    for _ in range(21):                                    # a minute at the push's cadence
        board = _tick(board)
        msg = sent.stamp(copy.deepcopy(board))
        full_bytes += len(json.dumps(msg))
        delta_bytes += len(json.dumps(sent.for_socket(ws, msg)))
    assert full_bytes > 5_000_000, full_bytes               # the board is his size: about 10 MB a minute
    # what is left is the working lane, resent whole each push (row-level deltas would cut that too)
    assert delta_bytes < full_bytes * 0.05, (delta_bytes, full_bytes)


# ---------------------------------------------------------------------- who gets what (per socket)
class _WS:
    closed = False

    def __init__(self):
        self.got = []

    async def send_json(self, m):
        self.got.append(m)


def test_a_socket_that_never_asked_gets_the_whole_board_every_time():
    sent, ws = lane_delta.Sent(), _WS()
    m1 = sent.stamp(_board())
    sent.sent_full(ws, m1)
    m2 = sent.stamp(_tick(_board()))
    assert sent.for_socket(ws, m2) is m2


def test_a_socket_that_asked_gets_a_delta_on_the_board_it_holds():
    sent, ws = lane_delta.Sent(), _WS()
    sent.opt_in(ws)
    m1 = sent.stamp(_board())
    sent.sent_full(ws, m1)
    m2 = sent.stamp(_tick(m1))
    out = sent.for_socket(ws, m2)
    assert out["delta"] and out["base"] == m1["seq"] and out["seq"] == m2["seq"]
    m3 = sent.stamp(_tick(m2))
    assert sent.for_socket(ws, m3)["base"] == m2["seq"], "it now holds m2"


def test_a_socket_holding_nothing_or_a_dropped_board_gets_the_whole_board():
    sent, ws = lane_delta.Sent(), _WS()
    sent.opt_in(ws)
    m = sent.stamp(_board())
    assert sent.for_socket(ws, m) is m, "no board yet"
    last = m
    for _ in range(lane_delta.KEEP + 1):
        last = sent.stamp(_board())
    assert sent.for_socket(ws, last) is last, "its board fell out of the kept ones"


def test_sockets_on_the_same_board_share_one_delta():
    sent, a, b = lane_delta.Sent(), _WS(), _WS()
    for ws in (a, b):
        sent.opt_in(ws)
    m1 = sent.stamp(_board())
    sent.sent_full(a, m1)
    sent.sent_full(b, m1)
    m2 = sent.stamp(_tick(m1))
    assert sent.for_socket(a, m2) is sent.for_socket(b, m2)


# ---------------------------------------------------------------------- the server's half
def test_the_broadcast_sends_a_delta_to_the_merging_socket_and_the_board_to_the_other(monkeypatch):
    merging, plain = _WS(), _WS()
    state: Any = types.SimpleNamespace(clients={merging, plain}, lane_activity=lane_delta.Sent())
    state.lane_activity.opt_in(merging)
    sends = []

    async def fake_broadcast(st, payload, to=None):
        sends.append((payload, list(to or [])))
    monkeypatch.setattr(server, "_broadcast_json", fake_broadcast)
    m1 = state.lane_activity.stamp(_board())
    for ws in (merging, plain):
        state.lane_activity.sent_full(ws, m1)
    m2 = state.lane_activity.stamp(_tick(m1))
    asyncio.run(server._send_lane_activity(state, m2))
    by = {id(ws): p for p, tos in sends for ws in tos}
    assert by[id(plain)] is m2 and by[id(merging)]["delta"] is True and len(sends) == 2


def test_a_full_board_recorded_late_never_replaces_a_newer_one_the_socket_holds():
    """Two full pushes reach a page in seq order, but the older one's record can land last: the socket holds the newer."""
    sent, ws = lane_delta.Sent(), _WS()
    sent.opt_in(ws)
    m1 = sent.stamp(_board())
    m2 = sent.stamp(_tick(m1))
    sent.sent_full(ws, m2)
    sent.sent_full(ws, m1)
    assert sent.holds[ws] == m2["seq"]
    m3 = sent.stamp(_tick(m2))
    assert sent.for_socket(ws, m3)["base"] == m2["seq"]


class _FirstSendWaits(_WS):
    """A socket whose messages arrive in the order sent, but whose first send RETURNS only after the second has: two
    first pushes whose records land out of order (the page still gets the older one first)."""

    def __init__(self):
        super().__init__()
        self.second_done = asyncio.Event()

    async def send_json(self, m):
        self.got.append(m)
        if len(self.got) == 1:
            await self.second_done.wait()
        else:
            self.second_done.set()


def test_two_first_pushes_ending_out_of_order_leave_the_socket_on_the_newer_board(monkeypatch):
    """The page gets the hello's and the UI frame's first pushes (seq n, then n+1); the n push's record landed after the
    n+1 one's, so the next delta was built on n, the page refused it and asked for the whole board on every connect."""
    monkeypatch.setattr(server, "_fleet_activity", lambda session: {"lanes": {"a": {"n": 1}}})
    monkeypatch.setattr(server, "_with_fleet_state", lambda st, payload: payload)
    ws: Any = _FirstSendWaits()
    state: Any = types.SimpleNamespace(session="main", lane_activity=lane_delta.Sent(), last_lane_activity=None,
                                       fail=lambda *a, **k: None)
    state.lane_activity.opt_in(ws)

    async def both():
        await asyncio.gather(server._push_lane_activity(state, ws), server._push_lane_activity(state, ws))
    asyncio.run(both())
    newest = max(m["seq"] for m in ws.got)
    assert [m["seq"] for m in ws.got] == [newest - 1, newest], "the page got them in seq order: it holds the newer"
    assert state.lane_activity.holds[ws] == newest


def test_a_page_opts_in_and_can_ask_for_the_whole_board():
    ws: Any = _WS()
    full = {"type": "lane_activity", "seq": 7, "lanes": {}}
    state: Any = types.SimpleNamespace(lane_activity=lane_delta.Sent(), last_lane_activity=full)
    asyncio.run(server._on_control(state, json.dumps({"type": "lane_activity_deltas", "value": True}), ws))
    assert ws in state.lane_activity.merges
    asyncio.run(server._on_control(state, json.dumps({"type": "lane_activity_full", "value": True}), ws))
    assert ws.got == [full] and state.lane_activity.holds[ws] == 7


def test_the_page_opts_in_on_every_ready():
    ready = UI[UI.index('} else if (msg.type === "ready")'):UI.index('} else if (msg.type === "lane_activity")')]
    assert 'tellServer("lane_activity_deltas", true)' in ready


# ---------------------------------------------------------------------- the page's merge, in node
def _js_function(src, name):
    start = src.index(f"function {name}(")
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_page_merges_as_the_server_does_and_refuses_a_gap():
    sent, ws = lane_delta.Sent(), _WS()
    sent.opt_in(ws)
    board = _board(n_lanes=6, n_files=5)
    msgs = [sent.stamp(copy.deepcopy(board))]
    sent.sent_full(ws, msgs[0])
    fulls = [msgs[0]]
    for k in range(4):
        board = _tick(board)
        if k == 2:
            del board["lanes"]["lane5"]
        full = sent.stamp(copy.deepcopy(board))
        fulls.append(full)
        msgs.append(sent.for_socket(ws, full))
    gap = dict(msgs[-1], base=999)
    js = _js_function(UI, "mergeLaneActivity") + "\nconst msgs = " + json.dumps(msgs) + ";\nconst gap = " \
        + json.dumps(gap) + ";\nlet b = null; const seen = [];\n" \
        "for (const m of msgs) { b = mergeLaneActivity(b, m); seen.push(b); }\n" \
        "console.log(JSON.stringify({seen, gap: mergeLaneActivity(seen[1], gap), none: mergeLaneActivity(null, msgs[1])}));"
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert all(m.get("delta") for m in msgs[1:]), "every push after the first was a delta"
    for page, full in zip(out["seen"], fulls, strict=False):
        assert page["lanes"] == full["lanes"] and page["seq"] == full["seq"]
        assert page["fleet_state"] == full["fleet_state"] and page["server_epoch"] == full["server_epoch"]
    assert out["gap"] is None and out["none"] is None, "a delta onto another board, or onto none, is refused"


def test_a_page_that_cannot_merge_asks_for_the_board_instead():
    handler = UI[UI.index('} else if (msg.type === "lane_activity")'):UI.index('} else if (msg.type === "liaison")')]
    assert re.search(r'merged === null\) tellServer\("lane_activity_full"', handler)
