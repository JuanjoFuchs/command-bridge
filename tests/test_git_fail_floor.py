"""A repo root where git keeps failing is retried on a floor, not on every board build, and says why.

Measured on the live server (one page open, orb off): 64 git status a minute on one network share, a media server's
repo, every one refused by git ("detected dubious ownership", exit 128). A failed run kept no key and no floor, so a
timeout would never be cached as clean; for a root that always fails, that made every build run it again. And the same
share was spelled two ways (// and backslashes), two cache entries for one root, so twice the runs.

Now: the first failure is retried at the next call (a passing hiccup heals at once); from the second in a row the root
waits GIT_FAIL_FLOOR_S, doubling up to GIT_FAIL_FLOOR_MAX_S; a success clears it. `fleet.git_failing()` names each root
that is failing and git's own reason, and status carries it in `git_calls.failing`. Roots are one spelling.
"""
import os
import subprocess

import pytest

from command_bridge import fleet, gitruns

GIT_RUN = gitruns.run


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.md").write_text("one\n", encoding="utf-8")
    fleet._DIRTY_CACHE.clear()
    fleet._GITROOT_CACHE.clear()
    fleet._GIT_FAILING.clear()
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 0.0)
    yield root
    fleet._GIT_FAILING.clear()


@pytest.fixture
def refused(monkeypatch):
    """git status refuses every time, as on the share; counts the runs."""
    n = {"status": 0}

    def run(argv, *a, **k):
        if argv[:1] == ["git"] and "status" in argv:
            n["status"] += 1
            return subprocess.CompletedProcess(argv, 128, "", "fatal: detected dubious ownership in repository at "
                                                             "'//host/share'\nmore lines\n")
        return GIT_RUN(argv, *a, **k)
    monkeypatch.setattr(gitruns, "run", run)
    return n


def _ask(path):
    return fleet._annotate_git({str(path): {"edit": 1}})


def test_a_root_that_keeps_failing_is_not_run_on_every_build(repo, refused):
    for _ in range(20):
        _ask(repo / "a.md")
    assert refused["status"] == 2          # the first, its one immediate retry, then the failure floor holds


def test_the_failure_floor_doubles_while_it_keeps_failing(repo, refused, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(fleet.time, "time", lambda: clock["t"])
    _ask(repo / "a.md")
    _ask(repo / "a.md")                                   # second failure: now held GIT_FAIL_FLOOR_S
    clock["t"] += fleet.GIT_FAIL_FLOOR_S - 1
    _ask(repo / "a.md")
    assert refused["status"] == 2
    clock["t"] += 2
    _ask(repo / "a.md")                                   # third failure: held twice as long
    assert refused["status"] == 3
    clock["t"] += fleet.GIT_FAIL_FLOOR_S + 1
    _ask(repo / "a.md")
    assert refused["status"] == 3
    clock["t"] += fleet.GIT_FAIL_FLOOR_S
    _ask(repo / "a.md")
    assert refused["status"] == 4
    for _ in range(10):                                   # never past the cap
        clock["t"] += fleet.GIT_FAIL_FLOOR_MAX_S + 1
        _ask(repo / "a.md")
    assert refused["status"] == 14


def test_a_success_clears_the_failure(repo, refused, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(fleet.time, "time", lambda: clock["t"])
    _ask(repo / "a.md")
    _ask(repo / "a.md")
    assert fleet.git_failing()
    monkeypatch.setattr(gitruns, "run", GIT_RUN)          # git works again
    clock["t"] += fleet.GIT_FAIL_FLOOR_S + 1
    _ask(repo / "a.md")
    assert fleet.git_failing() == {}


def test_the_failing_root_and_gits_reason_are_named(repo, refused):
    _ask(repo / "a.md")
    _ask(repo / "a.md")
    f = fleet.git_failing()
    (root, info), = f.items()
    assert os.path.normpath(root) == os.path.normpath(str(repo))
    assert info["error"] == "fatal: detected dubious ownership in repository at '//host/share'"
    assert info["fails"] == 2 and info["retry_in_s"] > 0


def test_status_carries_the_failing_roots():
    from command_bridge import server
    fleet._GIT_FAILING["X:\\repo"] = {"error": "fatal: nope", "fails": 3, "since": 0.0, "next_at": 1e18}
    try:
        assert server._git_calls()["failing"]["X:\\repo"]["error"] == "fatal: nope"
    finally:
        fleet._GIT_FAILING.clear()


def test_one_root_whatever_the_slashes(repo):
    fwd = str(repo / "a.md").replace("\\", "/")
    back = str(repo / "a.md").replace("/", "\\") if os.name == "nt" else str(repo / "a.md")
    assert fleet._git_root(fwd) == fleet._git_root(back) == os.path.normpath(str(repo))
