"""The fleet board asks git whether a file is dirty only when something that decides it changed.

A `git status` per repo root every 8 s, for every root holding a file any agent touched in the window, came to about 9
git starts a second over ~100 worktrees. Each root now keeps its answer under a key of its index, HEAD, the ref HEAD names,
the packed refs, and the stamps of the files asked about. Scratch repos only.
"""
import os
import subprocess

import pytest

from command_bridge import fleet, gitruns, own_lines

REAL_RUN = subprocess.run
GIT_RUN = gitruns.run   # where fleet and own_lines start git (the counted, job-object run)


def _git(root, *args):
    REAL_RUN(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def runs(monkeypatch):
    """Every git process the fleet starts, by subcommand."""
    seen = []

    def run(argv, *a, **k):
        if argv and argv[0] == "git":
            seen.append(argv[3] if len(argv) > 3 else "?")
        return GIT_RUN(argv, *a, **k)
    monkeypatch.setattr(gitruns, "run", run)
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 0.0)   # each change seen at once here; the floor has its own tests
    fleet._DIRTY_CACHE.clear()
    fleet._GITROOT_CACHE.clear()
    own_lines._ADDED.clear()
    return seen


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (root / "a.md").write_text("one\n", encoding="utf-8")
    (root / "b.md").write_text("two\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def _dirty(*paths):
    files = {str(p): {"edit": 1} for p in paths}
    return {os.path.basename(p): f["dirty"] for p, f in fleet._annotate_git(files).items()}


def _bump(path, text):
    """A write the stat can see even on a coarse clock: the size changes too."""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


def test_an_unchanged_root_runs_no_git(repo, runs):
    a, b = repo / "a.md", repo / "b.md"
    assert _dirty(a, b) == {"a.md": False, "b.md": False}
    n = runs.count("status")
    for _ in range(5):
        assert _dirty(a, b) == {"a.md": False, "b.md": False}
    assert runs.count("status") == n == 1


def test_an_edit_is_seen_though_the_index_does_not_change(repo, runs):
    a, b = repo / "a.md", repo / "b.md"
    _dirty(a, b)
    _bump(a, "an edit\n")
    assert _dirty(a, b) == {"a.md": True, "b.md": False}


def test_an_add_then_a_commit_are_seen(repo, runs):
    a = repo / "a.md"
    _bump(a, "an edit\n")
    assert _dirty(a) == {"a.md": True}
    _git(repo, "add", "a.md")
    assert _dirty(a) == {"a.md": True}
    _git(repo, "commit", "-qm", "edit")
    assert _dirty(a) == {"a.md": False}


def test_a_reset_is_seen(repo, runs):
    a = repo / "a.md"
    _bump(a, "an edit\n")
    assert _dirty(a) == {"a.md": True}
    _git(repo, "checkout", "--", "a.md")
    assert _dirty(a) == {"a.md": False}


def test_a_change_to_the_index_alone_is_seen(repo, runs):
    """Untracked by `git rm --cached`: neither the file nor the ref moves, only the index."""
    a = repo / "a.md"
    assert _dirty(a) == {"a.md": False}
    _git(repo, "rm", "-q", "--cached", "a.md")
    assert _dirty(a) == {"a.md": True}


def test_a_move_of_the_ref_alone_is_seen(repo, runs):
    """A soft reset moves the branch and leaves the index and the file: the commit's change shows as staged."""
    a = repo / "a.md"
    _bump(a, "an edit\n")
    _git(repo, "commit", "-qam", "edit")
    assert _dirty(a) == {"a.md": False}
    _git(repo, "reset", "-q", "--soft", "HEAD~1")
    assert _dirty(a) == {"a.md": True}


def test_a_deleted_file_is_a_change(repo, runs):
    a, b = repo / "a.md", repo / "b.md"
    assert _dirty(a, b) == {"a.md": False, "b.md": False}
    os.remove(b)
    assert _dirty(a, b) == {"a.md": False, "b.md": True}


def test_a_new_untracked_file_is_a_change(repo, runs):
    c = repo / "c.md"
    assert _dirty(c) == {"c.md": False}
    c.write_text("new\n", encoding="utf-8")
    assert _dirty(c) == {"c.md": True}


def test_a_worktree_reads_its_own_index_and_the_common_refs(repo, runs, tmp_path):
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    a = wt / "a.md"
    assert os.path.isfile(wt / ".git"), "a worktree's .git is a file"
    gitdir, common = fleet._gitdirs(str(wt))
    assert os.path.isfile(os.path.join(gitdir, "index")) and os.path.isdir(os.path.join(common, "refs"))
    assert _dirty(a) == {"a.md": False}
    n = runs.count("status")
    assert _dirty(a) == {"a.md": False} and runs.count("status") == n, "unchanged: no git"
    _bump(a, "an edit in the worktree\n")
    assert _dirty(a) == {"a.md": True}
    _git(wt, "commit", "-qam", "side edit")
    assert _dirty(a) == {"a.md": False}, "a commit in the worktree moves its ref in the common gitdir"
    _git(wt, "reset", "-q", "--soft", "HEAD~1")
    assert _dirty(a) == {"a.md": True}, "its branch ref lives in the common gitdir, not the worktree's own"


@pytest.mark.parametrize("failure", ["timeout", "nonzero"])
def test_a_failed_status_is_never_kept(repo, runs, monkeypatch, failure):
    """A timeout or an error says nothing: the next call runs git again, and a dirty file reads dirty then."""
    a = repo / "a.md"
    _bump(a, "an edit\n")
    real = gitruns.run
    calls = {"n": 0}

    def flaky(argv, *args, **kw):
        if argv[:1] == ["git"] and "status" in argv and calls["n"] == 0:
            calls["n"] += 1
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 10)
            return subprocess.CompletedProcess(argv, 128, "", "fatal")
        return real(argv, *args, **kw)
    monkeypatch.setattr(gitruns, "run", flaky)
    _dirty(a)
    assert _dirty(a) == {"a.md": True}


def test_a_failed_status_keeps_the_last_good_answer(repo, runs, monkeypatch):
    a = repo / "a.md"
    _bump(a, "an edit\n")
    assert _dirty(a) == {"a.md": True}
    monkeypatch.setattr(fleet, "GIT_STATE_BACKSTOP_S", 0.0)
    monkeypatch.setattr(gitruns, "run",
                        lambda argv, *x, **k: subprocess.CompletedProcess(argv, 128, "", "fatal"))
    assert _dirty(a) == {"a.md": True}


def test_a_change_to_what_is_ignored_is_seen(repo, runs):
    c = repo / "c.log"
    c.write_text("a log\n", encoding="utf-8")
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "ignore logs")
    assert _dirty(c) == {"c.log": False}
    (repo / ".gitignore").write_text("", encoding="utf-8")
    assert _dirty(c) == {"c.log": True}


def test_the_backstop_runs_git_again(repo, runs, monkeypatch):
    a = repo / "a.md"
    _dirty(a)
    monkeypatch.setattr(fleet, "GIT_STATE_BACKSTOP_S", 0.0)
    _dirty(a)
    assert runs.count("status") == 2


def test_own_lines_diff_runs_once_while_nothing_changes(repo, runs):
    a = repo / "a.md"
    _bump(a, "a line long enough to hash\n")
    first = own_lines.added_hashes(str(a))
    n = len(runs)
    for _ in range(3):
        assert own_lines.added_hashes(str(a)) == first
    assert len(runs) == n, "no git while the file and its repo are unchanged"
    _bump(a, "a second line long enough\n")
    assert own_lines.added_hashes(str(a)) != first


# ---- the status names only the files asked about, at most once per floor (a server profile: 14 pct of busy samples
#      were whole-tree statuses of a notes repo whose key kept changing)

def test_only_the_files_asked_about_are_reported(repo, runs):
    a, b = repo / "a.md", repo / "b.md"
    _bump(a, "edit a\n")
    _bump(b, "edit b\n")
    assert _dirty(a) == {"a.md": True}
    assert str(b).lower() not in {p.lower() for p in fleet._DIRTY_CACHE[str(repo)][1]}, "b was never asked about"


def test_an_untracked_file_in_a_new_folder_and_a_deleted_one_are_both_seen(repo, runs):
    new = repo / "fresh" / "deep" / "n.md"
    new.parent.mkdir(parents=True)
    new.write_text("new\n", encoding="utf-8")
    b = repo / "b.md"
    import os as _os
    _os.remove(b)
    assert _dirty(new, b) == {"n.md": True, "b.md": True}


def test_a_name_with_glob_characters_is_matched_literally(repo, runs):
    """As a glob, "notes [d].md" matches "notes d.md": asked alone, a dirty "notes d.md" must not make it read dirty."""
    odd = repo / "notes [d].md"
    odd.write_text("x\n", encoding="utf-8")
    other = repo / "notes d.md"
    other.write_text("y\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "two")
    _bump(other, "changed\n")
    assert _dirty(odd) == {"notes [d].md": False}
    assert not any("notes d.md" in p for p in fleet._DIRTY_CACHE[str(repo)][1]), "the glob reading would list it"


@pytest.mark.skipif(__import__("os").name != "nt", reason="the file system is case-blind on Windows only")
def test_a_path_asked_in_another_case_still_reads_dirty_on_windows(repo, runs):
    a = repo / "a.md"
    _bump(a, "edit\n")
    lower = str(a).replace("a.md", "A.MD")
    files = {lower: {"edit": 1}}
    assert fleet._annotate_git(files)[lower]["dirty"] is True


def test_many_asked_files_are_split_into_chunks_and_all_answered(repo, runs, monkeypatch):
    monkeypatch.setattr(fleet, "PATHSPEC_CHUNK_CHARS", 60)
    paths = []
    for i in range(12):
        p = repo / f"file-number-{i:02d}.md"
        p.write_text("x\n", encoding="utf-8")
        paths.append(p)
    got = _dirty(*paths)
    assert all(got.values()) and len(got) == 12
    assert runs.count("status") > 1, "more than one chunk"


def test_the_floor_holds_a_moving_root_to_one_run_per_floor(repo, runs, monkeypatch):
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 60.0)
    a = repo / "a.md"
    _dirty(a)
    for i in range(3):
        _bump(a, f"edit {i}\n")
        _dirty(a)
    assert runs.count("status") == 1, "the key moved three times inside the floor: one run"


def test_a_newly_asked_file_never_waits_for_the_floor(repo, runs, monkeypatch):
    monkeypatch.setattr(fleet, "GIT_STATUS_FLOOR_S", 60.0)
    a, b = repo / "a.md", repo / "b.md"
    _dirty(a)
    _bump(b, "edit\n")
    assert _dirty(a, b) == {"a.md": False, "b.md": True}
    assert runs.count("status") == 2


def test_a_rename_entrys_old_path_is_not_read_as_an_entry():
    """With -z a rename or copy is followed by its old path as a field of its own; read as an entry, it lost three
    characters and named a file that doesn't exist."""
    out = "R  new name.md\0old name.md\0 M a.md\0C  copy.md\0orig.md\0?? fresh.md\0"
    # a rename's old path is whole and counted (the file left it); a copy's source is untouched and not counted
    assert fleet.porcelain_paths(out) == ["new name.md", "old name.md", "a.md", "copy.md", "fresh.md"]


def test_a_staged_rename_reads_its_new_path_dirty(repo, runs):
    a = repo / "a.md"
    _git(repo, "mv", "a.md", "renamed.md")
    new = repo / "renamed.md"
    assert _dirty(new, a) == {"renamed.md": True, "a.md": True}
