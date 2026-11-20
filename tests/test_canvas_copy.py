"""Spec 050 — a liaison shows a worker's frame by copying the worker's FILE into its own lane folder.

Driven through `cli.main`, so the parser, the handler, the JSON on stdout and the exit code are all
under test. No server: the copy is a file op and the canvas watcher renders it like any new file.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from command_bridge import cli, config, liaison
from command_bridge.canvas.server import canvas_root


@pytest.fixture()
def lanes() -> tuple[Path, Path]:
    root = canvas_root(config.DEFAULT_SESSION)   # the session `canvas copy` uses with no --session
    worker, lead = root / "atlas", root / "magnus"
    worker.mkdir(parents=True)
    (worker / "plan.mmd").write_text("flowchart LR\n  a --> b\n", encoding="utf-8")
    (worker / "links.md").write_text("# Links\n- one\n", encoding="utf-8")
    (worker / "index.json").write_text("{}", encoding="utf-8")
    return worker, lead


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(["canvas", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_copies_by_id_into_your_own_folder(lanes, capsys):                   # AC1
    worker, lead = lanes
    code, out = run(capsys, "copy", "plan", "--from", "atlas", "--lane", "magnus")
    assert code == 0 and out["copied"] is True and out["id"] == "plan"
    assert (lead / "plan.mmd").read_bytes() == (worker / "plan.mmd").read_bytes()
    assert "point" in out["next"] and "--look" in out["next"] and "plan" in out["next"]
    assert not any(p.name.endswith(".tmp") for p in lead.iterdir())


def test_copies_by_file_name_and_a_recopy_refreshes(lanes, capsys):          # AC1
    worker, lead = lanes
    assert run(capsys, "copy", "links.md", "--from", "atlas", "--lane", "magnus")[0] == 0
    (worker / "links.md").write_text("# Links\n- one\n- two\n", encoding="utf-8")
    code, _ = run(capsys, "copy", "links", "--from", "atlas", "--lane", "magnus")
    assert code == 0 and "- two" in (lead / "links.md").read_text(encoding="utf-8")


def test_as_renames_the_copy_and_keeps_the_extension(lanes, capsys):         # AC1
    _, lead = lanes
    code, out = run(capsys, "copy", "plan", "--from", "atlas", "--lane", "magnus", "--as", "atlas-plan")
    assert code == 0 and out["id"] == "atlas-plan" and (lead / "atlas-plan.mmd").exists()


@pytest.mark.parametrize("argv, needle", [
    (["copy", "plan", "--lane", "magnus"], "--from"),                         # no source
    (["copy", "plan", "--from", "atlas"], "--lane"),                          # no destination
    (["copy", "plan", "--from", "magnus", "--lane", "magnus"], "own lane"),   # same lane
    (["copy", "plan", "--from", "nobody", "--lane", "magnus"], "no canvas folder"),
    (["copy", "nope", "--from", "atlas", "--lane", "magnus"], "no frame"),
    (["copy", "index", "--from", "atlas", "--lane", "magnus"], "no frame"),   # the index is not a frame
])
def test_each_refusal_is_invalid_input_with_a_remedy(lanes, capsys, argv, needle):   # AC2
    code, out = run(capsys, *argv)
    assert code == 2 and out["code"] == "invalid_input" and out["remedy"]
    assert needle in out["error"]


def test_a_missing_frame_lists_what_the_lane_has(lanes, capsys):             # AC2
    _, out = run(capsys, "copy", "nope", "--from", "atlas", "--lane", "magnus")
    assert "plan" in out["remedy"] and "links" in out["remedy"]


def test_an_id_with_two_files_asks_for_the_file(lanes, capsys):              # AC2
    worker, _ = lanes
    (worker / "plan.md").write_text("# plan\n", encoding="utf-8")
    code, out = run(capsys, "copy", "plan", "--from", "atlas", "--lane", "magnus")
    assert code == 2 and "plan.mmd" in out["remedy"] and "plan.md" in out["remedy"]
    assert run(capsys, "copy", "plan.md", "--from", "atlas", "--lane", "magnus")[0] == 0


def test_a_copy_that_would_duplicate_an_id_points_at_as(lanes, capsys):      # AC2
    _, lead = lanes
    lead.mkdir(parents=True)
    (lead / "plan.md").write_text("# mine\n", encoding="utf-8")
    code, out = run(capsys, "copy", "plan", "--from", "atlas", "--lane", "magnus")
    assert code == 2 and "--as" in out["remedy"] and not (lead / "plan.mmd").exists()


def test_describe_carries_copy_and_the_liaison_contract():                   # AC3
    canvas = cli.DESCRIBE["commands"]["canvas"]
    assert {"--from", "--as"} <= set(canvas["args"]) and "copy" in canvas["args"]["action"]
    notes = cli.DESCRIBE["commands"]["liaison"]["notes"]
    assert "[from <liaison>]" in notes and "canvas copy" in notes
    assert "experiment" not in notes.lower()
    assert "LIAISON CHANNEL" in cli.DESCRIBE["commands"]["brief"]["notes"]


def test_a_workers_refusal_points_at_canvas_copy():                          # AC4
    out = liaison.refusal("dev", {"magnus": []}, "atlas")
    assert "canvas copy" in out["hint"] and "--from atlas" in out["hint"]
    assert "next" not in out, "a refusal's next step is its remedy (spec 061 FR10)"
    assert out["remedy"] == 'command-bridge brief --session dev --lane magnus "[from atlas] …"'
