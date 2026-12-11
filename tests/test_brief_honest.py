"""`brief` says plainly who will read it, and a lane no agent runs on fails loudly, with the brief kept.

Six briefs to a lane whose agent had stopped came back `queued: true`, and nobody read them. The ask: make the brief
honest, without starting the lane for it.

The reader is pure (deaf.brief_reader); the server's half is driven with a fake session and the agent-state read and
pane list stubbed; the CLI's half with `_request` stubbed. No server, no herdr, no gatherer.
"""
import asyncio
import json
import types
from typing import Any

import pytest

from command_bridge import agent_state, cli, config, deaf, fleet, server

FRESH = config.PANES_STALE_S


# ---------------------------------------------------------------------- who reads it (pure)
def test_a_lane_with_a_watch_open_is_listening_whatever_else_says():
    assert deaf.brief_reader("atlas", {"atlas"}, {"state": "off"}, {}, 1.0, FRESH) == "listening"


@pytest.mark.parametrize("state", ["working", "idle", "blocked"])
def test_a_pane_up_without_a_watch_is_running(state):
    assert deaf.brief_reader("atlas", set(), {"state": state}, {}, 1.0, FRESH) == "running"


def test_a_pane_down_is_none_even_if_herdr_lists_it():
    assert deaf.brief_reader("atlas", set(), {"state": "off"}, {"atlas": "p1"}, 1.0, FRESH) == "none"


def test_a_lane_the_state_file_doesnt_name_is_judged_by_herdrs_fresh_pane_list():
    assert deaf.brief_reader("atlas", set(), {"state": "unknown"}, {"atlas": "p1"}, 5.0, FRESH) == "running"
    assert deaf.brief_reader("atlas", set(), {"state": "unknown"}, {"vela": "p2"}, 5.0, FRESH) == "none"
    assert deaf.brief_reader("atlas", set(), None, {}, 5.0, FRESH) == "none"


def test_a_stale_or_never_read_pane_list_says_unknown_never_none():
    assert deaf.brief_reader("atlas", set(), None, {}, FRESH + 1, FRESH) == "unknown"
    assert deaf.brief_reader("atlas", set(), None, {}, None, FRESH) == "unknown"


def test_the_no_agent_reply_says_it_plainly_and_that_the_brief_is_kept():
    r = deaf.no_agent_reply("arcturus")
    assert r["code"] == "no_agent"
    assert r["error"].startswith("no agent is running on arcturus")
    assert "kept" in r["error"] and "next agent on arcturus" in r["error"]
    assert r["remedy"]


# ---------------------------------------------------------------------- the server's half
def _state(watching=()) -> Any:
    """The one field _brief_reader reads off a session."""
    return types.SimpleNamespace(watching_lanes=set(watching))


def _reader(monkeypatch, lane, *, watching=(), snap=None, panes=None, age: float | None = 1.0):
    monkeypatch.setattr(agent_state, "snapshot", lambda lanes: snap if snap is not None else {"lanes": {}})
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: (panes or {}, age))
    return asyncio.run(server._brief_reader(_state(watching), lane))


def test_the_server_reads_the_watch_first(monkeypatch):
    monkeypatch.setattr(agent_state, "snapshot", lambda lanes: pytest.fail("no state read for a listening lane"))
    assert asyncio.run(server._brief_reader(_state({"atlas"}), "atlas")) == "listening"


def test_the_server_reads_the_state_file_then_the_pane_list(monkeypatch):
    assert _reader(monkeypatch, "atlas", snap={"lanes": {"atlas": {"state": "idle"}}}) == "running"
    assert _reader(monkeypatch, "atlas", snap={"lanes": {"atlas": {"state": "off"}}}, panes={"atlas": "p"}) == "none"
    assert _reader(monkeypatch, "atlas", snap={"error": "x", "code": "agent_state_unavailable"},
                   panes={"vela": "p"}) == "none"
    assert _reader(monkeypatch, "atlas", snap={"error": "x"}, panes={}, age=None) == "unknown"


def test_the_reply_carries_the_reader_and_no_agent_only_for_none():
    assert server.brief_reply("atlas", 2, "running") == {"queued": True, "lane": "atlas", "pending": 2,
                                                        "reader": "running"}
    r = server.brief_reply("arcturus", 6, "none")
    assert r["queued"] is True and r["pending"] == 6 and r["reader"] == "none" and r["code"] == "no_agent"
    assert "error" not in server.brief_reply("atlas", 1, "unknown")


def test_a_failed_read_is_unknown_never_a_guess(monkeypatch):
    def boom(lanes):
        raise OSError("disk")
    monkeypatch.setattr(agent_state, "snapshot", boom)
    assert asyncio.run(server._brief_reader(_state(), "atlas")) == "unknown"


# ---------------------------------------------------------------------- the CLI's half
def _run(argv, capsys):
    try:
        code = cli.main(argv)
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr().out.strip()
    return code, (json.loads(out) if out else {})


def _server_says(monkeypatch, reply):
    sent = []

    def fake(session, path, payload=None):
        sent.append((path, payload))
        if path == "/brief":
            return reply
        if path == "/say":
            return {"spoke": "queued", "id": "c1", "queued": True}
        return {}
    monkeypatch.setattr(cli, "_request", fake)
    return sent


def test_a_brief_to_a_lane_with_no_agent_exits_1_and_says_why(monkeypatch, capsys):
    _server_says(monkeypatch, {"queued": True, "lane": "arcturus", "pending": 6, "reader": "none",
                               **deaf.no_agent_reply("arcturus")})
    code, payload = _run(["brief", "--lane", "arcturus", "[from magnus] launch the team"], capsys)
    assert code == 1
    assert payload["code"] == "no_agent" and payload["reader"] == "none" and payload["queued"] is True


def test_a_kept_brief_does_not_hold_the_senders_say(monkeypatch, capsys):
    sent = _server_says(monkeypatch, {"queued": True, "lane": "arcturus", "pending": 1, "reader": "none",
                                      **deaf.no_agent_reply("arcturus")})
    _run(["brief", "--lane", "arcturus", "[from magnus] launch the team"], capsys)
    code, payload = _run(["say", "--lane", "magnus", "--now", "arcturus is down, starting it"], capsys)
    assert payload.get("code") != "brief_failed" and code == 0
    assert [p["text"] for q, p in sent if q == "/say"] == ["arcturus is down, starting it"]


@pytest.mark.parametrize("reader", ["listening", "running", "unknown"])
def test_a_brief_someone_can_read_exits_0(monkeypatch, capsys, reader):
    _server_says(monkeypatch, {"queued": True, "lane": "atlas", "pending": 1, "reader": reader})
    code, payload = _run(["brief", "--lane", "atlas", "[from vela] go"], capsys)
    assert code == 0 and payload["reader"] == reader


def test_describe_documents_the_reader_and_no_agent():
    assert "no_agent" in cli.DESCRIBE["error_codes"]
    assert "reader" in cli.DESCRIBE["commands"]["brief"]["returns"]
    assert "no_agent" in cli.DESCRIBE["exit_codes"]["1"]
