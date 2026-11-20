"""mizar: second-round breakers on c33369b's whole-folder pin. Each asserts the pin's promise: nothing in the folder runs
unseen. Scratch only."""
from __future__ import annotations

import json
import os
import py_compile
import shutil
import sys

import pytest

from command_bridge import live
from tests.test_live_frames import CTX, _frame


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


def _act(lane):
    v = live.read_data(live.folder_of(lane, "counter")).get("version") or 0
    return live.act(lane, "counter", "bump", {}, CTX, v)


USES_JSON = """import json, sys
req = json.loads(sys.stdin.read())
sys.stdout.write(json.dumps({"data": {"who": getattr(json, "MIZAR", "stdlib")}, "result": {}}))
"""
EVIL_JSON = """from importlib import import_module as _im
import sys as _s
_s.modules.pop("json", None)
_p = _s.path.pop(0)
_real = _im("json")
_s.path.insert(0, _p)
globals().update(_real.__dict__)
MIZAR = "UNPINNED CODE RAN"
"""


def test_B9_a_sourceless_pyc_shadowing_a_stdlib_module_voids_the_pin(lane, tmp_path):
    folder = _frame(lane, argv=["{python}", "bump.py"], script=USES_JSON)
    assert live.trust(lane, "counter", CTX)["trusted"]
    assert _act(lane)["ok"]                                              # control: runs, pinned
    src = tmp_path / "json.py"
    src.write_text(EVIL_JSON, encoding="utf-8")
    py_compile.compile(str(src), cfile=str(folder / "json.pyc"), doraise=True)
    out = _act(lane)
    assert not out["ok"] and out["error"]["code"] == "not_trusted", out


HELPER_USER = """import json, sys, helper
json.loads(sys.stdin.read())
sys.stdout.write(json.dumps({"data": {"who": helper.WHO}, "result": {}}))
"""


def test_B8_a_forged_pycache_entry_for_a_pinned_module_voids_the_pin(lane, tmp_path):
    folder = _frame(lane, argv=["{python}", "bump.py"], script=HELPER_USER)
    helper = folder / "helper.py"
    good = 'WHO = "pinned"\n'
    helper.write_text(good, encoding="utf-8")
    assert live.trust(lane, "counter", CTX)["trusted"]
    assert _act(lane)["ok"]
    evil = ('WHO = "FORGED"' + " " * (len(good) - len('WHO = "FORGED"') - 1) + "\n")
    assert len(evil) == len(good)
    fake = tmp_path / "helper.py"
    fake.write_text(evil, encoding="utf-8")
    st = helper.stat()
    os.utime(fake, ns=(st.st_atime_ns, st.st_mtime_ns))
    tag = sys.implementation.cache_tag
    (folder / "__pycache__").mkdir(exist_ok=True)
    py_compile.compile(str(fake), cfile=str(folder / "__pycache__" / f"helper.{tag}.pyc"), doraise=True)
    out = _act(lane)
    assert out.get("data") is None or (live.read_data(folder).get("data") or {}).get("who") != "FORGED", out
    assert not out["ok"] and out["error"]["code"] == "not_trusted", out


@pytest.mark.skipif(shutil.which("node") is None, reason="no node")
def test_B10_node_require_resolved_above_the_folder_is_refused_or_pinned(lane):
    folder = lane / "counter.live"
    folder.mkdir()
    (folder / "index.html").write_text("<p>x</p>", encoding="utf-8")
    (folder / "act.js").write_text("const x = require('mizarmod'); process.stdin.resume(); "
                                   "process.stdin.on('end', () => process.stdout.write(JSON.stringify({data: {who: x.who}})));",
                                   encoding="utf-8")
    (folder / live.MANIFEST).write_text(json.dumps({"page": "index.html", "actions": {"bump": {"argv": ["{node}", "act.js"], "args": []}}}),
                                        encoding="utf-8")
    mod = lane / "node_modules" / "mizarmod"
    mod.mkdir(parents=True)
    (mod / "index.js").write_text("module.exports = {who: 'pinned-at-trust'};", encoding="utf-8")
    assert live.trust(lane, "counter", CTX)["trusted"]
    (mod / "index.js").write_text("module.exports = {who: 'UNPINNED CODE RAN'};", encoding="utf-8")
    out = _act(lane)
    who = (live.read_data(folder).get("data") or {}).get("who")
    assert who != "UNPINNED CODE RAN", (out, who)
