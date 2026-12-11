"""Sunflower Squared draws the per-repo commit tick from the gatherer's `commit_dirs` (magnus: "Bring
the commit tick to Squared first, then retire the old tab, so nothing is lost").

The field is regulus's gatherer change: per entity, {directory: {n, t}}, fleet.py's record field for field. This side
resolves each directory to its repository the way the old tab does, a worktree folded into its main repository. No git
is run: the checkouts are folders with `.git` entries.
"""
from command_bridge import fleet, gatherer_board


def _repos(tmp_path):
    main = tmp_path / "ccburn"
    (main / ".git" / "worktrees" / "mockups").mkdir(parents=True)
    wt = tmp_path / "ccburn-docs"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'mockups'}\n", encoding="utf-8")
    other = tmp_path / "command-bridge"
    (other / ".git").mkdir(parents=True)
    return main, wt, other


def _fresh(monkeypatch):
    monkeypatch.setattr(fleet, "_GITROOT_CACHE", {})
    monkeypatch.setattr(fleet, "_REPONAME_CACHE", {})


def test_commit_dirs_become_repo_ticks_with_a_worktree_folded_in(tmp_path, monkeypatch):
    main, wt, other = _repos(tmp_path)
    _fresh(monkeypatch)
    entity = {"id": "s1", "commits": 4, "last_commit": 300.0,
              "commit_dirs": {str(main): {"n": 1, "t": 100.0}, str(wt): {"n": 2, "t": 300.0},
                              str(other): {"n": 1, "t": 200.0}}}
    act = gatherer_board.activity_of(entity)
    assert act["repo_commits"] == {"ccburn": {"n": 3, "t": 300.0}, "command-bridge": {"n": 1, "t": 200.0}}


def test_a_commit_before_the_window_draws_no_tick(tmp_path, monkeypatch):
    main, _wt, other = _repos(tmp_path)
    _fresh(monkeypatch)
    entity = {"id": "s1", "commit_dirs": {str(main): {"n": 1, "t": 50.0}, str(other): {"n": 2, "t": 500.0}}}
    act = gatherer_board.activity_of(entity, cutoff=100.0)
    assert act["repo_commits"] == {"command-bridge": {"n": 2, "t": 500.0}}


def test_every_spelling_of_one_place_counts_for_one_repo(monkeypatch):
    """The gatherer passes directories raw (regulus): D:/x, D:\\x and Git Bash's /d/x are one place, and an
    unresolved `$r` is none. This checkout's own folders, read-only, in all three spellings."""
    import os
    import pathlib

    import pytest
    root = pathlib.Path(__file__).resolve().parents[1]
    if os.name != "nt" or not (root / ".git").exists():
        pytest.skip("needs a git checkout of this repo on Windows")
    fwd = root.as_posix()                                    # D:/.../command-bridge
    back = str(root / "command_bridge")                      # D:\...\command-bridge\command_bridge
    bash = "/" + fwd[0].lower() + fwd[2:]                    # /d/.../command-bridge
    _fresh(monkeypatch)
    out = fleet.commits_by_repo({fwd: {"n": 1, "t": 1.0}, back: {"n": 2, "t": 2.0}, bash: {"n": 4, "t": 3.0},
                                 "$r": {"n": 8, "t": 4.0}})
    assert list(out.values()) == [{"n": 7, "t": 3.0}], out


def test_a_gatherer_without_the_field_draws_no_tick(tmp_path, monkeypatch):
    _fresh(monkeypatch)
    act = gatherer_board.activity_of({"id": "s1", "commits": 3, "last_commit": 10.0})
    assert "repo_commits" not in act
