"""Git processes per poll cycle, not per second: a board with several roots and several lanes on each.

The live counter (status git_calls) read about 13 git status a second after the pathspec change: the board checks git
once per lane, many lanes share a root, and the dirty cache kept ONE entry per root keyed by the exact path set, so each
lane's set replaced the last and the floor never held. Here a board of made-up lanes over two made-up repos is polled
cycle after cycle while files keep changing (a notes repo's case); git status may run about once per root per cycle, never
once per lane. Counted with gitruns, by cycle.
"""
import os
import subprocess

import pytest

from command_bridge import fleet, gitruns


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                   capture_output=True)


def _repo(path, files):
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for f in files:
        (path / f).write_text("made-up\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "made-up")
    return path


@pytest.fixture
def board(tmp_path, monkeypatch):
    fleet._DIRTY_CACHE.clear()
    gitruns.reset()
    a = _repo(tmp_path / "vault", [f"note{i}.md" for i in range(12)])
    b = _repo(tmp_path / "tool", [f"mod{i}.py" for i in range(6)])
    # six lanes on the notes repo (overlapping files) and three on the tool, each with its own set, as the board asks them
    lanes = [{str(a / f"note{j}.md"): {"edit": 1} for j in range(i, i + 4)} for i in range(6)]
    lanes += [{str(b / f"mod{j}.py"): {"edit": 1} for j in range(i, i + 3)} for i in range(3)]
    yield a, b, lanes
    fleet._DIRTY_CACHE.clear()


def _cycle(lanes):
    before = gitruns.snapshot()["counts"].get("status", 0)
    out = [fleet._annotate_git(files) for files in lanes]
    return gitruns.snapshot()["counts"].get("status", 0) - before, out


def test_git_status_runs_per_root_per_cycle_not_per_lane(board, monkeypatch):
    a, b, lanes = board
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 3600.0)     # every cycle inside the floor, as on a busy board
    first, _ = _cycle(lanes)
    assert first <= len(lanes), f"the first cycle: at most one per new path set, got {first}"
    for k in range(5):                                             # the notes repo keeps changing, as it does live
        (a / f"note{k}.md").write_text(f"edit {k}\n", encoding="utf-8")
        n, _ = _cycle(lanes)
        assert n <= 2, f"cycle {k}: {n} git status for 2 roots and {len(lanes)} lanes"


def test_answers_stay_right_for_every_lane(board, monkeypatch):
    a, b, lanes = board
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 0.0)          # every change seen at once
    (a / "note2.md").write_text("changed\n", encoding="utf-8")
    (b / "mod1.py").write_text("changed\n", encoding="utf-8")
    _, out = _cycle(lanes)
    for files, ann in zip(lanes, out, strict=False):
        for p in files:
            want = os.path.basename(p) in ("note2.md", "mod1.py")
            assert ann[p]["dirty"] is want, (p, ann[p]["dirty"])


def test_after_the_floor_only_the_asking_lanes_files_are_statted(board, monkeypatch):
    a, b, lanes = board
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 0.0)
    _cycle(lanes)
    stats = []
    real = fleet._stamp
    monkeypatch.setattr(fleet, "_stamp", lambda p: stats.append(p) or real(p))
    n, _ = _cycle(lanes[:1])                                       # one notes lane, its 4 files, nothing moved
    work = [p for p in stats if p.endswith(".md")]                 # the notes; .git and .gitignore are the repo's state
    assert n == 0 and sorted(work) == sorted(lanes[0]), "its own 4 files, not the root's 12"


def test_one_lanes_clean_check_never_vouches_for_another_lane_past_the_floor(board, monkeypatch):
    """The reviewer's fail on 4955545: lane A, unchanged, refreshed the root's shared look time after checking only its
    own files, so lane B, asked right after in every build, got the floor shortcut and its edit read clean for 300 s."""
    a, b, lanes = board
    clock = [1000.0]
    monkeypatch.setattr(fleet.time, "time", lambda: clock[0])
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 5.0)
    lane_a = {str(a / "note0.md"): {"edit": 1}}
    lane_b = {str(a / "note9.md"): {"edit": 1}}
    fleet._annotate_git(lane_a)
    fleet._annotate_git(lane_b)                                    # both covered, both clean
    (a / "note9.md").write_text("lane B's edit\n", encoding="utf-8")
    seen = []
    for _ in range(6):                                             # builds past the floor, A then B every time
        clock[0] += 6
        fleet._annotate_git(lane_a)
        seen.append(fleet._annotate_git(lane_b)[str(a / "note9.md")]["dirty"])
    assert seen == [True] * 6, seen


def test_the_backstop_refreshes_the_union_in_one_run(board, monkeypatch):
    a, b, lanes = board
    clock = [1000.0]
    monkeypatch.setattr(fleet.time, "time", lambda: clock[0])
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 3600.0)
    _cycle(lanes)
    clock[0] += fleet.GIT_STATE_BACKSTOP_S + 1
    n, out = _cycle(lanes)
    assert n == 2, f"one run per root at the backstop, not one per lane as the union regrows: {n}"


def test_after_a_failed_run_the_next_call_tries_again_inside_the_floor(board, monkeypatch):
    a, b, lanes = board
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 3600.0)
    _cycle(lanes)
    new = {str(a / "note11.md"): {"edit": 1}}                     # not covered: a run, which fails
    real = gitruns.run
    monkeypatch.setattr(gitruns, "run", lambda *x, **k: subprocess.CompletedProcess(x[0], 1, "", "made-up error"))
    fleet._annotate_git(new)
    monkeypatch.setattr(gitruns, "run", real)
    n, _ = _cycle(lanes[:1])                                       # covered, inside the floor: still tries again
    assert n == 1


def test_a_newly_asked_file_never_waits_for_the_floor(board, monkeypatch):
    a, b, lanes = board
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 3600.0)
    _cycle(lanes)
    (a / "note11.md").write_text("changed\n", encoding="utf-8")   # dirty, and no lane asked about it yet
    ann = fleet._annotate_git({str(a / "note11.md"): {"edit": 1}})
    assert ann[str(a / "note11.md")]["dirty"] is True
