"""`POST /brief` itself answers with who will read the brief: the handler's own reply, not only `brief_reply`.

The honest-brief tests drove `deaf.brief_reader`, `server._brief_reader` and `server.brief_reply` each alone, so a
handler that went back to answering a bare `queued: true` stayed green (the review's plant 10). Here `handle_brief` is
called with its request, the session lookup, the token check, the agent-state read and the pane list stubbed. Light: no
server, no socket.
"""
import asyncio
import json
import types
from typing import Any

import pytest

from command_bridge import agent_state, fleet, server


class _Request:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _state(watching=()) -> Any:
    lanes = types.SimpleNamespace(default="magnus", names=["magnus", "vela", "arcturus", "atlas"])
    # `liaisons` as the real state has it (spec 069: handle_brief numbers a brief to a lead lane); none here, so no
    # brief is numbered and nothing is written to a ledger. `stated_waits` and `wait_handed` as the real state has them
    # too (a brief ends the sender's stated wait), so the handler reads what it reads on the server.
    return types.SimpleNamespace(lane_briefs={}, lanes=lanes, session="main", watching_lanes=set(watching), liaisons={},
                                 stated_waits={}, wait_handed=set())


@pytest.fixture
def post(monkeypatch):
    """POST /brief with the session, check, state file and pane list stubbed. Returns (status, reply, state)."""
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **f: stamps.append((stage, f)))

    async def no_broadcast(*a, **k):
        return None
    monkeypatch.setattr(server, "_broadcast_json", no_broadcast)
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))

    def run(body, *, watching=(), agents=None, panes=None, age=1.0):
        st = _state(watching)
        monkeypatch.setattr(server, "_session_of", lambda request: st)
        monkeypatch.setattr(agent_state, "snapshot", lambda lanes: {"lanes": agents or {}})
        monkeypatch.setattr(fleet, "cached_agent_panes", lambda: (panes or {}, age))
        request: Any = _Request(body)
        resp: Any = asyncio.run(server.handle_brief(request))
        return resp.status, json.loads(resp.text), st
    out: Any = run
    out.stamps = stamps
    return out


def test_a_brief_to_a_lane_with_no_agent_says_so_and_is_kept(post):
    status, reply, st = post({"lane": "arcturus", "text": "[from magnus] launch the team"},
                             agents={"arcturus": {"state": "off"}})
    assert status == 200
    assert reply["queued"] is True and reply["reader"] == "none" and reply["code"] == "no_agent"
    assert "no agent is running on arcturus" in reply["error"]
    assert [b["text"] for b in st.lane_briefs["arcturus"]] == ["[from magnus] launch the team"], "kept"


def test_a_brief_to_a_listening_lane_says_listening(post):
    _, reply, _ = post({"lane": "atlas", "text": "[from vela] go"}, watching={"atlas"})
    assert reply["reader"] == "listening" and "error" not in reply and reply["pending"] == 1


def test_a_brief_to_a_running_lane_without_a_watch_says_running(post):
    _, reply, _ = post({"lane": "atlas", "text": "[from vela] go"}, agents={"atlas": {"state": "working"}})
    assert reply["reader"] == "running" and "error" not in reply


def test_the_reader_rides_the_brief_timing_record(post):
    post({"lane": "atlas", "text": "[from vela] go"}, panes={"vela": "p"})
    stage, fields = post.stamps[-1]
    assert stage == "brief" and fields["lane"] == "atlas" and fields["reader"] == "none"
