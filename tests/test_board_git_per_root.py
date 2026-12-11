"""One git check per root per board build, never one per lane: 32 lanes over a dozen roots.

Measured on the idle server: the board built every 2 s asked git lane by lane, so 32 registry lanes over about a dozen
roots read each root's git state ~75 times per build and restatted every lane's files every build (a lane's clean check
vouches only for its own files, so it never refreshed the root's floor). Now a build asks each root once, for the union
of every lane's files (fleet.annotate_git_lanes), and that check vouches for the root. The cache stays keyed by root
alone. Counted here per build: git status runs, git state reads and file stats. Made-up repos in tmp.
"""
import os
import subprocess

import pytest

from command_bridge import fleet, gatherer_board, gitruns

ROOTS, LANES, FILES = 12, 32, 6


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                   capture_output=True)


@pytest.fixture
def fleet32(tmp_path, monkeypatch):
    fleet._DIRTY_CACHE.clear()
    gitruns.reset()
    roots = []
    for r in range(ROOTS):
        path = tmp_path / f"repo{r}"
        path.mkdir()
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        for f in range(FILES * 2):
            (path / f"f{f}.txt").write_text("made-up\n", encoding="utf-8")
        _git(path, "add", ".")
        _git(path, "commit", "-qm", "made-up")
        roots.append(path)
    # 32 lanes, each on one root (lanes share roots, as a notes repo's do), each with its own overlapping files
    lanes = [{str(roots[i % ROOTS] / f"f{(i // ROOTS * 4 + j) % (FILES * 2)}.txt"): {"edit": 1} for j in range(FILES)}
             for i in range(LANES)]
    counts = {"state": 0, "stat": 0}
    asked = {p for files in lanes for p in files}
    real_state, real_stamp = fleet.git_state_key, fleet._stamp
    monkeypatch.setattr(fleet, "git_state_key", lambda root: counts.__setitem__("state", counts["state"] + 1)
                        or real_state(root))
    # the lanes' own files only: a git state read stats the repo's index, HEAD and refs, counted under "state"
    monkeypatch.setattr(fleet, "_stamp", lambda p: (counts.__setitem__("stat", counts["stat"] + 1) if p in asked
                                                    else None) or real_stamp(p))
    clock = [1_000_000.0]
    monkeypatch.setattr(fleet.time, "time", lambda: clock[0])
    yield roots, lanes, counts, clock
    fleet._DIRTY_CACHE.clear()


def _build(lanes, counts):
    """One board build's git: every lane at once. Returns (status runs, state reads, stats, the annotated lanes)."""
    counts.update(state=0, stat=0)
    before = gitruns.snapshot()["counts"].get("status", 0)
    out = fleet.annotate_git_lanes(lanes)
    return gitruns.snapshot()["counts"].get("status", 0) - before, counts["state"], counts["stat"], out


def test_a_build_runs_git_status_once_per_root_not_per_lane(fleet32):
    roots, lanes, counts, clock = fleet32
    status, _, _, _ = _build(lanes, counts)
    assert status == ROOTS, f"first build: one status per root, got {status} for {ROOTS} roots and {LANES} lanes"


def test_inside_the_floor_a_build_reads_no_git_and_stats_nothing(fleet32):
    roots, lanes, counts, clock = fleet32
    _build(lanes, counts)
    clock[0] += 1.0
    assert _build(lanes, counts)[:3] == (0, 0, 0)


def test_past_the_floor_with_nothing_moved_each_root_is_read_once_and_each_file_statted_once(fleet32):
    roots, lanes, counts, clock = fleet32
    _build(lanes, counts)
    union = {p for files in lanes for p in files}
    clock[0] += fleet.GIT_STATUS_FLOOR_S + 1
    status, state, stats, _ = _build(lanes, counts)
    assert status == 0, "nothing moved: no git status"
    assert state == ROOTS, f"one git state read per root, got {state} ({LANES} lanes)"
    assert stats == len(union), f"each asked file statted once per build, got {stats} for {len(union)} files"
    # ...and that check vouched for the root: the next build inside the floor reads nothing
    clock[0] += 1.0
    assert _build(lanes, counts)[:3] == (0, 0, 0)


def test_an_edit_in_any_lane_is_seen_past_the_floor_and_every_lane_reads_right(fleet32):
    roots, lanes, counts, clock = fleet32
    _build(lanes, counts)
    edited = next(iter(lanes[7]))
    with open(edited, "w", encoding="utf-8") as fh:
        fh.write("an edit\n")
    os.utime(edited, (clock[0] + 10, clock[0] + 10))
    clock[0] += fleet.GIT_STATUS_FLOOR_S + 1
    status, _, _, out = _build(lanes, counts)
    assert status == 1, f"one root moved: one git status, got {status}"
    for files, ann in zip(lanes, out, strict=False):
        for p in files:
            assert ann[p]["dirty"] is (p == edited), (p, ann[p]["dirty"])


def test_a_whole_root_check_vouches_only_after_checking_every_covered_file(fleet32):
    """The vouch refreshes the root's floor for EVERY file it covers, so it must stat every one: a file a lane asked in
    an earlier build, no longer asked, edited, and asked again inside the floor must read dirty, never the stale clean."""
    roots, lanes, counts, clock = fleet32
    _build(lanes, counts)                                      # f0..f9 of root 0 covered (lanes 0, 12, 24)
    later = [files for i, files in enumerate(lanes) if i % ROOTS != 0] + [lanes[0]]    # root 0: only f0..f5 asked
    gone = next(p for p in lanes[24] if p not in lanes[0])     # covered, not asked in this build
    with open(gone, "w", encoding="utf-8") as fh:
        fh.write("an edit\n")
    os.utime(gone, (clock[0] + 10, clock[0] + 10))
    clock[0] += fleet.GIT_STATUS_FLOOR_S + 1
    _build(later, counts)                                      # past the floor: the whole-root check for root 0
    clock[0] += 1.0                                            # inside the floor again
    assert fleet.annotate_git_lanes([lanes[24]])[0][gone]["dirty"] is True


def test_a_single_lane_check_still_never_vouches_for_the_root(fleet32):
    """The per-lane path (`_annotate_git`, still used one lane at a time) keeps its old rule: past the floor it checks
    only its own files, so it must not refresh the root's look time for the others."""
    roots, lanes, counts, clock = fleet32
    _build(lanes, counts)
    clock[0] += fleet.GIT_STATUS_FLOOR_S + 1
    fleet._annotate_git(lanes[0])
    other = next(p for p in lanes[12] if p not in lanes[0])     # same root as lane 0, a file lane 0 never asked
    with open(other, "w", encoding="utf-8") as fh:
        fh.write("an edit\n")
    os.utime(other, (clock[0] + 10, clock[0] + 10))
    assert fleet._annotate_git(lanes[12])[other]["dirty"] is True


def test_the_gatherer_board_annotates_every_lane_in_one_call(monkeypatch):
    calls = []
    real = fleet.annotate_git_lanes
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many: calls.append(len(many)) or real(many))
    monkeypatch.setattr(fleet, "_annotate_git", lambda files: pytest.fail("a lane annotated on its own"))
    doc = {"schema": 1, "t": 1000.0, "agents": [
        {"id": f"s{i}", "parent": None, "name": f"lane{i}", "files": {}, "commands": {}} for i in range(5)]}
    reg = [{"lane": f"lane{i}", "harness": "claude-code", "session_id": f"s{i}"} for i in range(5)]
    board = gatherer_board.build_board(doc, reg, 1000.0)
    assert calls == [5] and len(board["lanes"]) == 5


# --- a reader that builds once a period accepts git's answer up to its own period older (annotate_git_lanes period_s)

def _edit_every_root(roots, lanes, clock):
    """An edit to one asked file in every root: every root's key moves, so past the floor each root would run git."""
    for r in range(ROOTS):
        p = next(f for files in lanes for f in files if f.startswith(str(roots[r]) + os.sep))
        with open(p, "a", encoding="utf-8") as fh:
            fh.write("another edit\n")
        os.utime(p, (clock[0] + 1, clock[0] + 1))


def _build_with(lanes, counts, period_s):
    counts.update(state=0, stat=0)
    before = gitruns.snapshot()["counts"].get("status", 0)
    out = fleet.annotate_git_lanes(lanes, period_s=period_s)
    return gitruns.snapshot()["counts"].get("status", 0) - before, out


def test_two_builds_a_period_apart_run_git_once_per_root_for_a_reader_with_that_period(fleet32):
    """The alert tick builds every LIAISON_ALERT_TICK_S with no page: every build was past the 5 s floor, and every root
    whose files moved (a notes repo, always) ran git every build. With its period, the second build runs none."""
    from command_bridge import config
    roots, lanes, counts, clock = fleet32
    tick = config.LIAISON_ALERT_TICK_S
    first, _ = _build_with(lanes, counts, tick)
    assert first == ROOTS
    _edit_every_root(roots, lanes, clock)
    clock[0] += tick + 1                                        # the next tick: past the 5 s floor, inside its own
    second, _ = _build_with(lanes, counts, tick)
    assert second == 0, f"inside the reader's period: no git, got {second}"


def test_without_a_period_the_same_two_builds_run_git_for_every_root_as_before(fleet32):
    from command_bridge import config
    roots, lanes, counts, clock = fleet32
    _build_with(lanes, counts, 0.0)
    _edit_every_root(roots, lanes, clock)
    clock[0] += config.LIAISON_ALERT_TICK_S + 1
    second, out = _build_with(lanes, counts, 0.0)
    assert second == ROOTS, "the page push, with no period, keeps the 5 s floor"
    assert sum(ann[p]["dirty"] for ann in out for p in ann) >= ROOTS, "and sees the edits"


def test_past_its_period_the_reader_sees_the_edits(fleet32):
    from command_bridge import config
    roots, lanes, counts, clock = fleet32
    tick = config.LIAISON_ALERT_TICK_S
    _build_with(lanes, counts, tick)
    _edit_every_root(roots, lanes, clock)
    clock[0] += fleet.GIT_STATUS_FLOOR_S + tick + 1
    runs, out = _build_with(lanes, counts, tick)
    assert runs == ROOTS and sum(ann[p]["dirty"] for ann in out for p in ann) >= ROOTS


def test_the_gatherer_board_passes_its_readers_period_to_git(monkeypatch):
    seen = []
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many, period_s=0.0: seen.append(period_s) or list(many))
    doc = {"schema": 1, "agents": [{"id": "s1", "files": {"/x/a.py": {"edit": 1, "t": 100.0}}}], "t": 100.0}
    reg = [{"lane": "a", "harness": "claude-code", "session_id": "s1"}]
    gatherer_board.build_board(doc, reg, 100.0, period_s=15.0)
    gatherer_board.build_board(doc, reg, 100.0)
    assert seen == [15.0, 0.0]
