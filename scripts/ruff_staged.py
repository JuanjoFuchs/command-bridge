"""The commit hook's lint: ruff on what this commit stages, with the paths, rules and ruff version CI lints with, so a
commit that would turn CI's Lint step red is refused here instead of after a push.

    python scripts/ruff_staged.py            every staged .py file under command_bridge/, tests/ and scripts/

Each file is checked as STAGED (its index content through ruff's stdin), never as it sits in the working tree, so a
partly staged file is judged by what the commit holds. The rules are the repository's own (pyproject.toml [tool.ruff]),
which CI reads too. Ruff runs from the repository's venv, the one the bin/command-bridge shim picks, never from whatever
python started this script: a system ruff of another version can pass what CI's pinned one refuses. Which venv, first
found: CB_HOOK_PYTHON (an interpreter, for a worktree with a venv of its own elsewhere), this checkout's venv/, then the
main checkout's venv/ (a worktree shares it). Exit: 0 clean or nothing to check, 1 a finding (each printed), 2 no venv
with ruff, or a ruff of another version than CI's (the remedy names the version to install), never a silent pass.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

PATHS = ("command_bridge/", "tests/", "scripts/")
"""What CI's Lint step checks (.github/workflows/ci.yml and release.yml): the same three, nothing else."""

RUFF_VERSION = "0.17.6"
"""The ruff CI runs, pinned in pyproject's dev extra (a test holds the two equal), named in the remedy."""

REPO = Path(__file__).resolve().parents[1]

ENV = "CB_HOOK_PYTHON"


def _venv_python(root: Path) -> Path | None:
    for rel in ("venv/Scripts/python.exe", "venv/bin/python"):
        if (root / rel).is_file():
            return root / rel
    return None


def interpreter(repo: Path = REPO) -> Path | None:
    """The python whose ruff lints: CB_HOOK_PYTHON, this checkout's venv, or the main checkout's (a worktree's
    common git dir sits in it). None when there is none: the caller refuses, never falls back to the system python."""
    explicit = os.environ.get(ENV)
    if explicit:
        return Path(explicit) if Path(explicit).is_file() else None
    own = _venv_python(repo)
    if own:
        return own
    common = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            capture_output=True, text=True)
    if common.returncode == 0 and common.stdout.strip():
        return _venv_python(Path(common.stdout.strip()).parent)
    return None


def ruff_version(py: Path) -> str | None:
    """The ruff version `py` runs ("0.17.6"), or None when it has no ruff or cannot start at all (a venv moved or
    half-made). Another version than CI's is refused by the caller: its rules can pass what CI's refuses."""
    try:
        r = subprocess.run([str(py), "-m", "ruff", "--version"], capture_output=True, text=True)
    except OSError:
        return None
    m = re.search(r"\bruff (\d+(?:\.\d+)+)", r.stdout) if r.returncode == 0 else None
    return m.group(1) if m else None


def staged(repo: Path = REPO) -> list[str]:
    """The staged .py files under PATHS, added, copied, modified or renamed: a deleted file has nothing to check."""
    out = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
                         capture_output=True, check=True).stdout.decode("utf-8")
    return [p for p in out.split("\0") if p.endswith(".py") and p.startswith(PATHS)]


def check(path: str, py: Path, repo: Path = REPO) -> tuple[int, str]:
    """ruff on one file's staged content: (exit code, its findings)."""
    blob = subprocess.run(["git", "-C", str(repo), "show", f":{path}"], capture_output=True, check=True).stdout
    r = subprocess.run([str(py), "-m", "ruff", "check", "--output-format", "concise", "--stdin-filename", path, "-"],
                       input=blob, capture_output=True, cwd=repo)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", errors="replace")


def main(repo: Path = REPO) -> int:
    files = staged(repo)
    if not files:
        return 0
    py = interpreter(repo)
    if py is None:
        print(f"ruff_staged: no repo venv to lint with (looked at {ENV}, {repo / 'venv'} and the main checkout's venv); "
              f"make one and pip install ruff=={RUFF_VERSION}, or set {ENV} to an interpreter that has it")
        return 2
    version = ruff_version(py)
    if version is None:
        print(f"ruff_staged: {py} has no ruff: {py} -m pip install ruff=={RUFF_VERSION} (the version CI runs)")
        return 2
    if version != RUFF_VERSION:
        print(f"ruff_staged: {py} has ruff {version}, CI runs {RUFF_VERSION}: {py} -m pip install ruff=={RUFF_VERSION}")
        return 2
    bad = 0
    for f in files:
        code, text = check(f, py, repo)
        if code != 0:
            bad += 1
            print(text.strip())
    if bad:
        print(f"ruff: {bad} staged file(s) with findings; `python -m ruff check --fix <file>` fixes the safe ones")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
