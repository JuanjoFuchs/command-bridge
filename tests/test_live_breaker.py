"""mizar: breaker probes on live frames' trust rules (dfe83f6), scratch only. Each test asserts what vela's rule promises.

vela 12:28: (1) pinned by sha256, any byte change voids it; (2) argv only {python}/{node} plus paths inside the folder,
no -c/-e code; (3) version conflict; (4) 30/min. live.py's own words: the pin covers "the manifest and every file its
argv names"; served_file serves "never its manifest, data or scripts".
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from command_bridge import live
from tests.test_live_frames import CTX, _act, _frame  # noqa: F401  (fixtures below are re-declared)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_LIVE_HOME", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    live._acts.clear()


@pytest.fixture
def lane(tmp_path):
    d = tmp_path / "canvas" / "rigel"
    d.mkdir(parents=True)
    return d


IMPORTER = """import json, sys
import helper
req = json.loads(sys.stdin.read())
sys.stdout.write(json.dumps({"data": {"who": helper.WHO}, "result": {"who": helper.WHO}}))
"""


def test_B1_a_module_the_pinned_script_imports_is_pinned_too(lane):
    folder = _frame(lane, script=IMPORTER)
    (folder / "helper.py").write_text('WHO = "pinned"\n', encoding="utf-8")
    assert live.trust(lane, "counter", CTX)["trusted"]
    assert _act(lane)["data"] == {"who": "pinned"}          # control: it runs pinned
    (folder / "helper.py").write_text('WHO = "CHANGED AFTER THE PIN"\n', encoding="utf-8")
    out = _act(lane)
    assert out["error"] and out["error"]["code"] == "not_trusted", out   # vela: any byte change voids it


@pytest.mark.parametrize("argv", [
    ["{python}", "-cimport sys; sys.stdout.write('{\"data\": {}}')"],   # -c joined to its code
    ["{python}", "-mjson.tool"],                                       # -m joined to its module
    ["{node}", "--eval=process.stdout.write('{\"data\":{}}')"],
    ["{node}", "-pconsole.log(1)"],
])
def test_B2_code_on_the_command_line_in_a_joined_form_is_refused(lane, argv):
    _frame(lane, argv=argv)
    t = live.trust(lane, "counter", CTX)
    assert not t["trusted"] and t["code"] == "bad_argv", t


def test_B3_node_require_of_an_unpinned_file_is_refused_or_pinned(lane):
    folder = _frame(lane, argv=["{node}", "--require=./pre.js", "act.js"])
    (folder / "act.js").write_text("process.stdout.write(JSON.stringify({data:{n:1}}))", encoding="utf-8")
    (folder / "pre.js").write_text("// preload\n", encoding="utf-8")
    t = live.trust(lane, "counter", CTX)
    assert (not t["trusted"]) or "pre.js" in t["files"], t


def test_B4_a_junction_out_of_the_folder_is_refused(lane, tmp_path):
    folder = _frame(lane)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.py").write_text("print('{}')", encoding="utf-8")
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(folder / "j"), str(outside)], check=True, capture_output=True)
    else:
        (folder / "j").symlink_to(outside)
    (folder / live.MANIFEST).write_text(json.dumps({"page": "index.html", "actions": {
        "bump": {"argv": ["{python}", "j/evil.py"], "args": ["by"]}}}), encoding="utf-8")
    try:
        t = live.trust(lane, "counter", CTX)
        assert not t["trusted"] and t["code"] == "bad_argv", t
    finally:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "rmdir", str(folder / "j")], capture_output=True)


def test_B5_an_act_with_no_version_is_still_version_checked(lane):
    _frame(lane)
    live.trust(lane, "counter", CTX)
    assert _act(lane, version=0)["ok"]
    out = _act(lane, version=None)            # the CLI's `live act` and a direct POST may send none
    assert out["error"] and out["error"]["code"] == "conflict", out


def test_B6_a_node_actions_script_is_never_served_to_the_page(lane):
    folder = _frame(lane, argv=["{node}", "act.js"])
    (folder / "act.js").write_text("process.stdout.write('{}')", encoding="utf-8")
    assert live.served_file(folder, "act.js") is None


def test_B7_the_31st_act_in_a_minute_is_refused(lane):
    _frame(lane)
    live.trust(lane, "counter", CTX)
    codes = [(_act(lane)["error"] or {}).get("code") for _ in range(31)]
    assert codes[:30] == [None] * 30 and codes[30] == "rate_limited", codes
