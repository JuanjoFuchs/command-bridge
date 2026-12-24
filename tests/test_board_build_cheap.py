"""The board the page gets every FLEET_REFRESH_S stays cheap when nothing moved.

The live server's own counters: about 3,700 builds in 3.3 hours with one page open, the fleet board ~44% of the
server's CPU. Measured off the live server against his registry (35 panes, 34 Claude Code lanes): ~208 file stats a
build, from reading every registry file twice, picking each lane's freshest log twice, and asking for each lane's
CLAUDE.md and AGENTS.md every build. And the 2 s push asked git with no period, so a root whose files moved ran
`git status` every 5 s (17.6 a minute live).
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from command_bridge import context_fill, fleet, server


def _reg(dirp: Path, name: str, lane: str, log: Path, cwd: Path) -> Path:
    p = dirp / f"{name}.json"
    p.write_text(json.dumps({"lane": lane, "harness": "claude-code", "log_path": str(log), "cwd": str(cwd),
                             "pane": name}), encoding="utf-8")
    return p


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "panes"
    reg.mkdir()
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_REGISTRY", str(reg))
    fleet._REGISTRY_CACHE.clear()
    return reg


def _count_reads(monkeypatch):
    reads = []
    real = Path.read_text

    def counting(self, *a, **k):
        reads.append(self.name)
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", counting)
    return reads


def test_the_registry_is_read_again_only_where_a_file_changed(registry, tmp_path, monkeypatch):
    log = tmp_path / "a.jsonl"
    log.write_text("", encoding="utf-8")
    a = _reg(registry, "p1", "alpha", log, tmp_path)
    _reg(registry, "p2", "beta", log, tmp_path)
    assert sorted(r["lane"] for r in fleet._load_registry()) == ["alpha", "beta"]
    reads = _count_reads(monkeypatch)
    assert sorted(r["lane"] for r in fleet._load_registry()) == ["alpha", "beta"]
    assert reads == [], "nothing changed: no file read"
    a.write_text(json.dumps({"lane": "alpha2", "harness": "claude-code", "log_path": str(log)}), encoding="utf-8")
    os.utime(a, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
    _reg(registry, "p3", "gamma", log, tmp_path)
    (registry / "p2.json").unlink()
    assert sorted(r["lane"] for r in fleet._load_registry()) == ["alpha2", "gamma"]
    assert sorted(reads) == ["p1.json", "p3.json"], "only the changed and the new file"


def test_a_rewrite_with_the_same_mtime_and_another_size_is_read_again(registry, tmp_path):
    log = tmp_path / "a.jsonl"
    a = _reg(registry, "p1", "alpha", log, tmp_path)
    fleet._load_registry()
    st = a.stat()
    a.write_text(json.dumps({"lane": "alpha-renamed", "harness": "claude-code"}), encoding="utf-8")
    os.utime(a, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert a.stat().st_mtime_ns == st.st_mtime_ns and a.stat().st_size != st.st_size
    assert [r["lane"] for r in fleet._load_registry()] == ["alpha-renamed"]


def test_a_caller_changing_a_record_never_changes_the_next_load(registry, tmp_path):
    p = registry / "p1.json"
    p.write_text(json.dumps({"lane": "alpha", "meta": {"tags": ["x"]}}), encoding="utf-8")
    first = fleet._load_registry()[0]
    first["lane"] = "changed"
    first["meta"]["tags"].append("y")
    assert fleet._load_registry()[0] == {"lane": "alpha", "meta": {"tags": ["x"]}}


def test_a_removed_registry_file_leaves_nothing_cached(registry, tmp_path):
    """The registry gains a file per pane ever launched and loses them when pruned: what is no longer there must not
    stay in memory for the life of the server."""
    log = tmp_path / "a.jsonl"
    for n in range(5):
        _reg(registry, f"p{n}", f"lane{n}", log, tmp_path)
    fleet._load_registry()
    for n in range(4):
        (registry / f"p{n}.json").unlink()
    assert [r["lane"] for r in fleet._load_registry()] == ["lane4"]
    cached = [os.path.basename(path) for files in fleet._REGISTRY_CACHE.values() for path in files]
    assert cached == ["p4.json"], cached


def test_a_lanes_instruction_files_are_looked_for_once_a_while_not_every_build(tmp_path, monkeypatch):
    (tmp_path / "AGENTS.md").write_text("x", encoding="utf-8")
    context_fill._HARNESS_SEEN.clear()
    clock = [1000.0]
    monkeypatch.setattr(context_fill.time, "monotonic", lambda: clock[0])
    looked = []
    real = os.path.isfile
    monkeypatch.setattr(context_fill.os.path, "isfile", lambda p: looked.append(p) or real(p))
    first = context_fill._harness_docs(str(tmp_path), set())
    assert [d["name"] for d in first] == ["AGENTS.md"]
    assert looked.count(str(tmp_path / "AGENTS.md")) == 1 and len(looked) == 2 * (1 + len(tmp_path.parents))
    looked.clear()
    assert context_fill._harness_docs(str(tmp_path), set()) == first and looked == []
    (tmp_path / "CLAUDE.md").write_text("y", encoding="utf-8")
    clock[0] += context_fill.HARNESS_DOCS_TTL_S + 1
    assert sorted(d["name"] for d in context_fill._harness_docs(str(tmp_path), set())) == ["AGENTS.md", "CLAUDE.md"]


def test_one_build_loads_the_registry_and_picks_each_lanes_log_once(registry, tmp_path, monkeypatch):
    log = tmp_path / "a.jsonl"
    log.write_text("", encoding="utf-8")
    _reg(registry, "p1", "alpha", log, tmp_path)
    calls = {"load": 0, "freshest": 0}
    real_load, real_fresh = fleet._load_registry, context_fill._freshest

    def load(*a, **k):
        calls["load"] += 1
        return real_load(*a, **k)

    def fresh(*a, **k):
        calls["freshest"] += 1
        return real_fresh(*a, **k)
    monkeypatch.setattr(fleet, "_load_registry", load)
    monkeypatch.setattr(context_fill, "_freshest", fresh)
    monkeypatch.setattr(fleet, "cached_board", lambda **k: {"lanes": [{"lane": "alpha", "activity": {}}]})
    server._fleet_activity(None)
    assert calls == {"load": 1, "freshest": 1}


def test_the_page_push_asks_on_its_own_period(monkeypatch):
    """Its git floor and the gatherer document's age then follow the push's 2 s, as the alert tick's follow its 15 s."""
    got = []

    class St:
        clients = {object()}
        session = "main"

    real_sleep = asyncio.sleep

    async def no_wait(_s):
        await real_sleep(0)

    def act(session, period_s=0.0):
        got.append(period_s)
        raise asyncio.CancelledError

    monkeypatch.setattr(server.asyncio, "sleep", no_wait)
    monkeypatch.setattr(server, "_active", lambda s: St)
    monkeypatch.setattr(server, "_fleet_activity", act)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server._broadcast_fleet_activity({"state": None}))
    assert got == [server.FLEET_REFRESH_S]
