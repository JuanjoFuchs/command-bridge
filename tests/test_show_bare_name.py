"""`say --show plan.mmd` finds the frame in the agent's lane folder, wherever the agent runs it from.

`describe` says --show takes a file in your lane folder (or just its id). A bare name with a suffix was resolved against
the working directory: from anywhere but the lane folder it was refused as "not in your lane folder", and whether the
file exists was asked in the wrong place too. A bare name now means that name in the lane folder; a path still has to
be inside it.
"""
import types

import pytest

from command_bridge import cli
from command_bridge.canvas import server as canvas_server

LANE = "procyon"


@pytest.fixture
def lane_dir(tmp_path, monkeypatch):
    root = tmp_path / "canvas"
    d = root / LANE
    d.mkdir(parents=True)
    (d / "plan.mmd").write_text("flowchart LR\n  A --> B\n", encoding="utf-8")
    monkeypatch.setattr(canvas_server, "canvas_root", lambda session=None: root)
    looks = []
    monkeypatch.setattr(cli, "_canvas", lambda session, op, payload, lane: looks.append(payload) or {"ok": True})
    monkeypatch.setattr(cli, "_bring_back", lambda session, lane, fid: None)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)                       # not the lane folder: where an agent usually runs from
    return d, looks


def _show(show):
    return cli._show_frame(types.SimpleNamespace(show=show, lane=LANE, session="main"))


def test_a_bare_file_name_is_the_file_in_the_lane_folder(lane_dir):
    _, looks = lane_dir
    got = _show("plan.mmd")
    assert got.get("ok") is True and got["id"] == "plan", got
    assert looks and looks[-1]["id"] == "plan"


def test_a_bare_name_that_is_not_there_says_so(lane_dir):
    got = _show("missing.mmd")
    assert got.get("code") == "invalid_input" and "no such file" in got["error"], got


def test_the_full_path_inside_the_folder_still_works(lane_dir):
    d, _ = lane_dir
    assert _show(str(d / "plan.mmd")).get("ok") is True


def test_a_path_outside_the_folder_is_still_refused(lane_dir, tmp_path):
    other = tmp_path / "elsewhere" / "plan.mmd"
    other.write_text("flowchart LR\n  A --> B\n", encoding="utf-8")
    got = _show("./plan.mmd".replace("./", str(tmp_path / "elsewhere") + "/"))
    assert got.get("code") == "invalid_input" and "not in your lane folder" in got["error"], got


def test_a_bare_id_is_unchanged(lane_dir):
    assert _show("plan").get("ok") is True
