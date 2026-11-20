"""`turns` leaves out what the gate judged was not for any agent, unless `--all-turns` (magnus, 2026-11-17 20:14).

JJ's kids on the speakerphone at 20:05 were logged `addressed: false`; a lead reading `turns` took them for his words
and asked him about them. Agents reground from `turns` after a compaction, so room speech is hidden by default, and
the count of what was hidden says it exists. No server: the log is stood in for.
"""
import types

import command_bridge.cli as cli

TURNS = [
    {"id": 1, "lane": "magnus", "text": "hey magnus, status", "addressed": True, "reason": "wake"},
    {"id": 2, "lane": "magnus", "text": "Second one.", "addressed": False, "reason": "not-addressed"},
    {"id": 3, "lane": "magnus", "text": "It is a colour.", "addressed": False, "reason": "not-addressed"},
    {"id": 4, "lane": "magnus", "text": "follow the graders", "addressed": True, "reason": "voice:0.67"},
]


def _args(**kw):
    base = {"session": "dev", "limit": 0, "lane": "magnus", "full": False, "all_turns": False}
    base.update(kw)
    return types.SimpleNamespace(**base)


def _log(monkeypatch):
    monkeypatch.setattr(cli.store, "read_turns", lambda s: list(TURNS))
    monkeypatch.setattr(cli.store, "log_path", lambda s: "/tmp/dev.jsonl")


def test_room_speech_is_left_out_and_counted(monkeypatch):
    _log(monkeypatch)
    out = cli.cmd_turns(_args())
    assert [t["id"] for t in out["turns"]] == [1, 4]
    assert out["hidden_not_addressed"] == 2


def test_all_turns_lists_it_marked_not_addressed(monkeypatch):
    _log(monkeypatch)
    out = cli.cmd_turns(_args(all_turns=True))
    assert [t["id"] for t in out["turns"]] == [1, 2, 3, 4]
    assert [t.get("addressed") for t in out["turns"] if t["id"] in (2, 3)] == [False, False]
    assert "hidden_not_addressed" not in out


def test_limit_counts_only_his_turns(monkeypatch):
    _log(monkeypatch)
    assert [t["id"] for t in cli.cmd_turns(_args(limit=2))["turns"]] == [1, 4]


def test_the_raw_view_hides_it_too(monkeypatch):
    _log(monkeypatch)
    out = cli.cmd_turns(_args(full=True))
    assert [t["id"] for t in out["turns"]] == [1, 4] and out["hidden_not_addressed"] == 2
