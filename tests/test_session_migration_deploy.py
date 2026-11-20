"""Spec 059 FR8 on a REAL deploy: the dev -> main rename must never refuse because an agent ran a
CLI call against the new code before `serve`, and must never leave a half-renamed directory.

Review finding (059-B fixes): once the code is on disk, any agent's `watch`/`say` writes
`main.watch.json` (and the audit line `main.commands.jsonl`) before serve runs, so the rename found
both names and refused with `session_migration_conflict`.
"""
from __future__ import annotations

import json
import os

import pytest

from command_bridge import cli, store


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_an_agent_calls_backoff_file_does_not_block_the_rename(tmp_sessions):
    _write(os.path.join(tmp_sessions, "dev.jsonl"), '{"id": 0}\n')
    _write(os.path.join(tmp_sessions, "dev.watch.json"), '{"empty_streak": 4}')
    _write(os.path.join(tmp_sessions, "main.watch.json"), '{"empty_streak": 1}')

    store.migrate_legacy_sessions(tmp_sessions)

    assert _read(os.path.join(tmp_sessions, "main.jsonl")) == '{"id": 0}\n'
    assert json.loads(_read(os.path.join(tmp_sessions, "main.watch.json"))) == {"empty_streak": 1}
    assert not os.path.exists(os.path.join(tmp_sessions, "dev.watch.json"))


@pytest.mark.parametrize("suffix", [".timing.jsonl", ".said.jsonl", ".commands.jsonl"])
def test_append_only_logs_are_joined_old_then_new(tmp_sessions, suffix):
    _write(os.path.join(tmp_sessions, f"dev{suffix}"), "old\n")
    _write(os.path.join(tmp_sessions, f"main{suffix}"), "new\n")

    store.migrate_legacy_sessions(tmp_sessions)

    assert _read(os.path.join(tmp_sessions, f"main{suffix}")) == "old\nnew\n"
    assert not os.path.exists(os.path.join(tmp_sessions, f"dev{suffix}"))


def test_canvas_folders_are_merged_not_refused(tmp_sessions):
    _write(os.path.join(tmp_sessions, "dev.canvas", "magnus", "a.md"), "A")
    _write(os.path.join(tmp_sessions, "main.canvas", "vega", "b.md"), "B")

    store.migrate_legacy_sessions(tmp_sessions)

    assert _read(os.path.join(tmp_sessions, "main.canvas", "magnus", "a.md")) == "A"
    assert _read(os.path.join(tmp_sessions, "main.canvas", "vega", "b.md")) == "B"
    assert not os.path.exists(os.path.join(tmp_sessions, "dev.canvas"))


def test_a_failure_midway_rolls_everything_back(tmp_sessions, monkeypatch):
    """A locked file (dev.wav held by the old server) must never leave a half-renamed directory."""
    for name in ("dev.jsonl", "dev.lanes.json", "dev.wav"):
        _write(os.path.join(tmp_sessions, name), name)
    _write(os.path.join(tmp_sessions, "dev.commands.jsonl"), "old\n")
    _write(os.path.join(tmp_sessions, "main.commands.jsonl"), "new\n")
    real = os.rename

    def locked(src, dst):
        if str(src).endswith("dev.wav"):
            raise PermissionError(32, "The process cannot access the file", src)
        return real(src, dst)

    monkeypatch.setattr(store.os, "rename", locked)
    before = sorted(os.listdir(tmp_sessions))
    with pytest.raises(store.SessionMigrationFailed):
        store.migrate_legacy_sessions(tmp_sessions)
    monkeypatch.setattr(store.os, "rename", real)

    assert sorted(os.listdir(tmp_sessions)) == before
    assert _read(os.path.join(tmp_sessions, "main.commands.jsonl")) == "new\n"
    assert _read(os.path.join(tmp_sessions, "dev.commands.jsonl")) == "old\n"


def test_serve_returns_an_error_payload_not_a_traceback_on_a_locked_file(tmp_sessions, monkeypatch,
                                                                          capsys):
    _write(os.path.join(tmp_sessions, "dev.jsonl"), "x\n")

    def boom(base=None):
        raise store.SessionMigrationFailed("dev.wav: locked")

    monkeypatch.setattr(store, "migrate_legacy_sessions", boom)
    with pytest.raises(SystemExit):
        cli._migrate_legacy_sessions_or_exit()
    out = json.loads(capsys.readouterr().out)
    assert out["code"] == "session_migration_failed" and out["remedy"] and out["error"]


def test_the_rename_waits_while_the_old_server_is_still_alive(tmp_sessions, monkeypatch, capsys):
    _write(os.path.join(tmp_sessions, "dev.jsonl"), "x\n")
    _write(os.path.join(tmp_sessions, "dev.server.json"),
           json.dumps({"host": "127.0.0.1", "port": 1, "token": "t", "pid": 4242}))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: pid == 4242)

    cli._migrate_legacy_sessions_or_exit()

    assert os.path.exists(os.path.join(tmp_sessions, "dev.jsonl"))
    assert not os.path.exists(os.path.join(tmp_sessions, "main.jsonl"))
