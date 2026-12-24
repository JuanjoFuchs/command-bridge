"""scripts/plants.py as a verdict tool: a base run first, red only from failed tests in the report, and every way a run
can go wrong named as itself (the verdict on bcc4fd9: a syntax break, no test selected, a bad flag and a red
with no plant all read red, and a timeout read green). Each case is a tiny project in tmp_path, run by real pytest.
"""
import importlib.util
import os
import sys

_spec = importlib.util.spec_from_file_location(
    "plants", os.path.join(os.path.dirname(__file__), "..", "scripts", "plants.py"))
assert _spec and _spec.loader
plants = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plants)

MODULE = "def guard(x):\n    return x > 0  # GUARD\n\n# uncommitted work\n"
TESTS = ("import time, pytest\nfrom m import guard\n\n"
         "def test_guard_holds():\n    assert guard(1) and not guard(-1)\n\n"
         "def test_something_else():\n    assert True\n")


def _project(tmp_path, module=MODULE, tests=TESTS):
    (tmp_path / "m.py").write_text(module, encoding="utf-8")
    (tmp_path / "test_m.py").write_text(tests, encoding="utf-8")
    return str(tmp_path)


def _pytest(*extra):
    return [sys.executable, "-m", "pytest", "test_m.py", "-q", "-p", "no:cacheprovider", *extra]


def _one(tmp_path, plant, command=None, timeout=60.0, **project):
    root = _project(tmp_path, **project)
    return plants.run([{"name": "p", "file": "m.py", **plant}], root, command or _pytest(), timeout)


def test_a_caught_plant_is_red_names_the_test_and_the_file_comes_back(tmp_path):
    res = _one(tmp_path, {"find": "x > 0", "replace": "x >= -5"})
    row = res["plants"][0]
    assert res["base"]["verdict"] == "green" and row["verdict"] == "red" and res["all_red"]
    assert [f.split("::")[-1] for f in row["failed"]] == ["test_guard_holds"]
    assert (tmp_path / "m.py").read_text(encoding="utf-8") == MODULE


def test_a_plant_is_never_read_from_a_stale_pyc(tmp_path, monkeypatch):
    """Claude cloud VM: plants of `x > 0` -> `x < 0` read GREEN, flakily, because Python checks a cached .pyc
    only by the source's whole-second mtime and its size. The plant keeps the size, and written in the same second as
    the base run's compile, the base's bytecode ran in its place. Forced here: a .pyc of the original sits in
    __pycache__, and the plant gets the original's exact mtime back, so only a runner that never reads the old
    bytecode sees the plant."""
    import py_compile
    root = _project(tmp_path)
    m = tmp_path / "m.py"
    py_compile.compile(str(m), cfile=None, doraise=True)       # the original's bytecode, in __pycache__ beside it
    stamp = os.stat(m).st_mtime_ns
    real_run = plants._run_tree

    def run_with_the_old_mtime(cmd, **kw):
        os.utime(m, ns=(stamp, stamp))                         # planted or not, the file claims the original's mtime
        return real_run(cmd, **kw)

    monkeypatch.setattr(plants, "_run_tree", run_with_the_old_mtime)
    res = plants.run([{"name": "p", "file": "m.py", "find": "x > 0", "replace": "x < 0"}], root, _pytest(), 60.0)
    assert res["base"]["verdict"] == "green"
    assert res["plants"][0]["verdict"] == "red", res["plants"][0]


def test_dropping_bytecode_takes_every_cache_of_that_file_and_no_other(tmp_path):
    """Each interpreter's .pyc and pytest's rewritten copy of a test file go; a neighbour's stays."""
    import importlib.util
    m = tmp_path / "m.py"
    m.write_text(MODULE, encoding="utf-8")
    folder = os.path.dirname(importlib.util.cache_from_source(str(m)))
    os.makedirs(folder, exist_ok=True)
    mine = ["m.cpython-311.pyc", "m.cpython-313.pyc", "m.cpython-311-pytest-9.1.1.pyc"]
    for name in [*mine, "mm.cpython-311.pyc", "m_other.cpython-311.pyc"]:
        open(os.path.join(folder, name), "wb").close()
    gone = plants.drop_bytecode(str(m))
    assert sorted(os.path.basename(p) for p in gone) == sorted(mine)
    assert sorted(os.listdir(folder)) == ["m_other.cpython-311.pyc", "mm.cpython-311.pyc"]


def test_a_plant_no_test_catches_is_green(tmp_path):
    row = _one(tmp_path, {"find": "# GUARD", "replace": "# GUARD!"})["plants"][0]
    assert row["verdict"] == "green"


def test_a_syntax_break_is_a_collection_error_never_red(tmp_path):
    row = _one(tmp_path, {"find": "return x > 0", "replace": "return x >>> 0"})["plants"][0]
    assert row["verdict"] == "collection_error"
    assert (tmp_path / "m.py").read_text(encoding="utf-8") == MODULE


def test_a_setup_error_with_no_failure_is_a_test_error(tmp_path):
    tests = ("import pytest\nfrom m import guard\n\n@pytest.fixture\ndef ready():\n    assert guard(1), 'setup'\n\n"
             "def test_uses_it(ready):\n    pass\n")
    row = _one(tmp_path, {"find": "x > 0", "replace": "x < 0"}, tests=tests)["plants"][0]
    assert row["verdict"] == "test_error"


def test_a_plant_that_hangs_is_a_timeout_and_the_file_comes_back(tmp_path):
    module = "import time\n\ndef guard(x):\n    return x > 0  # GUARD\n"
    row = _one(tmp_path, {"find": "return x > 0", "replace": "time.sleep(30); return x > 0"}, timeout=8.0,
               module=module)["plants"][0]
    assert row["verdict"] == "timeout"
    assert (tmp_path / "m.py").read_text(encoding="utf-8") == module


def _running(pid: int) -> bool:
    import psutil
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _wait_gone(pid: int, s: float = 10.0) -> bool:
    import time
    end = time.monotonic() + s
    while time.monotonic() < end:
        if not _running(pid):
            return True
        time.sleep(0.2)
    return False


# A FAULT THAT TIMES OUT TAKES THE TEST'S OWN PROGRAMS WITH IT: a fault in a model check hung, the runner waited its timeout,
# then stopped only the test, and the program under it (Java there; a sleeping Python here) kept its threads until it was
# stopped by hand. The planted guard starts a child that writes its pid and sleeps, then hangs past the timeout
def test_a_plant_that_times_out_stops_the_programs_its_test_started(tmp_path):
    pidfile = tmp_path / "child.pid"
    # (written into the planted source with forward slashes: inside its plain string literal a backslash is an escape,
    # and "\t" in a Windows temp path became a tab, so the child wrote nowhere)
    fwd = pidfile.as_posix()
    module = "import subprocess, sys, time\n\ndef guard(x):\n    return x > 0  # GUARD\n"
    # (the hang starts only once the child has written its pid, so a slow start can't end the test before there is a child)
    hang = (f"subprocess.Popen([sys.executable, '-c', 'import os, time, pathlib; pathlib.Path(\"{fwd}\").write_text(str(os.getpid())); "
            f"time.sleep(120)']); [time.sleep(0.1) for _ in range(300) if not __import__('os').path.exists('{fwd}')]; "
            "time.sleep(60); return x > 0")
    row = _one(tmp_path, {"find": "return x > 0", "replace": hang}, timeout=40.0, module=module)["plants"][0]
    assert row["verdict"] == "timeout"
    pid = int(pidfile.read_text())
    assert _wait_gone(pid), "the program the timed-out test started is still running"


def test_a_check_that_ends_leaves_nothing_it_started_running(tmp_path):
    pidfile = tmp_path / "left.pid"
    script = tmp_path / "check.py"
    script.write_text("import subprocess, sys, time, pathlib\n"
                      f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                      f"pathlib.Path(r'{pidfile}').write_text(str(c.pid))\n"
                      "print('FAIL left one behind'); sys.exit(1)\n", encoding="utf-8")
    res = plants.run_exit_code([sys.executable, str(script)], str(tmp_path), 30.0, r"^FAIL")
    assert res["verdict"] == "red"
    assert _wait_gone(int(pidfile.read_text())), "a program the check started outlived the check"


def test_nothing_is_planted_unless_the_base_run_is_green(tmp_path):
    red = _one(tmp_path, {"find": "x > 0", "replace": "x < 0"}, module=MODULE.replace("x > 0", "x < 0"))
    assert red["refused"] == "base_not_green" and red["base"]["verdict"] == "red" and red["plants"] == []
    none = _one(tmp_path, {"find": "x > 0", "replace": "x < 0"}, command=_pytest("-k", "no_such_test"))
    assert none["refused"] == "base_not_green" and none["base"]["verdict"] == "no_tests"
    bad = _one(tmp_path, {"find": "x > 0", "replace": "x < 0"}, command=_pytest("--no-such-flag"))
    assert bad["refused"] == "base_not_green" and bad["base"]["verdict"] == "usage_error"
    assert (tmp_path / "m.py").read_text(encoding="utf-8") == MODULE   # nothing was ever planted


def test_an_all_skipped_base_is_refused_never_green(tmp_path):
    """mizar: an all-skipped run exits 0 and read green, so a base with nothing run let every plant's verdict
    stand on no evidence. Green needs a test that ran and passed."""
    tests = TESTS.replace("def test_", "@pytest.mark.skip('off')\ndef test_")
    res = _one(tmp_path, {"find": "x > 0", "replace": "x < 0"}, tests=tests)
    assert res["refused"] == "base_not_green" and res["base"]["verdict"] == "all_skipped", res["base"]
    assert res["base"]["skipped"] == 2 and res["base"]["passed"] == 0 and res["plants"] == []
    assert (tmp_path / "m.py").read_text(encoding="utf-8") == MODULE   # nothing was ever planted


def test_a_plant_that_makes_every_test_skip_is_not_green(tmp_path):
    # The plant makes guard() skip the test calling it, and both tests call it: everything collected, nothing ran, so
    # it neither caught nor missed anything. (A module-level skip at import collects nothing, pytest's exit 5, which
    # is `no_tests`, not this.)
    tests = ("import pytest\nfrom m import guard\n\n"
             "def test_guard_holds():\n    assert guard(1) and not guard(-1)\n\n"
             "def test_guard_again():\n    assert guard(2)\n")
    row = _one(tmp_path, {"find": "return x > 0  # GUARD", "replace": "import pytest; pytest.skip('planted')  # GUARD"},
               tests=tests)["plants"][0]
    assert row["verdict"] == "all_skipped" and row["skipped"] == 2 and row["passed"] == 0, row


def test_a_base_with_some_skipped_and_one_passing_is_green(tmp_path):
    tests = TESTS.replace("def test_something_else", "@pytest.mark.skip('off')\ndef test_something_else")
    res = _one(tmp_path, {"find": "x > 0", "replace": "x < 0"}, tests=tests)
    assert res["base"]["verdict"] == "green" and res["base"]["passed"] == 1 and res["base"]["skipped"] == 1
    assert res["plants"][0]["verdict"] == "red"


def test_a_find_that_misses_or_repeats_is_not_applied(tmp_path):
    root = _project(tmp_path, module=MODULE + "a = 1\na = 1\n")
    rows = plants.run([{"name": "twice", "file": "m.py", "find": "a = 1", "replace": "a = 2"},
                       {"name": "absent", "file": "m.py", "find": "nope", "replace": ""}], root, _pytest(),
                      60.0)["plants"]
    assert [r["verdict"] for r in rows] == ["not_applied", "not_applied"]


def test_a_multi_line_plant_applies_to_a_crlf_file_and_its_bytes_come_back(tmp_path):
    """A Windows checkout's files end their lines CRLF; the lists are written with \\n (found on server.py)."""
    root = _project(tmp_path)
    src = MODULE.replace("\n", "\r\n").encode("utf-8")
    (tmp_path / "m.py").write_bytes(src)
    row = plants.run([{"name": "two lines", "file": "m.py", "find": "def guard(x):\n    return x > 0",
                       "replace": "def guard(x):\n    return True"}], root, _pytest(), 60.0)["plants"][0]
    assert row["verdict"] == "red"
    assert (tmp_path / "m.py").read_bytes() == src


def test_a_file_a_killed_run_left_planted_is_put_back_before_anything_runs(tmp_path):
    """stopping a self-plant run mid-plant skipped its `finally` and left scripts/plants.py planted."""
    root = _project(tmp_path)
    (tmp_path / "m.py").write_text(MODULE.replace("x > 0", "x < 0"), encoding="utf-8")        # left planted
    (tmp_path / ("m.py" + plants.SIDECAR)).write_text(MODULE, encoding="utf-8")              # its way back
    res = plants.run([{"name": "p", "file": "m.py", "find": "x > 0", "replace": "x >= -5"}], root, _pytest(), 60.0)
    assert res["recovered"] == ["m.py"] and res["base"]["verdict"] == "green"
    assert res["plants"][0]["verdict"] == "red"
    assert (tmp_path / "m.py").read_text(encoding="utf-8") == MODULE
    assert not (tmp_path / ("m.py" + plants.SIDECAR)).exists()


def _children(pid: int) -> list[int]:
    """Every DESCENDANT of `pid` whose command line runs pytest (Windows; [] elsewhere, where the check is skipped).
    Descendants, not children: a venv's python.exe is a launcher, and its direct child (the real interpreter) dies
    with it, while the pytest it started lives on as a grandchild. Watching direct children let a plain proc.kill()
    pass (plant S6 green twice; a probe showed the launcher's grandchildren alive after the kill)."""
    if os.name != "nt":
        return []
    import subprocess
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId) $($_.ParentProcessId) "
                          # the runner's own line holds "-m pytest" after its "--": not it, only the run it started
                          "$(if ($_.CommandLine -match 'pytest' -and $_.CommandLine -notmatch 'plants\\.py') { 1 } "
                          "else { 0 })\" }"],
                         capture_output=True, text=True, timeout=60).stdout
    rows = [tuple(int(x) for x in line.split()) for line in out.splitlines() if len(line.split()) == 3]
    kids: dict[int, list[tuple[int, int]]] = {}
    for p, parent, is_pytest in rows:
        kids.setdefault(parent, []).append((p, is_pytest))
    found, frontier = [], [pid]
    while frontier:
        nxt = []
        for f in frontier:
            for p, is_pytest in kids.get(f, []):
                nxt.append(p)
                if is_pytest:
                    found.append(p)
        frontier = nxt
    return found


def _alive(pid: int) -> bool:
    import subprocess
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"], capture_output=True,
                         text=True, timeout=30).stdout
    return f'"{pid}"' in out


def test_a_run_stopped_mid_list_has_already_given_the_verdicts_before_it(tmp_path):
    """a run stopped for a hold at plant 4 lost the base and plants 1 to 3, because the verdict printed
    only at the end. Each now lands on stderr as it comes: stop the runner while plant 2 hangs, plant 1 is there."""
    import json
    import subprocess
    import time
    module = "import time\n\ndef guard(x):\n    return x > 0  # GUARD\n"
    root = _project(tmp_path, module=module)
    (tmp_path / "p.json").write_text(json.dumps([
        {"name": "caught", "file": "m.py", "find": "x > 0", "replace": "x < 0"},
        {"name": "hangs", "file": "m.py", "find": "return x > 0", "replace": "time.sleep(60); return x > 0"}]),
        encoding="utf-8")
    script = os.path.join(os.path.dirname(__file__), "..", "scripts", "plants.py")
    proc = subprocess.Popen([sys.executable, script, str(tmp_path / "p.json"), "--root", root, "--", *_pytest()],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lines, deadline = [], time.monotonic() + 60
    try:
        assert proc.stderr is not None
        while time.monotonic() < deadline and len(lines) < 2:
            line = proc.stderr.readline()
            if not line:
                break
            lines.append(json.loads(line))
    finally:
        # Mid-plant 2, as a hold stops it: no summary is ever printed. The whole TREE: on Windows proc.kill() leaves
        # the pytest child sleeping 60 s in the planted import (the pre-read of d9fb330).
        children, seen_by = [], time.monotonic() + 15
        while os.name == "nt" and not children and time.monotonic() < seen_by:
            children = _children(proc.pid)  # plant 2's pytest, asleep in the planted import (it spawns just after
            if not children:                # plant 1's line, so wait for it rather than race it)
                time.sleep(0.2)
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.kill()
        proc.communicate()
    if os.name == "nt":
        assert children, "no pytest child seen under the runner: the hang plant never started, so nothing was shown"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(_alive(c) for c in children):
            time.sleep(0.2)
        assert not [c for c in children if _alive(c)], children   # the stop left no straggler holding the plant
    assert [(r["progress"], r["verdict"]) for r in lines] == [("base", "green"), ("caught", "red")], lines
    assert lines[1]["failed"] == 1
    plants.recover([{"file": "m.py"}], root)   # the killed run's planted file, for tmp_path's sake


def _gone(pids: list[int], within_s: float) -> list[int]:
    """The pids of `pids` still alive after waiting up to `within_s`."""
    import time
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.2)
    return [p for p in pids if _alive(p)]


def test_a_timed_out_plant_leaves_no_test_process_behind(tmp_path):
    """A timeout used to kill only the process the runner started, and from a venv that is a launcher: the real
    interpreter running pytest lived on, asleep in the planted import, after its verdict was already given."""
    if os.name != "nt":
        return
    module = "import time\n\ndef guard(x):\n    return x > 0  # GUARD\n"
    before = set(_children(os.getpid()))
    row = _one(tmp_path, {"find": "return x > 0", "replace": "time.sleep(60); return x > 0"}, timeout=8.0,
               module=module)["plants"][0]
    assert row["verdict"] == "timeout"
    left = [p for p in _children(os.getpid()) if p not in before]
    assert not _gone(left, 10), left


def test_a_hard_stop_of_the_runner_leaves_no_test_process_behind(tmp_path):
    """Stopped from outside (a hold, a harness stop), the runner is ended with no chance to run a `finally`; its pytest
    must end with it."""
    if os.name != "nt":
        return
    import json
    import subprocess
    import time
    module = "import time\n\ndef guard(x):\n    return x > 0  # GUARD\n"
    root = _project(tmp_path, module=module)
    (tmp_path / "p.json").write_text(json.dumps([
        {"name": "hangs", "file": "m.py", "find": "return x > 0", "replace": "time.sleep(60); return x > 0"}]),
        encoding="utf-8")
    script = os.path.join(os.path.dirname(__file__), "..", "scripts", "plants.py")
    # The runner on the BASE interpreter, not a venv's python.exe: that one is a launcher whose own job ends its whole
    # tree when it is killed, so killing it proved nothing about the runner. Here only the runner's own job can end the pytest it started.
    runner = getattr(sys, "_base_executable", None) or sys.executable
    proc = subprocess.Popen([runner, script, str(tmp_path / "p.json"), "--root", root, "--", *_pytest()],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    children = []
    try:
        assert proc.stderr is not None
        assert json.loads(proc.stderr.readline())["progress"] == "base"      # the base is done; the hang plant is next
        deadline = time.monotonic() + 20
        while not children and time.monotonic() < deadline:
            children = _children(proc.pid)
            time.sleep(0.2)
        assert children, "no pytest seen under the runner"
        proc.kill()                                  # the runner alone, as a stop from outside ends it
        proc.communicate()
        assert not _gone(children, 10), children
    finally:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        for c in children:
            subprocess.run(["taskkill", "/PID", str(c), "/T", "/F"], capture_output=True)
        plants.recover([{"file": "m.py"}], root)


def test_start_picks_a_stopped_run_back_up_after_the_base(tmp_path):
    root = _project(tmp_path)
    seen = []
    res = plants.run([{"name": "first", "file": "m.py", "find": "x > 0", "replace": "x < 0"},
                      {"name": "second", "file": "m.py", "find": "x > 0", "replace": "x >= -5"}], root, _pytest(),
                     60.0, start=2, report=lambda what, r: seen.append(what))
    assert [r["name"] for r in res["plants"]] == ["second"] and res["base"]["verdict"] == "green"
    assert seen == ["base", "second"] and res["start"] == 2
    # Partial: it went all red, but over plant 2 only, so it is never a full pass.
    assert res["all_red"] and res["partial"] and res["skipped"] == ["first"] and not res["full_pass"]


def test_a_plant_file_outside_the_root_is_refused_and_nothing_is_touched(tmp_path):
    # procyon: a list naming absolute paths into another agent's worktree, run against a copy, planted THAT
    # worktree while the copy's tests ran, and every plant read green. Refused before the base run, nothing written.
    root = tmp_path / "copy"
    root.mkdir()
    _project(root)
    theirs = tmp_path / "their-worktree"
    theirs.mkdir()
    (theirs / "m.py").write_text(MODULE, encoding="utf-8")
    ran = []
    # (on Windows a path on another drive too, which os.path.commonpath refuses with its own error)
    other_drive = (["Q:/elsewhere/m.py" if str(tmp_path)[:1].upper() != "Q" else "R:/elsewhere/m.py"]
                   if os.name == "nt" else [])
    for bad in (str(theirs / "m.py"), "../their-worktree/m.py", *other_drive):
        try:
            plants.run([{"name": "p", "file": bad, "find": "x > 0", "replace": "x < 0"}], str(root), _pytest(), 60.0,
                       report=lambda *a: ran.append(a))
        except ValueError as exc:
            assert "outside --root" in str(exc)
        else:
            raise AssertionError(f"{bad} ran")
    assert ran == [], "not even the base ran"
    assert (theirs / "m.py").read_text(encoding="utf-8") == MODULE
    assert not list(theirs.glob("*.plants-orig")), "no sidecar written there either"
    # (and a relative path inside the root still runs)
    assert plants.run([{"name": "p", "file": "m.py", "find": "x > 0", "replace": "x < 0"}], str(root), _pytest(),
                      60.0)["all_red"]


def test_a_start_outside_the_list_is_refused_never_sliced(tmp_path):
    # mizar: start 0 sliced plants[-1:] and ran only the LAST plant, so a slipped guard read green.
    root = _project(tmp_path)
    two = [{"name": "first", "file": "m.py", "find": "x > 0", "replace": "x < 0"},
           {"name": "last", "file": "m.py", "find": "x > 0", "replace": "x >= -5"}]
    for bad in (0, -1, 3):
        try:
            plants.run(two, root, _pytest(), 60.0, start=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"start {bad} ran")
    one = str(_write_one(tmp_path))
    for bad in ("0", "2"):
        assert plants.main([one, "--root", root, "--start", bad, "--", *_pytest()]) == 2


def test_a_resumed_run_that_went_all_red_still_does_not_exit_as_a_pass(tmp_path):
    root = _project(tmp_path)
    p = tmp_path / "two.json"
    p.write_text('[{"name": "a", "file": "m.py", "find": "x > 0", "replace": "x < 0"},'
                 ' {"name": "b", "file": "m.py", "find": "x > 0", "replace": "x >= -5"}]', encoding="utf-8")
    assert plants.main([str(p), "--root", root, "--", *_pytest()]) == 0                  # the full list
    assert plants.main([str(p), "--root", root, "--start", "2", "--", *_pytest()]) == 1   # plant b alone


def _write_one(tmp_path):
    p = tmp_path / "one.json"
    p.write_text('[{"name": "p", "file": "m.py", "find": "x > 0", "replace": "x < 0"}]', encoding="utf-8")
    return p


def test_exit_says_whether_every_plant_went_red_and_only_pytest_is_run(tmp_path):
    root = _project(tmp_path)
    (tmp_path / "p.json").write_text('[{"name": "p", "file": "m.py", "find": "x > 0", "replace": "x < 0"}]',
                                     encoding="utf-8")
    assert plants.main([str(tmp_path / "p.json"), "--root", root, "--", *_pytest()]) == 0
    assert plants.main([str(tmp_path / "p.json"), "--root", root, "--", sys.executable, "-c", "pass"]) == 2
    assert plants.main([str(tmp_path / "p.json")]) == 2


# ---- vitest (procyon; vela: "Yes to plants.py --runner vitest"). TNI's tests are vitest, so their
# plants went by hand. The reports below are the shapes vitest 5 wrote in a probe on a TNI checkout that day: a pass,
# a failure, and a test FILE that never loaded (a missing module), which vitest writes as a failure on a case named
# after the file.

VT_PASS = ('<testsuites tests="1" failures="0"><testsuite name="tests/a.test.ts" tests="1" failures="0" skipped="0">'
           '<testcase classname="tests/a.test.ts" name="ok"></testcase></testsuite></testsuites>')
VT_RED = ('<testsuites tests="2" failures="1"><testsuite name="tests/a.test.ts" tests="2" failures="1" skipped="0">'
          '<testcase classname="tests/a.test.ts" name="bad"><failure message="expected 1 to be 2" type="AssertionError">'
          '</failure></testcase><testcase classname="tests/a.test.ts" name="ok"></testcase></testsuite></testsuites>')
VT_NOLOAD = ('<testsuites tests="1" failures="1"><testsuite name="tests/a.test.ts" tests="1" failures="1" skipped="0">'
             '<testcase classname="tests/a.test.ts" name="tests/a.test.ts"><failure message="Cannot find module '
             '&apos;../src/m&apos;" type="Error"></failure></testcase></testsuite></testsuites>')
VT_SKIP = ('<testsuites tests="1" failures="0"><testsuite name="tests/a.test.ts" tests="1" failures="0" skipped="1">'
           '<testcase classname="tests/a.test.ts" name="s"><skipped/></testcase></testsuite></testsuites>')
VITEST = ["npx", "vitest", "run", "tests/a.test.ts"]


def _fake_vitest(monkeypatch, reports, codes):
    """The runner's one way to start a run (`_run_tree`), stood in for: writes the next report where --outputFile says,
    and records each argv."""
    import types
    calls = []
    it_r, it_c = iter(reports), iter(codes)

    def run(argv, **kw):
        calls.append((list(argv), kw))
        out = next(a for a in argv if a.startswith("--outputFile="))[len("--outputFile="):]
        rep = next(it_r)
        if rep is not None:
            with open(out, "w", encoding="utf-8") as f:
                f.write(rep)
        return types.SimpleNamespace(returncode=next(it_c), stdout="", stderr="")
    monkeypatch.setattr(plants, "_run_tree", run)
    return calls


def test_the_runner_is_read_from_the_command():
    assert plants.runner_of([sys.executable, "-m", "pytest", "t.py"]) == "pytest"
    assert plants.runner_of(["pytest", "t.py"]) == "pytest"
    assert plants.runner_of(VITEST) == "vitest"
    assert plants.runner_of(["node_modules/.bin/vitest.cmd", "run"]) == "vitest"
    assert plants.runner_of([sys.executable, "-c", "pass"]) is None
    assert plants.runner_of(["npx", "jest"]) is None
    assert plants.report_args("vitest", "r.xml") == ["--reporter=junit", "--outputFile=r.xml"]
    assert plants.report_args("pytest", "r.xml") == ["--junitxml=r.xml"]


def test_a_vitest_run_asks_for_its_junit_report_and_reads_red_green_and_skipped(monkeypatch, tmp_path):
    calls = _fake_vitest(monkeypatch, [VT_RED, VT_PASS, VT_SKIP], [1, 0, 0])
    red = plants.run_tests(VITEST, str(tmp_path), 60)
    assert red["verdict"] == "red" and red["failed"] == ["tests/a.test.ts::bad"]
    assert calls[0][0][:4] == VITEST and "--reporter=junit" in calls[0][0]
    assert plants.run_tests(VITEST, str(tmp_path), 60)["verdict"] == "green"
    assert plants.run_tests(VITEST, str(tmp_path), 60)["verdict"] == "all_skipped"


def test_a_vitest_file_that_never_loaded_is_a_collection_error_never_red(monkeypatch, tmp_path):
    """A plant that breaks a source file's syntax or an import makes the test file fail to load. vitest writes that as
    a failure, and reading it as red would call a broken file a caught fault."""
    _fake_vitest(monkeypatch, [VT_NOLOAD], [1])
    res = plants.run_tests(VITEST, str(tmp_path), 60)
    assert res["verdict"] == "collection_error" and res["failed"] == []


def test_vitest_exit_codes_are_not_read_as_pytest_s(monkeypatch, tmp_path):
    """pytest's 4 and 5 (usage, no tests) mean nothing to vitest, which exits 1 for a failure."""
    _fake_vitest(monkeypatch, [VT_RED, None], [4, 1])
    assert plants.run_tests(VITEST, str(tmp_path), 60)["verdict"] == "red"
    assert plants.run_tests(VITEST, str(tmp_path), 60)["verdict"] == "no_report"


def test_a_vitest_plant_list_runs_end_to_end_and_puts_the_file_back(monkeypatch, tmp_path):
    (tmp_path / "src.ts").write_text("export const ok = (x: number) => x > 0; // GUARD\n", encoding="utf-8")
    before = (tmp_path / "src.ts").read_bytes()
    seen = []
    import types

    def run(argv, **kw):
        seen.append((tmp_path / "src.ts").read_text(encoding="utf-8"))
        out = next(a for a in argv if a.startswith("--outputFile="))[len("--outputFile="):]
        planted = "x < 0" in seen[-1]
        with open(out, "w", encoding="utf-8") as f:
            f.write(VT_RED if planted else VT_PASS)
        return types.SimpleNamespace(returncode=1 if planted else 0, stdout="", stderr="")
    monkeypatch.setattr(plants, "_run_tree", run)
    res = plants.run([{"name": "flip", "file": "src.ts", "find": "x > 0", "replace": "x < 0"}], str(tmp_path),
                     VITEST, 60, report=lambda *a: None)
    assert res["base"]["verdict"] == "green" and res["plants"][0]["verdict"] == "red" and res["full_pass"] is True
    assert "x < 0" in seen[1] and (tmp_path / "src.ts").read_bytes() == before


def test_main_takes_a_vitest_command(monkeypatch, tmp_path):
    (tmp_path / "src.ts").write_text("x > 0\n", encoding="utf-8")
    (tmp_path / "p.json").write_text('[{"name": "p", "file": "src.ts", "find": "x > 0", "replace": "x < 0"}]',
                                     encoding="utf-8")
    _fake_vitest(monkeypatch, [VT_PASS, VT_RED], [0, 1])
    assert plants.main([str(tmp_path / "p.json"), "--root", str(tmp_path), "--", *VITEST]) == 0


# --- any command, by its exit code (--exit-code): a check that isn't pytest or vitest, such as a browser script

CHECK = ("import sys\nfrom m import guard\n"
         "ok = guard(1) and not guard(-1)\n"
         "print(('PASS' if ok else 'FAIL') + '  guard holds')\n"
         "sys.exit(0 if ok else 1)\n")


BUILD = f'"{sys.executable}" -c "import shutil, m; shutil.copy(\'m.py\', \'out.txt\')"'   # loads m, writes out.txt


def _by_exit(tmp_path, plant, setup=None, fail_pattern="^FAIL", check=CHECK, built=("out.txt",), timeout=60.0,
             rebuild=True):
    root = _project(tmp_path)
    (tmp_path / "check.py").write_text(check, encoding="utf-8")
    def by_exit(command, r, t):
        return plants.run_exit_code(command, r, t, fail_pattern, setup=setup, built=list(built))
    finish = (lambda: plants.run_setup(setup, root, timeout, list(built))) if setup and rebuild else None
    return plants.run([{"name": "p", "file": "m.py", **plant}], root, [sys.executable, "check.py"], timeout,
                      report=lambda *_: None, check=by_exit, finish=finish)


def test_any_command_a_caught_plant_is_red_on_its_own_failure_line_and_the_file_comes_back(tmp_path):
    res = _by_exit(tmp_path, {"find": "x > 0", "replace": "x >= -5"})
    row = res["plants"][0]
    assert res["base"]["verdict"] == "green" and row["verdict"] == "red" and res["full_pass"]
    assert row["failed"] == ["FAIL  guard holds"]
    assert (tmp_path / "m.py").read_text(encoding="utf-8") == MODULE


def test_any_command_a_plant_that_breaks_the_setup_is_setup_failed_never_red(tmp_path):
    res = _by_exit(tmp_path, {"find": "return x > 0", "replace": "return x >"}, setup=BUILD)
    assert res["base"]["verdict"] == "green" and res["plants"][0]["verdict"] == "setup_failed"
    assert not res["full_pass"]


def test_with_a_setup_the_build_is_made_again_after_the_last_restore_and_must_match_the_base(tmp_path):
    res = _by_exit(tmp_path, {"find": "x > 0", "replace": "x >= -5"}, setup=BUILD)
    assert res["plants"][0]["verdict"] == "red"
    assert res["rebuilt"]["ok"] and res["rebuilt"]["matches_base"] and res["full_pass"]
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == MODULE, "the built file is the restored source's"


def test_without_the_rebuild_the_last_plants_build_would_stay(tmp_path):
    _by_exit(tmp_path, {"find": "x > 0", "replace": "x >= -5"}, setup=BUILD, rebuild=False)
    assert "x >= -5" in (tmp_path / "out.txt").read_text(encoding="utf-8"), "why the rebuild is needed"


def test_a_plant_the_setup_never_built_is_build_unchanged_never_green(tmp_path):
    # (the check reads m.py itself, so the plant is seen; the setup only writes a constant: what it builds never moved)
    stale = f'"{sys.executable}" -c "open(\'out.txt\', \'w\').write(\'same\')"'
    row = _by_exit(tmp_path, {"find": "x > 0", "replace": "x >= -5"}, setup=stale)["plants"][0]
    assert row["verdict"] == "build_unchanged"


def test_the_setup_and_the_check_share_one_timeout(tmp_path):
    slow = f'"{sys.executable}" -c "import time, shutil; time.sleep(2); shutil.copy(\'m.py\', \'out.txt\')"'
    check = "import time\ntime.sleep(2)\n" + CHECK
    res = _by_exit(tmp_path, {"find": "x > 0", "replace": "x >= -5"}, setup=slow, check=check, timeout=3.0)
    assert res["base"]["verdict"] == "timeout", "2 s of build and 2 s of check don't fit in 3 s"


def test_any_command_a_crash_with_none_of_the_checks_failure_lines_is_failed_unmatched(tmp_path):
    res = _by_exit(tmp_path, {"find": "x > 0", "replace": "x > undefined_name"})
    assert res["plants"][0]["verdict"] == "failed_unmatched" and not res["full_pass"]


def test_a_plant_can_take_more_edits_to_its_file_each_found_once(tmp_path):
    two = {"find": "x > 0", "replace": "x > LIMIT", "also": [{"find": "# uncommitted work", "replace": "LIMIT = -5"}]}
    assert _by_exit(tmp_path, two)["plants"][0]["verdict"] == "red"
    missing = {**two, "also": [{"find": "not in the file", "replace": ""}]}
    row = _by_exit(tmp_path, missing)["plants"][0]
    assert row["verdict"] == "not_applied" and "also[0]" in row["why"]


def test_a_command_that_isnt_pytest_or_vitest_needs_exit_code_asked_for(tmp_path, capsys):
    (tmp_path / "p.json").write_text("[]", encoding="utf-8")
    assert plants.main([str(tmp_path / "p.json"), "--", sys.executable, "check.py"]) == 2
    assert '"not_pytest"' in capsys.readouterr().out
    assert plants.main([str(tmp_path / "p.json"), "--setup", "x", "--", sys.executable, "-m", "pytest"]) == 2
    assert '"needs_exit_code"' in capsys.readouterr().out
    assert plants.main([str(tmp_path / "p.json"), "--exit-code", "--", sys.executable, "check.py"]) == 2
    assert '"needs_fail_pattern"' in capsys.readouterr().out
    assert plants.main([str(tmp_path / "p.json"), "--exit-code", "--fail-pattern", "^FAIL", "--setup", "x", "--",
                        sys.executable, "check.py"]) == 2
    assert '"needs_built"' in capsys.readouterr().out


def test_a_rebuild_that_differs_from_the_base_build_is_no_pass(tmp_path):
    # (a build that differs every time: the restored source's build can't be shown to be the base's)
    drift = f'"{sys.executable}" -c "import time, m; open(\'out.txt\', \'w\').write(str(time.time_ns()))"'
    res = _by_exit(tmp_path, {"find": "x > 0", "replace": "x >= -5"}, setup=drift)
    assert res["all_red"] and not res["rebuilt"]["matches_base"] and not res["full_pass"]
