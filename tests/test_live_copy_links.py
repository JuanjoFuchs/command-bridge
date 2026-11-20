"""`canvas copy` of a live frame never carries what a link out of the worker's folder points at.

mizar on 20c9b01 (vela 2026-11-19 14:03): "copytree with symlinks=False follows a Windows junction (3.11 doesn't count it
as a link), so a worker's x.live/j -> C:/Users/<you> copies that whole tree into the lead's lane, and private files
become servable. Proper: refuse a source folder holding any entry that resolves outside it ... and copy only the files
_pinned_files would list plus data.json."

Driven through `cli.main`, no server: the copy is a file op. Junctions need Windows (no privilege); the symlink case
skips where the OS refuses to make one.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from command_bridge import cli, config, live
from command_bridge.canvas.server import canvas_root

windows = pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_LIVE_HOME", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    live._acts.clear()


def _junction(link: Path, target: Path) -> None:
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


@pytest.fixture
def lanes(tmp_path) -> tuple[Path, Path, Path]:
    root = canvas_root(config.DEFAULT_SESSION)
    worker, lead = root / "vela", root / "magnus"
    folder = worker / "tasks.live"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("<p>board</p>", encoding="utf-8")
    (folder / "act.py").write_text("print('{}')\n", encoding="utf-8")
    (folder / live.MANIFEST).write_text(json.dumps({"actions": {"go": {"argv": ["{python}", "act.py"]}}}),
                                        encoding="utf-8")
    (folder / live.DATA).write_text(json.dumps({"version": 1, "data": {}}), encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir()
    (private / "secret.txt").write_text("his private file", encoding="utf-8")
    return folder, lead, private


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(["canvas", *argv])
    return code, json.loads(capsys.readouterr().out)


def _nothing_landed(lead: Path) -> None:
    assert not any("secret" in p.name for p in lead.rglob("*")) if lead.exists() else True
    if lead.exists():
        assert not (lead / "tasks.live").exists()
        assert not [p for p in lead.iterdir() if p.name.endswith(".copying")]


@windows
def test_a_junction_out_of_the_workers_folder_refuses_the_copy(lanes, capsys):
    folder, lead, private = lanes
    _junction(folder / "j", private)
    code, out = run(capsys, "copy", "tasks", "--from", "vela", "--lane", "magnus")
    assert out["copied"] is False and out["code"] == "linked_entry", out
    _nothing_landed(lead)


@windows
def test_a_junction_to_its_own_folder_refuses_the_copy_and_ends(lanes, capsys):
    # Inside, but a loop: a walk that follows it never ends. A frame needs no linked folder.
    folder, lead, _ = lanes
    (folder / "sub").mkdir()
    _junction(folder / "sub" / "loop", folder)
    code, out = run(capsys, "copy", "tasks", "--from", "vela", "--lane", "magnus")
    assert out["copied"] is False and out["code"] == "linked_entry", out
    _nothing_landed(lead)


def test_a_file_symlink_out_of_the_folder_refuses_the_copy(lanes, capsys):
    folder, lead, private = lanes
    try:
        (folder / "notes.txt").symlink_to(private / "secret.txt")
    except OSError:
        pytest.skip("this OS account cannot make symlinks")
    code, out = run(capsys, "copy", "tasks", "--from", "vela", "--lane", "magnus")
    assert out["copied"] is False and out["code"] == "linked_entry", out
    _nothing_landed(lead)


def test_the_copy_carries_exactly_the_pinned_files_and_the_data(lanes, capsys):
    folder, lead, _ = lanes
    (folder / "lib").mkdir()
    (folder / "lib" / "vega.js").write_text("// lib\n", encoding="utf-8")
    pinned = live.trust(folder.parent, "tasks", {"who": "vela"})
    assert pinned["trusted"], pinned
    code, out = run(capsys, "copy", "tasks", "--from", "vela", "--lane", "magnus")
    assert code == 0 and out["copied"] is True, out
    got = sorted(p.relative_to(lead / "tasks.live").as_posix() for p in (lead / "tasks.live").rglob("*") if p.is_file())
    assert got == sorted(pinned["files"] + [live.DATA]), got
    # Byte-identical, so the lead's copy acts on the worker's pin with no new trust.
    r = live.act(lead, "tasks", "go", {}, {"who": "live:browser"}, 1)
    assert r.get("error", {}).get("code") != "not_trusted", r
