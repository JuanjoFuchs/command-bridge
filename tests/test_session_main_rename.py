"""Spec 059 Stage 3 (FR8, AC10): the default session is called `main`, `dev` is an alias for it, and the
first server start renames every `sessions/dev.*` entry to `main.*` with nothing lost.

JJ, voice, 2026-10-21: *"instead of dev I would like to call it main."*

Seams:
- `store.resolve_session` — the one function every accepted name goes through. Catches a `dev` that
  reaches the disk as `dev`; misses a caller that never calls it (the CLI tests below cover the CLI).
- `store.migrate_legacy_sessions` — the rename on a seeded temp sessions dir. Catches a lost or
  partially-renamed file, a renamed bystander session, an overwrite; misses nothing about the live
  server, which it never touches.
- `command-bridge serve` / `turns --session dev` through `cli.main` — the start path runs the migration
  BEFORE the runtime file is written, and the old name still reaches the migrated log.
"""
from __future__ import annotations

import argparse
import json
import os
import pickle

import pytest

from command_bridge import cli, config, server, store


def _seed_dev(base) -> dict[str, bytes]:
    """A `dev` session as the live server leaves one on disk, plus bystanders that must not move."""
    base.mkdir(parents=True, exist_ok=True)
    turns = [{"id": i, "session": "dev", "t_start": 0.0, "t_end": 1.0, "text": f"turn {i}",
              "addressed": True, "final": True, "wall": "2026-10-21T12:00:00-04:00",
              "lane": "magnus"} for i in (40, 41, 42)]
    files = {
        "dev.jsonl": "".join(json.dumps(t) + "\n" for t in turns).encode(),
        "dev.consumed.json": json.dumps({"cursor": 41, "lanes": {"magnus": 41}}).encode(),
        "dev.held.pkl": pickle.dumps({"magnus": ["clip-7"]}),
        "dev.said.jsonl": b'{"clip": "c1", "text": "hi"}\n',
        "dev.timing.jsonl": b'{"clip": "c1", "event": "played"}\n',
        "dev.server.json": json.dumps({"host": "127.0.0.1", "port": 8799, "token": "t"}).encode(),
        "dev.lanes.json": json.dumps({"lanes": ["magnus"]}).encode(),
        "dev.live.json": json.dumps({"lane": "magnus"}).encode(),
    }
    for name, data in files.items():
        (base / name).write_bytes(data)
    (base / "dev.canvas" / "magnus").mkdir(parents=True)
    (base / "dev.canvas" / "magnus" / "001.html").write_bytes(b"<p>frame</p>")
    (base / "dev.canvas-archive").mkdir()
    (base / "dev.canvas-archive" / "old.md").write_bytes(b"# old")
    # Bystanders: another session, and one whose name merely STARTS with "dev".
    (base / "demo.jsonl").write_bytes(b'{"id": 0}\n')
    (base / "dev-old.jsonl").write_bytes(b'{"id": 0}\n')
    return files


# ------------------------------------------------------------------ the one default + the alias


def test_the_default_session_is_main_and_dev_is_its_alias():
    assert config.DEFAULT_SESSION == "main"
    assert store.resolve_session("dev") == "main"
    assert store.resolve_session(None) == "main"
    assert store.resolve_session("") == "main"
    assert store.resolve_session("main") == "main"
    assert store.resolve_session("tinkerers") == "tinkerers"


def test_resolve_still_rejects_an_unsafe_name():
    with pytest.raises(ValueError):
        store.resolve_session("../etc")


@pytest.mark.parametrize("argv", [
    ["say", "hi"], ["watch"], ["turns"], ["status"], ["stop"], ["serve"], ["describe"],
])
def test_every_cli_command_defaults_to_main(argv):
    args = cli.build_parser().parse_args(argv)
    assert args.session == "main"


@pytest.mark.parametrize("cmd", ["say", "watch", "turns", "status", "stop", "serve"])
def test_cli_session_dev_resolves_to_main(cmd):
    argv = [cmd, "--session", "dev"] + (["hi"] if cmd == "say" else [])
    assert cli.build_parser().parse_args(argv).session == "main"


def test_every_session_flag_reads_the_one_default():
    """Every `--session` in the parser goes through the one default — none kept a `dev` literal."""
    parser = cli.build_parser()
    seen = 0
    subs = next(a for a in parser._actions                     # noqa: SLF001 — the parser IS the contract
                if isinstance(a, argparse._SubParsersAction))  # noqa: SLF001
    for name, sub in subs.choices.items():
        for a in sub._actions:                                # noqa: SLF001
            if "--session" in a.option_strings:
                seen += 1
                assert a.default == config.DEFAULT_SESSION, name
                assert a.type is store.canonical_session, name
    assert seen > 20   # the hit count: a parser walk that found nothing would read as clean


def test_runtime_lookup_finds_an_unmigrated_server_under_main(tmp_path):
    """A new CLI talking to an old server still running as `dev` (before its first restart onto this
    code) must find it — otherwise `stop` cannot reach the server it is meant to restart."""
    base = tmp_path / "sessions"
    base.mkdir()
    (base / "dev.server.json").write_text(json.dumps({"host": "127.0.0.1", "port": 8799,
                                                      "token": "t", "pid": 1}), encoding="utf-8")
    rt = cli.read_runtime("main")
    assert rt is not None and rt["port"] == 8799


# ------------------------------------------------------------------ the migration


def test_migration_renames_every_dev_entry_and_keeps_its_bytes(tmp_path):
    base = tmp_path / "sessions"
    files = _seed_dev(base)

    moved = store.migrate_legacy_sessions(str(base))

    for name, data in files.items():
        assert not (base / name).exists(), name
        assert (base / ("main" + name[len("dev"):])).read_bytes() == data, name
    assert (base / "main.canvas" / "magnus" / "001.html").read_bytes() == b"<p>frame</p>"
    assert (base / "main.canvas-archive" / "old.md").read_bytes() == b"# old"
    assert not (base / "dev.canvas").exists()
    assert (base / "demo.jsonl").exists() and (base / "dev-old.jsonl").exists()
    assert not (base / "main-old.jsonl").exists()
    assert len(moved) == len(files) + 2


def test_migrated_session_reads_back_with_its_turn_ids_and_cursor(tmp_path):
    base = tmp_path / "sessions"
    _seed_dev(base)
    store.migrate_legacy_sessions(str(base))
    assert [t["id"] for t in store.read_turns("main", str(base))] == [40, 41, 42]
    assert store.next_id("main", str(base)) == 43
    assert store.read_consumed_cursor("main", str(base)) == 41
    assert store.read_live_lane("main", str(base)) == "magnus"


def test_migration_is_idempotent(tmp_path):
    base = tmp_path / "sessions"
    _seed_dev(base)
    store.migrate_legacy_sessions(str(base))
    before = sorted(os.listdir(base))
    assert store.migrate_legacy_sessions(str(base)) == []
    assert sorted(os.listdir(base)) == before


def test_migration_refuses_rather_than_overwrite_and_moves_nothing(tmp_path):
    base = tmp_path / "sessions"
    files = _seed_dev(base)
    (base / "main.jsonl").write_bytes(b'{"id": 999}\n')

    with pytest.raises(store.SessionMigrationConflict) as exc:
        store.migrate_legacy_sessions(str(base))

    assert "main.jsonl" in str(exc.value)
    assert exc.value.conflicts == [("dev.jsonl", "main.jsonl")]
    assert (base / "main.jsonl").read_bytes() == b'{"id": 999}\n'
    for name in files:                       # all or nothing: not one dev.* entry moved
        assert (base / name).exists(), name


def test_the_audit_log_a_pre_restart_cli_call_wrote_is_joined_not_refused(tmp_path):
    """The `stop` that precedes the restart onto this code already logs to `main.commands.jsonl`.
    Refusing on it would refuse every real upgrade; joining old-then-new loses no line."""
    base = tmp_path / "sessions"
    _seed_dev(base)
    (base / "dev.commands.jsonl").write_bytes(b'{"verb": "watch"}\n{"verb": "say"}\n')
    (base / "main.commands.jsonl").write_bytes(b'{"verb": "stop"}\n')

    store.migrate_legacy_sessions(str(base))

    assert (base / "main.commands.jsonl").read_bytes() == (
        b'{"verb": "watch"}\n{"verb": "say"}\n{"verb": "stop"}\n')
    assert not (base / "dev.commands.jsonl").exists()


def test_migration_with_no_sessions_dir_is_a_no_op(tmp_path):
    assert store.migrate_legacy_sessions(str(tmp_path / "missing")) == []


# ------------------------------------------------------------------ AC10 through the CLI


def test_serve_migrates_before_it_writes_the_runtime_file(tmp_path, monkeypatch):
    """AC10: the first `serve` renames the dev files, and then the server starts on `main`.

    `server.run` is the boundary: it binds a port and loads speech models, neither of which this test
    may do. What it receives, and what is on disk when it is called, is the contract."""
    base = tmp_path / "sessions"
    files = _seed_dev(base)
    seen = {}

    def fake_run(session, **kw):
        seen["session"] = session
        seen["turns"] = [t["id"] for t in store.read_turns(session, str(base))]
        seen["held"] = (base / f"{session}.held.pkl").read_bytes()
        seen["listing"] = sorted(os.listdir(base))

    monkeypatch.setattr(server, "run", fake_run)
    cli.main(["serve", "--session", "dev", "--port", "8799", "--token", "probe"])

    assert seen["session"] == "main"
    assert seen["turns"] == [40, 41, 42]
    assert seen["held"] == files["dev.held.pkl"]
    assert not [n for n in seen["listing"] if n.startswith("dev.")]
    rt = json.loads((base / "main.server.json").read_text(encoding="utf-8"))
    assert rt["port"] == 8799 and rt["token"] == "probe"


def test_serve_refuses_a_conflicting_migration_with_a_remedy(tmp_path, monkeypatch, capsys):
    base = tmp_path / "sessions"
    _seed_dev(base)
    (base / "main.jsonl").write_bytes(b'{"id": 999}\n')
    monkeypatch.setattr(server, "run", lambda **kw: pytest.fail("server started over a conflict"))

    with pytest.raises(SystemExit) as exc:
        cli.main(["serve", "--port", "8799", "--token", "probe"])

    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["code"] == "session_migration_conflict"
    assert "main.jsonl" in out["error"] and out["remedy"]
    assert (base / "dev.server.json").exists() and not (base / "main.server.json").exists()


def test_turns_with_session_dev_reads_the_migrated_main_log(tmp_path, monkeypatch, capsys):
    """AC10's second half: `--session dev` reaches `main` after the rename."""
    base = tmp_path / "sessions"
    _seed_dev(base)
    store.migrate_legacy_sessions(str(base))
    cli.main(["turns", "--session", "dev", "--lane", "magnus"])
    out = json.loads(capsys.readouterr().out)
    assert [t["id"] for t in out["turns"]] == [40, 41, 42]
