"""The commit hooks run in this clone. Git leaves a clone's hooks off until they are turned on, and says nothing, so every
check they hold is skipped unseen. Only where there is a private list (scripts/private_scan.py); anywhere else this skips."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FOLDER = Path(os.environ.get("COMMAND_BRIDGE_RELEASE_DIR") or os.path.expanduser("~/.command-bridge-release"))


@pytest.mark.skipif(not FOLDER.is_dir() or not (ROOT / ".git").exists() or shutil.which("git") is None,
                    reason="no private folder on this machine, or no git clone")
def test_this_clone_runs_its_commit_hooks():
    got = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--git-path", "hooks"], capture_output=True, text=True,
                         check=True).stdout.strip()
    assert (ROOT / got).resolve() == (ROOT / ".githooks").resolve(), \
        f"the commit hooks are off here: git -C {ROOT} config core.hooksPath .githooks"


@pytest.mark.skipif(os.name == "nt", reason="Windows has no executable bit; git runs the hook without it")
@pytest.mark.parametrize("hook", ["pre-commit", "commit-msg"])
def test_git_can_run_each_hook(hook):
    """Git passes over a hook file that is not executable, with one line of warning nobody reads."""
    assert os.access(ROOT / ".githooks" / hook, os.X_OK)


@pytest.mark.skipif(shutil.which("sh") is None or shutil.which("git") is None, reason="no sh or no git")
@pytest.mark.parametrize("marker", ["<<<<<<< HEAD", "=======", ">>>>>>> main", None])
def test_a_merge_marker_left_in_a_file_is_refused_first(tmp_path, marker):
    """`git add -A && git commit` after a conflict commits the markers, and nothing else here reads a changelog."""
    def git(*a: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)
    git("init", "-q")
    (tmp_path / "NOTES.md").write_text("one\n" + (f"{marker}\n" if marker else "") + "two\n", encoding="utf-8")
    git("add", "-A")
    got = subprocess.run(["sh", str(ROOT / ".githooks" / "pre-commit")], cwd=tmp_path, capture_output=True, text=True)
    assert ("merge markers" in got.stdout) is bool(marker)
    assert ("NOTES.md:2" in got.stdout) is bool(marker) and got.returncode != 0      # (no scripts/ here: the rest fails)
