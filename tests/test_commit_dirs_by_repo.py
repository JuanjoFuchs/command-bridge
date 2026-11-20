"""A commit's directory, however it was spelled, counts for one repo's tick (`fleet.commits_by_repo`).

A commit's directory can arrive raw as the command line wrote it (regulus, 2026-11-17 19:53): D:/x, D:\\x and Git
Bash's /d/x are one place, and an unresolved `$r` is none. No git is run beyond this checkout's own folders.
"""
from command_bridge import fleet


def _fresh(monkeypatch):
    monkeypatch.setattr(fleet, "_GITROOT_CACHE", {})
    monkeypatch.setattr(fleet, "_REPONAME_CACHE", {})


def test_every_spelling_of_one_place_counts_for_one_repo(monkeypatch):
    import os
    import pathlib

    import pytest
    root = pathlib.Path(__file__).resolve().parents[1]
    if os.name != "nt" or not (root / ".git").exists():
        pytest.skip("needs a Windows git checkout of this repo")
    fwd = root.as_posix()                                    # D:/<...>/command-bridge
    _fresh(monkeypatch)
    out = fleet.commits_by_repo({fwd: {"n": 1, "t": 1.0},
                                 str(root) + "\\command_bridge": {"n": 2, "t": 2.0},
                                 "/" + fwd[0].lower() + fwd[2:]: {"n": 4, "t": 3.0},   # Git Bash's /d/<...>
                                 "$r": {"n": 8, "t": 4.0}})
    # one repo, by the name the board gives this checkout (a worktree is its main repository: test_worktree_fold)
    assert out == {fleet._repo_name(str(root)): {"n": 7, "t": 3.0}}
