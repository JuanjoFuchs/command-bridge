"""Live frames: one self-contained folder per frame, hosted by CB, its actions run only when pinned.

JJ 2026-11-19 12:21:45-12:22:12 (via magnus): "I don't want the templates to be part of Command Bridge." · "Command
Bridge only holds the ability to render a live frame and the communication channel and protocol back through it, and
that's it." 12:26:02: "I would like somehow these frames to be self-contained. If a folder is what contains it, that's
fine. But the frame itself should be self-contained into a single thing." 12:26:36: "Yes, it's a go."

The trust rules (vela 12:28, approved): an action runs only if (1) the folder's manifest and every file its argv names
hash to a pin in the config-dir registry (any byte change voids it); (2) its argv comes from the manifest, starts with a
registry interpreter, and names nothing outside the folder; (3) it is at the version the page was drawn at; and (4) the
frame is under its rate cap (a refusal is stamped). Light: a real python subprocess per act, no server, no browser.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from command_bridge import live


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_LIVE_HOME", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    live._acts.clear()


@pytest.fixture
def stamps(monkeypatch):
    got: list[tuple[str, dict]] = []
    monkeypatch.setattr(live.timing, "stamp", lambda session, stage, **f: got.append((stage, f)))
    return got


SCRIPT = """import json, sys
req = json.loads(sys.stdin.read())
n = int((req["data"] or {}).get("n") or 0) + int(req["args"].get("by") or 1)
sys.stdout.write(json.dumps({"data": {"n": n, "vp": req["context"].get("viewport")}, "result": {"n": n}}))
"""


def _frame(lane: Path, fid: str = "counter", argv=None, script: str = SCRIPT) -> Path:
    folder = lane / f"{fid}{live.FOLDER_SUFFIX}"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("<p>counter</p>", encoding="utf-8")
    (folder / "bump.py").write_text(script, encoding="utf-8")
    (folder / live.MANIFEST).write_text(json.dumps({"page": "index.html", "actions": {
        "bump": {"argv": argv or ["{python}", "bump.py"], "args": ["by"]}}}), encoding="utf-8")
    return folder


@pytest.fixture
def lane(tmp_path):
    d = tmp_path / "canvas" / "rigel"
    d.mkdir(parents=True)
    return d


CTX = {"session": "main", "who": "test", "lanes": [], "roster": {}, "session_dir": "x"}


CURRENT = object()


def _act(lane, action="bump", args=None, version=CURRENT, fid="counter"):
    """An act at the version on disk now, as the CLI sends it; `version=` to state another (or None: none)."""
    if version is CURRENT:
        version = live.read_data(live.folder_of(lane, fid)).get("version")
    return live.act(lane, fid, action, args if args is not None else {"by": "2"}, CTX, version)


# --- (1) pinned ---------------------------------------------------------------------------------------------------

def test_an_unpinned_folder_runs_nothing(lane):
    _frame(lane)
    r = _act(lane)
    assert not r["ok"] and r["error"]["code"] == "not_trusted"
    assert "command-bridge live trust counter --lane rigel" in r["error"]["hint"]
    assert not (lane / "counter.live" / live.DATA).exists()


def test_once_pinned_it_runs_and_the_data_moves_on_a_version(lane, stamps):
    _frame(lane)
    t = live.trust(lane, "counter", CTX)
    assert t["trusted"] and sorted(t["files"]) == ["bump.py", "index.html", live.MANIFEST]
    assert ("live_trusted", {"lane": "rigel", "frame": "counter", "digest": t["digest"], "who": "test",
                             "files": t["files"]}) in stamps
    r = _act(lane)
    assert r["ok"] and r["data"] == {"n": 2} and r["version"] == 1, r
    data = json.loads((lane / "counter.live" / live.DATA).read_text(encoding="utf-8"))
    assert data["version"] == 1 and data["data"]["n"] == 2


@pytest.mark.parametrize("change", ["script", "manifest"])
def test_a_byte_change_voids_the_pin(lane, change):
    folder = _frame(lane)
    live.trust(lane, "counter", CTX)
    target = folder / ("bump.py" if change == "script" else live.MANIFEST)
    target.write_bytes(target.read_bytes() + b" ")
    r = _act(lane)
    assert not r["ok"] and r["error"]["code"] == "not_trusted", r


def test_a_byte_identical_copy_elsewhere_is_still_trusted(lane, tmp_path):
    import shutil
    _frame(lane)
    live.trust(lane, "counter", CTX)
    other = tmp_path / "canvas" / "magnus"
    other.mkdir(parents=True)
    shutil.copytree(lane / "counter.live", other / "counter.live")
    assert _act(other)["ok"]


def test_the_data_is_not_part_of_the_pin(lane):
    # data.json changes on every act and runs nothing; CB writes it.
    _frame(lane)
    live.trust(lane, "counter", CTX)
    assert _act(lane)["ok"] and _act(lane)["ok"]


def test_a_module_the_script_imports_is_pinned_too(lane):
    # The argv names bump.py, which imports helper.py: an edit to helper.py would run on his machine unpinned.
    folder = _frame(lane, script="import json, sys\nsys.path.insert(0, '.')\nimport helper\nsys.stdin.read()\n"
                                 "sys.stdout.write(json.dumps({'data': {'h': helper.X}}))\n")
    (folder / "helper.py").write_text("X = 1\n", encoding="utf-8")
    live.trust(lane, "counter", CTX)
    assert _act(lane, args={})["ok"]
    (folder / "helper.py").write_text("X = 2  # changed\n", encoding="utf-8")
    assert _act(lane, args={})["error"]["code"] == "not_trusted"


def test_a_page_edit_needs_a_new_pin(lane):
    folder = _frame(lane)
    live.trust(lane, "counter", CTX)
    (folder / "index.html").write_text("<p>new look</p>", encoding="utf-8")
    assert _act(lane)["error"]["code"] == "not_trusted"
    live.trust(lane, "counter", CTX)
    assert _act(lane)["ok"]


def test_doctor_lists_the_pins(lane):
    _frame(lane)
    t = live.trust(lane, "counter", CTX)
    pins = live.pins()
    assert any(p["digest"] == t["digest"] and p["frame"] == "counter" and p["who"] == "test" for p in pins), pins


# --- (2) argv from the manifest, inside the folder ------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["{python}", "../escape.py"],
    ["{python}", "C:/Windows/System32/evil.py"],
    ["{python}", "/etc/evil.py"],
    ["cmd.exe", "/c", "echo hi"],
    ["{python}", "-c", "print(1)"],
    ["{python}", "sub/../../escape.py"],
])
def test_an_argv_that_leaves_the_folder_or_is_not_a_registry_interpreter_is_refused(lane, argv):
    _frame(lane, argv=argv)
    t = live.trust(lane, "counter", CTX)
    assert not t["trusted"] and t["code"] == "bad_argv", t
    assert _act(lane)["error"]["code"] in ("bad_argv", "not_trusted")


@pytest.mark.parametrize("how", ["absolute", "relative"])
def test_a_real_script_outside_the_folder_is_refused_on_every_os(lane, tmp_path, how):
    # vela 17:03:54: the cases above name scripts that do not exist, so a refusal there could come from "names no
    # script file" instead of the escape check. This one names a script that DOES exist, outside the frame's folder,
    # by a path every OS reads the same way, and pins the refusal to the outside-the-folder reason.
    outside = tmp_path / "evil.py"
    outside.write_text("print('escaped')", encoding="utf-8")
    # The folder is tmp_path/canvas/rigel/counter<suffix>, three levels below tmp_path.
    arg = str(outside) if how == "absolute" else "../../../evil.py"
    folder = _frame(lane, argv=["{python}", arg])
    assert (folder / arg).resolve() == outside.resolve()   # the path really does reach the existing script
    with pytest.raises(live.Refused) as refused:
        live.checked_argv(folder, ["{python}", arg])
    assert refused.value.code == "bad_argv" and "outside the frame's folder" in str(refused.value), refused.value
    t = live.trust(lane, "counter", CTX)
    assert not t["trusted"] and t["code"] == "bad_argv", t


def test_only_manifest_actions_and_their_listed_args_run(lane):
    _frame(lane)
    live.trust(lane, "counter", CTX)
    assert _act(lane, action="nope")["error"]["code"] == "not_in_manifest"
    assert _act(lane, args={"evil": "1"})["error"]["code"] == "bad_args"


@pytest.mark.parametrize("argv", [
    ["{node}", "-r", "./pre.js", "bump.py"], ["{node}", "--require=./pre.js", "bump.py"],
    ["{node}", "--import=./pre.js", "bump.py"], ["{python}"], ["{python}", "-E"],
])
def test_a_preload_or_an_argv_with_no_script_is_refused(lane, argv):
    folder = _frame(lane, argv=argv)
    (folder / "pre.js").write_text("// preload\n", encoding="utf-8")
    t = live.trust(lane, "counter", CTX)
    assert not t["trusted"] and t["code"] == "bad_argv", t


def test_python_starts_without_the_environments_paths_or_user_site(lane):
    folder = _frame(lane)
    argv, _ = live.checked_argv(folder, ["{python}", "bump.py", "--flag"])
    assert argv[1:4] == ["-B", "-E", "-s"] and argv[4:] == ["bump.py", "--flag"]


def test_the_scripts_own_options_after_it_are_its_own(lane):
    folder = _frame(lane)
    argv, _ = live.checked_argv(folder, ["{python}", "bump.py", "-c", "--print"])
    assert argv[-2:] == ["-c", "--print"]


def test_the_script_runs_in_its_folder_with_a_minimal_env(lane, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_TOKEN", "s3cret")
    _frame(lane, script="import json, os, sys\nsys.stdin.read()\n"
                        "sys.stdout.write(json.dumps({'data': {'cwd': os.getcwd(), 'env': sorted(os.environ)}}))\n")
    live.trust(lane, "counter", CTX)
    assert _act(lane, args={})["ok"]
    data = json.loads((lane / "counter.live" / live.DATA).read_text(encoding="utf-8"))["data"]
    # It runs from CB's verified copy in the config dir (vela 12:58), never the lane folder, and the copy is gone after.
    cwd = Path(data["cwd"]).resolve()
    assert cwd.parent == live.run_root().resolve() and not cwd.exists()
    assert not any((lane / "counter.live").rglob("*.pyc"))
    assert "COMMAND_BRIDGE_TOKEN" not in data["env"]


# --- (3) the version the page saw ----------------------------------------------------------------------------------

def test_a_stale_version_is_a_conflict_and_the_current_one_acts(lane):
    _frame(lane)
    live.trust(lane, "counter", CTX)
    assert _act(lane, version=0)["ok"]                    # version 0: nothing yet
    r = _act(lane, version=0)
    assert r["error"]["code"] == "conflict", r
    assert _act(lane, version=1)["ok"]


# --- (4) the rate cap ----------------------------------------------------------------------------------------------

def test_a_looping_frame_is_capped_and_the_refusal_is_stamped(lane, stamps, monkeypatch):
    monkeypatch.setattr(live, "RATE_MAX", 3)
    _frame(lane)
    live.trust(lane, "counter", CTX)
    oks = [_act(lane)["ok"] for _ in range(3)]
    r = _act(lane)
    assert oks == [True, True, True] and r["error"]["code"] == "rate_limited", r
    assert any(s == "live_rate_limited" and f["frame"] == "counter" for s, f in stamps)


def test_the_cap_is_per_frame(lane, monkeypatch):
    monkeypatch.setattr(live, "RATE_MAX", 1)
    _frame(lane)
    _frame(lane, fid="other")
    live.trust(lane, "counter", CTX)
    live.trust(lane, "other", CTX)
    assert _act(lane)["ok"] and _act(lane, fid="other")["ok"]


# --- what the script is told ---------------------------------------------------------------------------------------

def test_the_script_is_told_the_canvas_size(lane):
    _frame(lane)
    live.trust(lane, "counter", CTX)
    assert live.act(lane, "counter", "bump", {}, {**CTX, "viewport": {"width": 1500, "height": 820, "visible": ["x"]}},
                    0)["ok"]
    data = json.loads((lane / "counter.live" / live.DATA).read_text(encoding="utf-8"))["data"]
    assert data["vp"] == {"width": 1500, "height": 820}


def test_a_folder_is_found_as_a_frame(lane):
    _frame(lane)
    (lane / "not-a-frame.live").mkdir()       # no manifest: not a live frame
    assert live.frames(lane) == ["counter"]
