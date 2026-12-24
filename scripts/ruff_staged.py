"""The commit hook's lint: ruff on what this commit stages, with the paths, rules and ruff version CI lints with, so a
commit that would turn CI's Lint step red is refused here instead of after a push.

    python scripts/ruff_staged.py            every staged .py file under command_bridge/, tests/ and scripts/

Each file is checked as STAGED (its index content through ruff's stdin), never as it sits in the working tree, so a
partly staged file is judged by what the commit holds. The rules are the repository's own (pyproject.toml [tool.ruff]),
which CI reads too. It finds its own ruff: the first venv holding the very version CI runs, since another can pass what
CI's refuses. In order: this checkout's venv/, the main checkout's (a worktree shares it), then any `command-bridge*` venv
in ~/.local/share/venvs. CB_HOOK_PYTHON, a python, overrides them all. Exit: 0 clean or nothing to check, 1 a finding (each
printed), 2 no such ruff, naming what each place lacks, never a silent pass.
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


def _python(venv: Path) -> Path | None:
    for rel in ("Scripts/python.exe", "bin/python"):
        if (venv / rel).is_file():
            return venv / rel
    return None


def places(repo: Path = REPO) -> list[tuple[str, Path | None]]:
    """Where a ruff may be, in order: (the place, its python or None). CB_HOOK_PYTHON alone when it is set."""
    explicit = os.environ.get(ENV)
    if explicit:
        return [(f"{ENV}={explicit}", Path(explicit) if Path(explicit).is_file() else None)]
    venvs = [repo / "venv"]
    common = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            capture_output=True, text=True)
    if common.returncode == 0 and common.stdout.strip():
        venvs.append(Path(common.stdout.strip()).parent / "venv")
    shared = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "venvs"
    venvs += sorted(shared.glob("command-bridge*")) or [shared / "command-bridge-dev"]
    return [(str(v), _python(v)) for v in dict.fromkeys(venvs)]


def interpreter(repo: Path = REPO) -> tuple[Path | None, list[str]]:
    """(the first python with CI's ruff, what each place before it lacks). The system's python is never a place."""
    lacks = []
    for place, py in places(repo):
        version = ruff_version(py) if py else None
        if py and version == RUFF_VERSION:
            return py, lacks
        lacks.append(f"{place}: " + ("no python there" if py is None else
                                     f"has ruff {version}, CI runs {RUFF_VERSION}" if version else "has no ruff"))
    return None, lacks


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
    py, lacks = interpreter(repo)
    if py is None:
        print("ruff_staged: this commit was not linted, so it is refused. Looked for ruff in:")
        for line in lacks:
            print(f"  {line}")
        print(f"Install it in one of them, `<its python> -m pip install ruff=={RUFF_VERSION}`, or set {ENV} to a python "
              "that has it.")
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
