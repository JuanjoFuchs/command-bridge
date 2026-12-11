"""A worktree is its repository on the board (JJ: "I think work trees should be shown in the same
repo floor"; 2026-11-17 17:32, worktrees showed as more repos).

A worktree folds by its `.git` file (`gitdir: <repo>/.git/worktrees/<name>`); `fleet._annotate_git` used the checkout
folder's basename and undid it. No git is run here: the checkouts are folders with `.git` entries.
"""
from command_bridge import fleet


def _checkouts(tmp_path):
    main = tmp_path / "ccburn"
    (main / ".git" / "worktrees" / "ccburn-docs").mkdir(parents=True)
    (main / ".git" / "modules" / "vendor").mkdir(parents=True)
    wt = tmp_path / "ccburn-docs"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'ccburn-docs'}\n", encoding="utf-8")
    sub = main / "vendor"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: ../.git/modules/vendor\n", encoding="utf-8")
    for d, f in ((main, "README.md"), (wt / "docs", "index.md"), (sub, "lib.js")):
        d.mkdir(parents=True, exist_ok=True)
        (d / f).write_text("x", encoding="utf-8")
    return main, wt, sub


def _annotate(monkeypatch, *paths):
    monkeypatch.setattr(fleet, "_GITROOT_CACHE", {})
    monkeypatch.setattr(fleet, "_REPONAME_CACHE", {})
    monkeypatch.setattr(fleet, "_repo_dirty", lambda root, paths=frozenset(), whole=False, floor_s=None: set())
    return fleet._annotate_git({str(p): {"edit": 1} for p in paths})


def test_a_worktree_file_is_named_by_its_main_repository(tmp_path, monkeypatch):
    main, wt, _sub = _checkouts(tmp_path)
    out = _annotate(monkeypatch, main / "README.md", wt / "docs" / "index.md")
    assert out[str(main / "README.md")]["repo"] == "ccburn"
    assert out[str(wt / "docs" / "index.md")]["repo"] == "ccburn", "not ccburn-docs"


def test_rel_is_the_path_inside_its_own_checkout(tmp_path, monkeypatch):
    """So the page puts the worktree's file where that file sits in the repository's tree."""
    main, wt, _sub = _checkouts(tmp_path)
    out = _annotate(monkeypatch, main / "README.md", wt / "docs" / "index.md")
    assert out[str(main / "README.md")]["rel"] == "README.md"
    assert out[str(wt / "docs" / "index.md")]["rel"] == "docs/index.md"


def test_a_submodule_stays_its_own_repository(tmp_path, monkeypatch):
    _main, _wt, sub = _checkouts(tmp_path)
    out = _annotate(monkeypatch, sub / "lib.js")
    assert out[str(sub / "lib.js")]["repo"] == "vendor"


def test_a_file_outside_every_repo_has_no_repo_and_no_rel(tmp_path, monkeypatch):
    loose = tmp_path / "scratch.txt"
    loose.write_text("x", encoding="utf-8")
    monkeypatch.setattr(fleet, "_git_root", lambda p: None)
    out = _annotate(monkeypatch, loose)
    assert out[str(loose)]["repo"] is None and "rel" not in out[str(loose)]


def test_commits_in_a_worktree_count_for_its_repository(tmp_path, monkeypatch):
    main, wt, _sub = _checkouts(tmp_path)
    monkeypatch.setattr(fleet, "_GITROOT_CACHE", {})
    monkeypatch.setattr(fleet, "_REPONAME_CACHE", {})
    out = fleet.commits_by_repo({str(main): {"n": 1, "t": 10.0}, str(wt): {"n": 2, "t": 20.0}})
    assert out == {"ccburn": {"n": 3, "t": 20.0}}
