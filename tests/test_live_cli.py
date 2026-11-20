"""`command-bridge live`: pin a live frame's scripts, list the pins, act through the server.

vela 12:28: any agent may run `live trust`, stamped `live_trusted` (hash, lane, who); doctor lists the pins. Driven
through `cli.main`, no server: trust and pins are file ops.
"""
from __future__ import annotations

import json

import pytest

from command_bridge import cli, config, live
from command_bridge.canvas.server import canvas_root


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_LIVE_HOME", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()


@pytest.fixture
def frame():
    folder = canvas_root(config.DEFAULT_SESSION) / "rigel" / "ant.live"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("<p>chart</p>", encoding="utf-8")
    (folder / "fetch.py").write_text("print('{}')\n", encoding="utf-8")
    (folder / live.MANIFEST).write_text(json.dumps({"actions": {"refresh": {"argv": ["{python}", "fetch.py"]}}}),
                                        encoding="utf-8")
    return folder


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(["live", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_trust_pins_and_says_what_it_pinned(frame, capsys):
    code, out = run(capsys, "trust", "ant", "--lane", "rigel")
    assert code == 0 and out["trusted"] is True and out["files"] == ["fetch.py", "index.html", "live.json"]
    assert any(p["digest"] == out["digest"] and p["who"] == "rigel" for p in live.pins())


def test_trust_another_lanes_frame_with_on(frame, capsys):
    code, out = run(capsys, "trust", "ant", "--lane", "magnus", "--on", "rigel")
    assert code == 0 and out["trusted"] and out["lane"] == "rigel"
    assert next(p for p in live.pins() if p["digest"] == out["digest"])["who"] == "magnus"


def test_trust_refuses_an_argv_that_leaves_the_folder(frame, capsys):
    (frame / live.MANIFEST).write_text(json.dumps({"actions": {"x": {"argv": ["{python}", "../up.py"]}}}),
                                       encoding="utf-8")
    code, out = run(capsys, "trust", "ant", "--lane", "rigel")
    assert code != 0 and out["code"] == "bad_argv"


def test_pins_lists_them(frame, capsys):
    run(capsys, "trust", "ant", "--lane", "rigel")
    code, out = run(capsys, "pins", "--lane", "rigel")
    assert code == 0 and [p["frame"] for p in out["pins"]] == ["ant"]


def test_trust_needs_a_lane(frame, capsys):
    code, out = run(capsys, "trust", "ant")
    assert code == 2 and out["code"] == "invalid_input"


def test_a_node_modules_above_the_run_root_is_found(tmp_path):
    # mizar on bef8eae (vela 13:06): node walks up from the run dir, so a node_modules in any folder above it would be
    # found by a pinned require. Doctor fails on one.
    assert live.node_modules_above(live.run_root()) == []
    (tmp_path / "node_modules").mkdir()
    assert live.node_modules_above(live.run_root()) == [str(tmp_path / "node_modules")]


def test_a_node_action_is_refused_while_a_node_modules_sits_above_the_run_root(tmp_path):
    # mizar 13:21: doctor alone is not enough; the act itself refuses (node_modules_above is cheap).
    lane = canvas_root(config.DEFAULT_SESSION) / "rigel"
    folder = lane / "n.live"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("<p>n</p>", encoding="utf-8")
    (folder / "act.js").write_text("process.stdout.write('{}')", encoding="utf-8")
    (folder / live.MANIFEST).write_text(json.dumps({"actions": {"go": {"argv": ["{node}", "act.js"]}}}),
                                        encoding="utf-8")
    assert live.trust(lane, "n", {"who": "t"})["trusted"]
    (tmp_path / "node_modules").mkdir()
    r = live.act(lane, "n", "go", {}, {"who": "t"}, 0)
    assert r["error"]["code"] == "unsafe_environment" and "node_modules" in r["error"]["message"], r


def test_canvas_copy_takes_a_live_frame_whole_and_it_stays_trusted(frame, capsys):
    # mizar's merge read (vela 13:37): a copy is the whole folder, data.json included; the pin is by content, so a
    # byte-identical copy acts with no new trust.
    (frame / "fetch.py").write_text("import sys, json\nsys.stdin.read()\nprint(json.dumps({'data': {'n': 1}}))\n",
                                    encoding="utf-8")
    (frame / live.DATA).write_text(json.dumps({"version": 4, "data": {"n": 0}}), encoding="utf-8")
    assert live.trust(frame.parent, "ant", {"who": "rigel"})["trusted"]
    code = cli.main(["canvas", "copy", "ant", "--from", "rigel", "--lane", "magnus"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["copied"] is True and out["id"] == "ant", out
    lead = canvas_root(config.DEFAULT_SESSION) / "magnus" / "ant.live"
    for name in ("index.html", "fetch.py", live.MANIFEST, live.DATA):
        assert (lead / name).read_bytes() == (frame / name).read_bytes(), name
    r = live.act(lead.parent, "ant", "refresh", {}, {"who": "magnus"}, 4)
    assert r["ok"] and r["version"] == 5, r


def test_a_recopy_replaces_the_folder_and_leaves_nothing_of_the_old_one(frame, capsys):
    lead = canvas_root(config.DEFAULT_SESSION) / "magnus" / "ant.live"
    lead.mkdir(parents=True)
    (lead / "stale.js").write_text("// old", encoding="utf-8")
    assert cli.main(["canvas", "copy", "ant", "--from", "rigel", "--lane", "magnus"]) == 0
    capsys.readouterr()
    assert not (lead / "stale.js").exists() and (lead / "index.html").exists()


def test_doctor_names_the_old_template_app_frames_left_in_a_lane():
    # The template frame apps are retired (JJ 12:21); a lane still holding one gets a finding with the way out.
    lane = canvas_root(config.DEFAULT_SESSION) / "magnus"
    lane.mkdir(parents=True, exist_ok=True)
    for name in ("tasks.html", "tasks.app.json", "tasks.data.json", "tasks.look.tpl"):
        (lane / name).write_text("{}", encoding="utf-8")
    assert live.old_app_frames(canvas_root(config.DEFAULT_SESSION)) == [
        {"lane": "magnus", "frame": "tasks", "files": ["tasks.app.json", "tasks.data.json", "tasks.look.tpl"]}]


def test_doctor_runs_the_live_check():
    import inspect
    src = inspect.getsource(cli.cmd_doctor)
    assert "node_modules_above(" in src and '"live"' in src and "live.pins()" in src and "old_app_frames(" in src


def test_describe_documents_the_live_frame_protocol(capsys):
    cli.main(["describe"])
    d = json.loads(capsys.readouterr().out)
    notes = json.dumps(d["commands"]["live"])
    for needle in ("live.json", "data.json", "cb-live-data", "cb-live-act", "not_trusted", "rate_limited",
                   "live_trusted", "{python}", "viewport"):
        assert needle in notes, needle
