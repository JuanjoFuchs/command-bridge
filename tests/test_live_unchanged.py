"""An act whose data is the frame's data already is not a new version (vela 2026-11-20 10:32).

The tasks board will refresh itself while he looks at it (every 2 minutes, and when it comes into view). If every
refresh wrote a new version, an unchanged board would be re-sent to every open page and redrawn each time, for
nothing. So an act that returns exactly the data on disk keeps its version, writes nothing, and says `changed: false`;
an act that changes anything moves the version as before (`changed: true`). Light: a real python subprocess per act.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from command_bridge import live


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_LIVE_HOME", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    live._acts.clear()


# Echoes `want` as the data: the same args give the same data. A `want` that is a JSON object is the data itself, written
# as given (key order and number types kept), so a test can return exactly the bytes it needs.
SCRIPT = """import json, sys
req = json.loads(sys.stdin.read())
want = req["args"].get("want") or ""
data = json.loads(want) if want.startswith("{") else {"board": want, "list": [1, 2]}
sys.stdout.write(json.dumps({"data": data, "result": {"ran": True}}))
"""
CTX = {"session": "main", "who": "test", "lanes": [], "roster": {}, "session_dir": "x"}


@pytest.fixture
def lane(tmp_path):
    d = tmp_path / "canvas" / "magnus"
    folder = d / f"board{live.FOLDER_SUFFIX}"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("<p>board</p>", encoding="utf-8")
    (folder / "echo.py").write_text(SCRIPT, encoding="utf-8")
    (folder / live.MANIFEST).write_text(json.dumps({"page": "index.html", "actions": {
        "refresh": {"argv": ["{python}", "echo.py"], "args": ["want"]}}}), encoding="utf-8")
    assert live.trust(d, "board", CTX)["trusted"]
    return d


def _act(lane: Path, want: str) -> dict:
    v = live.read_data(live.folder_of(lane, "board")).get("version")
    return live.act(lane, "board", "refresh", {"want": want}, CTX, v)


def _on_disk(lane: Path) -> dict:
    return live.read_data(live.folder_of(lane, "board"))


def test_new_data_moves_the_version_and_says_changed(lane):
    r = _act(lane, "a")
    assert r["ok"] and r["version"] == 1 and r["changed"] is True, r
    assert _on_disk(lane) == {"version": 1, "data": {"board": "a", "list": [1, 2]}}


def test_the_same_data_keeps_the_version_and_writes_nothing(lane):
    _act(lane, "a")
    path = live.folder_of(lane, "board") / live.DATA
    before = path.read_bytes()
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns - 10**10))   # 10 s ago
    old = path.stat().st_mtime_ns
    r = _act(lane, "a")
    assert r["ok"] and r["version"] == 1 and r["changed"] is False, r
    assert r["data"] == {"ran": True}                       # its result still comes back
    assert path.read_bytes() == before, "an unchanged act rewrote data.json"
    # ...but it was confirmed current, so the frame counts fresh from now (JJ: a board "that is
    # recent"): a touch, which the canvas's freshness reads, never a write.
    assert path.stat().st_mtime_ns > old, "an unchanged refresh left the frame's age where it was"


def test_a_change_after_an_unchanged_one_moves_it_again(lane):
    _act(lane, "a")
    _act(lane, "a")
    r = _act(lane, "b")
    assert r["version"] == 2 and r["changed"] is True, r


def test_the_first_act_on_an_empty_frame_is_a_change(lane):
    r = _act(lane, "")
    assert r["version"] == 1 and r["changed"] is True, r


def test_a_version_0_frame_writes_even_when_its_data_already_matches(lane):
    # A frame copied in with a data.json at version 0 (or none) has never been written by an act: the first one writes,
    # even if it returns those very bytes (mizar on ae0dc5e: the v0 guard was untested).
    path = live.folder_of(lane, "board") / live.DATA
    path.write_text(json.dumps({"version": 0, "data": {"board": "a", "list": [1, 2]}}), encoding="utf-8")
    r = _act(lane, "a")
    assert r["version"] == 1 and r["changed"] is True, r
    assert _on_disk(lane)["version"] == 1


# Python's == calls True == 1 == 1.0 and False == 0, so {"done": 1} would have kept {"done": true}: the page would never
# see a value change type. The comparison is the canonical JSON text (mizar on ae0dc5e).
@pytest.mark.parametrize("first, then", [
    ('{"done": true}', '{"done": 1}'),
    ('{"n": 1}', '{"n": 1.0}'),
    ('{"done": false}', '{"done": 0}'),
])
def test_a_value_that_changes_type_is_a_change(lane, first, then):
    _act(lane, first)
    r = _act(lane, then)
    assert r["version"] == 2 and r["changed"] is True, (first, then, r)
    assert _on_disk(lane)["data"] == json.loads(then)


def test_key_order_alone_is_not_a_change(lane):
    _act(lane, '{"a": 1, "b": 2}')
    r = _act(lane, '{"b": 2, "a": 1}')
    assert r["version"] == 1 and r["changed"] is False, r
