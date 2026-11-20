"""`canvas copy` of a live frame brings its data with its page, so his first tap on the copy is not refused.

JJ 2026-11-19 11:51:57 (via vela): "I just clicked the Active Agents only check on the taskboard and the first time it
failed. But now and the second time it worked." magnus had run `canvas copy tasks --from vela` (11:51:03). The copy
took vela's page (drawn at version 5) and left magnus's own data from yesterday (version 4) beside it, so his first tap
was refused `conflict`. That fix (af96fce) copied the template app's four files; the template apps are retired (JJ
12:21), and a live frame is one `.live` folder copied whole, data.json included. Its intent, kept: the copy acts at the
version its page shows, and a plain frame still copies as itself.

Driven through `cli.main`, no server: the copy is a file op.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from command_bridge import cli, config, live
from command_bridge.canvas.server import canvas_root


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_LIVE_HOME", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    live._acts.clear()


def _live(folder: Path, version: int, page: str = "<p>board</p>") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.html").write_text(page, encoding="utf-8")
    # The act changes the data (v moves on), so a successful one is a new version: an act that returns the data it was
    # given is not one (test_live_unchanged.py).
    (folder / "act.py").write_text("import json, sys\nreq = json.loads(sys.stdin.read())\n"
                                   "sys.stdout.write(json.dumps({'data': {'v': req['version'] + 1}}))\n",
                                   encoding="utf-8")
    (folder / live.MANIFEST).write_text(json.dumps({"actions": {"filter": {"argv": ["{python}", "act.py"],
                                                                           "args": ["active"]}}}), encoding="utf-8")
    (folder / live.DATA).write_text(json.dumps({"version": version, "data": {"v": version}}), encoding="utf-8")


@pytest.fixture
def lanes() -> tuple[Path, Path]:
    root = canvas_root(config.DEFAULT_SESSION)
    worker, lead = root / "vela", root / "magnus"
    _live(worker / "tasks.live", 5, page="<p>vela's board</p>")
    _live(lead / "tasks.live", 4, page="<p>magnus's old board</p>")   # yesterday's copy, still there
    return worker, lead


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(["canvas", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_the_copy_brings_the_data_with_the_page(lanes, capsys):
    worker, lead = lanes
    code, out = run(capsys, "copy", "tasks", "--from", "vela", "--lane", "magnus")
    assert code == 0 and out["copied"] is True and out.get("live") is True
    for name in ("index.html", live.DATA, live.MANIFEST, "act.py"):
        assert (lead / "tasks.live" / name).read_bytes() == (worker / "tasks.live" / name).read_bytes(), name


def test_his_first_tap_on_the_copy_is_at_the_copys_version(lanes, capsys):
    worker, lead = lanes
    assert live.trust(worker, "tasks", {"who": "vela"})["trusted"]
    run(capsys, "copy", "tasks", "--from", "vela", "--lane", "magnus")
    # The page shows version 5 (the copied data's); the tap it sends is at 5, and it is not a conflict.
    r = live.act(lead, "tasks", "filter", {"active": "1"}, {"who": "live:browser"}, 5)
    assert r["ok"] and r["version"] == 6, r


def test_a_plain_frame_still_copies_as_itself(lanes, capsys):
    worker, lead = lanes
    (worker / "notes.md").write_text("# notes\n", encoding="utf-8")
    code, out = run(capsys, "copy", "notes", "--from", "vela", "--lane", "magnus")
    assert code == 0 and out["copied"] is True and "live" not in out and "app_files" not in out
    assert (lead / "notes.md").read_text(encoding="utf-8") == "# notes\n"
