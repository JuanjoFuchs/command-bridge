"""Every git process the server starts is counted, by subcommand and over the last minute, and status shows it.

The dirty-dot poll's fix (a pathspec and a floor) could only be argued: nothing read the rate of git processes. Now
`gitruns.run` counts each one and `status` carries `git_calls`. Made-up repos in tmp_path only.
"""
import subprocess

import pytest

from command_bridge import fleet, gitruns, own_lines, server


@pytest.fixture(autouse=True)
def fresh():
    gitruns.reset()
    yield
    gitruns.reset()


def test_the_subcommand_is_the_word_after_git_and_its_flags():
    assert gitruns.subcommand(["git", "-C", "d", "status", "--porcelain"]) == "status"
    assert gitruns.subcommand(["git", "-c", "core.x=1", "-C", "d", "diff", "HEAD"]) == "diff"
    assert gitruns.subcommand(["git", "rev-parse"]) == "rev-parse"
    assert gitruns.subcommand(["git"]) == "(none)"


def test_per_min_counts_only_the_last_minute():
    gitruns.reset(now=1000.0)
    for t in (1000.0, 1010.0, 1050.0, 1065.0):
        gitruns.note(["git", "-C", "d", "status"], now=t)
    snap = gitruns.snapshot(now=1069.0)
    assert snap["counts"] == {"status": 4} and snap["per_min"] == 3 and snap["since"] == 1000.0


def test_a_git_that_fails_to_start_is_still_counted(monkeypatch):
    def boom(*a, **k):
        raise OSError("no git")
    monkeypatch.setattr(subprocess, "Popen", boom)      # (where a start fails: run starts git through Popen)
    with pytest.raises(OSError):
        gitruns.run(["git", "-C", "d", "ls-files"])
    assert gitruns.snapshot()["counts"] == {"ls-files": 1}


def _repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
                   check=True)
    return tmp_path


def test_every_call_site_counts(tmp_path):
    """A status or a diff lists the repository's filters first, and that git is counted too."""
    repo = _repo(tmp_path)
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    gitruns.reset()
    assert fleet._repo_dirty(str(repo), frozenset({str(repo / "a.txt")}))      # the dirty-dot poll
    assert gitruns.snapshot()["counts"] == {"config": 1, "status": 1}
    own_lines._added_now(str(repo / "a.txt"))                                 # an idle lane's own lines
    assert gitruns.snapshot()["counts"] == {"config": 2, "status": 1, "ls-files": 1, "diff": 1}
    info = server.code_info(repo)                                             # the build stamp at boot
    assert info["commit"] and info["dirty"] is True
    assert gitruns.snapshot()["counts"] == {"config": 3, "status": 2, "ls-files": 1, "diff": 1, "rev-parse": 2}


def test_status_carries_the_counts_and_they_never_push_a_watch(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    gitruns.note(["git", "-C", "d", "status"])
    st = server.TunnelState("t", token=None, gate_enabled=False)
    snap = st.snapshot()["git_calls"]
    assert snap["counts"] == {"status": 1} and snap["per_min"] == 1
    assert "git_calls" in server._STATUS_VOLATILE


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="a child's CPU is read from its Windows handle")
def test_each_git_process_s_own_cpu_is_added_to_its_subcommand(tmp_path):
    """The server's CPU never counts a git it starts: each one's own CPU, read from its handle, is added by subcommand."""
    repo = _repo(tmp_path)
    for _ in range(3):
        r = gitruns.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0 and r.stdout == ""
    snap = gitruns.snapshot()
    assert snap["counts"] == {"config": 3, "status": 3} and snap["cpu_s"]["status"] > 0, snap


def test_run_keeps_subprocess_run_s_answers(tmp_path):
    """Its own steps keep run's result: the output, the code, check raising, a timeout raising."""
    repo = _repo(tmp_path)
    r = gitruns.run(["git", "-C", str(repo), "ls-files"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "a.txt"
    with pytest.raises(subprocess.CalledProcessError):
        gitruns.run(["git", "-C", str(tmp_path / "none"), "status"], capture_output=True, check=True, timeout=30)
    import sys
    with pytest.raises(subprocess.TimeoutExpired):
        gitruns.counted([sys.executable, "-c", "import time; time.sleep(5)"], capture_output=True, timeout=0.5)


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="a job object is Windows'")
def test_the_cpu_of_a_launchers_child_is_counted_too():
    """git.exe on Windows is a launcher whose child runs the real git: the CPU counted is the launcher's and every
    process it starts. Here a launcher that does nothing itself starts a child that spins for about 0.4 s."""
    import sys
    spin = "import time\nt = time.process_time()\nwhile time.process_time() - t < 0.4:\n    pass\n"
    launcher = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {spin!r}])\n"
    r = gitruns.counted([sys.executable, "-c", launcher], capture_output=True, timeout=60)
    assert r.returncode == 0
    cpu = sum(gitruns.snapshot()["cpu_s"].values())
    assert cpu >= 0.35, f"the child's 0.4 s is counted: {cpu}"


TIMEOUTS_UNTIL_THE_CHILD_RUNS = (1.5, 3.0, 6.0)
"""A starved child may not reach its first loop before the kill; each retry gives it longer."""


def _time_out_a_spinning_child(tmp_path, hold_first_s: float = 0.0,
                               hold_every_s: float = 0.0) -> tuple[float, int]:
    """Run a launcher whose child spins and writes its own CPU so far into a mark on every loop, past a timeout, until
    the child has written the mark at least once. -> (the child's last CPU reading, the attempt it took).

    `hold_first_s` holds the child that long before its first loop, on the first attempt only: a starved child.
    `hold_every_s` holds it that long on EVERY attempt: only a longer timeout, not a retry, lets it run."""
    import sys
    import time
    mark = tmp_path / "child-alive"
    held = tmp_path / "held-once"
    # os.replace, so a kill mid-write never leaves the mark empty or half-written
    spin = (f"import os, time\nmark, held = {str(mark)!r}, {str(held)!r}\n"
            f"if {hold_first_s!r} and not os.path.exists(held):\n    open(held, 'w').close()\n"
            f"    time.sleep({hold_first_s!r})\n"
            f"time.sleep({hold_every_s!r})\n"
            "while True:\n"
            "    with open(mark + '.tmp', 'w') as f:\n        f.write(repr(time.process_time()))\n"
            "    os.replace(mark + '.tmp', mark)\n"
            "    if time.process_time() > 30:\n        break\n")
    launcher = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {spin!r}])\n"
    for attempt, timeout in enumerate(TIMEOUTS_UNTIL_THE_CHILD_RUNS, 1):
        gitruns.reset()
        t0 = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            gitruns.counted([sys.executable, "-c", launcher], capture_output=True, timeout=timeout)
        assert time.monotonic() - t0 < timeout + 8.5, \
            "the timeout came back promptly: a live child holding the pipes would hold it"
        if mark.exists():
            return float(mark.read_text()), attempt
    pytest.fail(f"the child never reached its first loop within {TIMEOUTS_UNTIL_THE_CHILD_RUNS[-1]} s: the machine "
                "is too loaded to measure a child's CPU")


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="a job object is Windows'")
def test_a_run_that_times_out_still_counts_its_cpu_and_its_child_is_ended(tmp_path):
    """The slowest gits are the ones that time out: their CPU is read after the kill, the launcher's child included,
    and the child is ended with it (killing the launcher alone left the real git running).

    The child writes its own CPU so far into the mark on every loop, so the count is checked against what the child
    really spent, under any load; a fixed floor assumed a free core and failed on a loaded machine."""
    import time
    mark = tmp_path / "child-alive"
    child_cpu, _ = _time_out_a_spinning_child(tmp_path)
    counted = sum(gitruns.snapshot()["cpu_s"].values())
    # 0.05 s: Windows accounts CPU in ~16 ms ticks, and the count is rounded to 1 ms
    assert counted > 0 and counted >= child_cpu - 0.05, f"the killed child's CPU ({child_cpu}) is counted: {counted}"
    mark.unlink()
    time.sleep(1.0)
    assert not mark.exists(), "the launcher's child was ended with it"


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="a job object is Windows'")
def test_a_child_starved_before_its_first_loop_is_given_a_longer_run_not_an_error(tmp_path):
    """Held 2 s before its first loop, the child writes no mark inside the 1.5 s timeout: the run is retried longer,
    and the count is still checked against what the child spent."""
    child_cpu, attempt = _time_out_a_spinning_child(tmp_path, hold_first_s=2.0)
    assert attempt == 2, "the first run never reached the loop, the second did"
    counted = sum(gitruns.snapshot()["cpu_s"].values())
    assert counted > 0 and counted >= child_cpu - 0.05, f"the killed child's CPU ({child_cpu}) is counted: {counted}"


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="a job object is Windows'")
def test_a_child_held_past_the_first_timeout_on_every_attempt_runs_only_on_a_longer_one(tmp_path):
    """Held 2 s before its first loop on every attempt, the child never runs inside 1.5 s, however often that is
    retried: the second attempt's 3 s is what lets it run, so the longer timeout is proven, not only the retry."""
    assert TIMEOUTS_UNTIL_THE_CHILD_RUNS[0] < 2.0 < TIMEOUTS_UNTIL_THE_CHILD_RUNS[1]
    child_cpu, attempt = _time_out_a_spinning_child(tmp_path, hold_every_s=2.0)
    # 2 or later: under load the child's startup can push it past 3 s too; a run at 1.5 s never reaches the loop, and
    # retries at 1.5 s alone would end in the test's own failure, so reaching it at all proves a longer timeout ran
    assert attempt >= 2, f"the 1.5 s run cannot reach the loop (attempt {attempt})"
    counted = sum(gitruns.snapshot()["cpu_s"].values())
    assert counted > 0 and counted >= child_cpu - 0.05, f"the killed child's CPU ({child_cpu}) is counted: {counted}"
