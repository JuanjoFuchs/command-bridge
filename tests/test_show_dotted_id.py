"""`say --show <id>` finds a frame whose id holds dots (`release-0.1.0-phone`), as `canvas copy` does.

`say --show release-0.1.0-phone` failed "no such file" until `.html` was appended: the name's last dot made it look
like a file (`.0-phone` as a suffix), and the id was cut at it (`release-0`). A name is a frame FILE only when it ends
in a frame kind's extension (`canvas.folder.kind_of`); anything else is an id, dots and all. One reader for every
verb: `canvas_folder.frame_id`.
"""
from __future__ import annotations

import types

import pytest

from command_bridge import cli, config
from command_bridge.canvas import folder as canvas_folder
from command_bridge.canvas.server import canvas_root


@pytest.mark.parametrize("name, fid", [
    ("release-0.1.0-phone", "release-0.1.0-phone"),
    ("tni-0.1.0-spot-check", "tni-0.1.0-spot-check"),
    ("release-0.1.0-phone.html", "release-0.1.0-phone"),
    ("plan.mmd", "plan"),
    ("plan", "plan"),
    ("v2.5", "v2.5"),
])
def test_a_frame_id_is_the_name_unless_it_ends_in_a_frame_kind(name, fid):
    assert canvas_folder.frame_id(name) == fid
    assert cli._show_id(name) == fid


def _show(monkeypatch, show: str) -> tuple[dict, list]:
    looks: list = []
    monkeypatch.setattr(cli, "_canvas", lambda session, verb, body, lane=None: looks.append(body) or {"ok": True})
    monkeypatch.setattr(cli, "_bring_back", lambda *a, **k: None)
    args = types.SimpleNamespace(show=show, session=config.DEFAULT_SESSION, lane="magnus")
    return cli._show_frame(args), looks


def test_say_show_finds_a_dotted_id_in_the_lane_folder(monkeypatch):
    lane = canvas_root(config.DEFAULT_SESSION) / "magnus"
    lane.mkdir(parents=True)
    (lane / "release-0.1.0-phone.html").write_text("<p>release</p>", encoding="utf-8")
    out, looks = _show(monkeypatch, "release-0.1.0-phone")
    assert out.get("ok") is True and out["id"] == "release-0.1.0-phone", out
    assert looks == [{"id": "release-0.1.0-phone", "all": False, "clip": True}]


def test_a_named_file_that_is_missing_is_still_refused(monkeypatch):
    (canvas_root(config.DEFAULT_SESSION) / "magnus").mkdir(parents=True)
    out, looks = _show(monkeypatch, "release-0.1.0-phone.html")
    assert out["code"] == "invalid_input" and "no such file" in out["error"] and looks == []
