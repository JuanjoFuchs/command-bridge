"""THE COMMIT HOOK LINTS WHAT CI LINTS: a staged Python file under command_bridge/, tests/ or scripts/ with a ruff finding
is refused, judged by what is staged, and nothing else is read. Light: one throwaway git repository in a temp folder, and
ruff (a dev dependency, as in CI)."""
import importlib.util
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ruff_staged.py"
spec = importlib.util.spec_from_file_location("ruff_staged", SCRIPT)
assert spec is not None and spec.loader is not None
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)

BAD = "import sys\nimport os\n\nprint(os, sys)\n"          # I001: an unsorted import block
GOOD = "import os\nimport sys\n\nprint(os, sys)\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # (this test's own python, which has ruff as a dev dependency, stands in for the repo venv; the cases below that
    # are about choosing the venv unset it)
    monkeypatch.setenv(rs.ENV, sys.executable)
    r = tmp_path / "r"
    r.mkdir()
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", "-C", str(r)]
    subprocess.run([*g, "init", "-q"], check=True)
    (r / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["I"]\n', encoding="utf-8")
    for d in ("command_bridge", "tests", "scripts", "docs"):
        (r / d).mkdir()
    return r, g


def stage(repo, rel, text):
    r, g = repo
    (r / rel).write_text(text, encoding="utf-8")
    subprocess.run([*g, "add", rel], check=True)


def test_a_staged_finding_in_a_linted_path_is_refused(repo):
    stage(repo, "command_bridge/a.py", BAD)
    assert rs.main(repo[0]) == 1


def test_a_clean_staged_file_passes(repo):
    stage(repo, "tests/test_a.py", GOOD)
    assert rs.main(repo[0]) == 0


def test_a_file_outside_the_linted_paths_is_not_read(repo):
    stage(repo, "docs/a.py", BAD)
    assert rs.staged(repo[0]) == []
    assert rs.main(repo[0]) == 0


def test_the_staged_content_is_judged_not_the_working_file(repo):
    stage(repo, "scripts/a.py", BAD)
    (repo[0] / "scripts" / "a.py").write_text(GOOD, encoding="utf-8")       # fixed on disk, not staged
    assert rs.main(repo[0]) == 1
    stage(repo, "scripts/b.py", GOOD)
    (repo[0] / "scripts" / "b.py").write_text(BAD, encoding="utf-8")        # broken on disk, clean staged
    subprocess.run([*repo[1], "reset", "-q", "scripts/a.py"], check=True)
    assert rs.main(repo[0]) == 0


def test_the_hook_runs_it_after_the_who_when_check():
    hook = (ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")
    assert hook.index("who_when_check.py --staged") < hook.index("ruff_staged.py")


PYTHON = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"


@pytest.fixture
def venvs(repo, monkeypatch, tmp_path):
    """No override and an empty home: `make(folder, version)` puts a venv there whose ruff is that version (or none)."""
    monkeypatch.delenv(rs.ENV)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    have = {}

    def make(folder, version):
        py = folder / PYTHON
        py.parent.mkdir(parents=True)
        py.write_bytes(b"")
        have[py] = version
        return py

    monkeypatch.setattr(rs, "ruff_version", have.get)
    stage(repo, "command_bridge/a.py", GOOD)
    return make


def test_with_no_venv_it_refuses_never_falling_back_to_the_system_python(repo, venvs, capsys):
    assert rs.interpreter(repo[0])[0] is None
    assert rs.main(repo[0]) == 2
    out = capsys.readouterr().out
    assert f"ruff=={rs.RUFF_VERSION}" in out and f"{repo[0] / 'venv'}: no python there" in out


def test_a_venv_without_cis_ruff_is_passed_over_for_one_that_has_it(repo, venvs, tmp_path):
    """Mutation: stop at the first venv there is, and this goes red."""
    venvs(repo[0] / "venv", None)
    old = venvs(tmp_path / "share" / "venvs" / "command-bridge-a", "0.16.3")
    good = venvs(tmp_path / "share" / "venvs" / "command-bridge-dev", rs.RUFF_VERSION)
    py, lacks = rs.interpreter(repo[0])
    assert py == good
    assert lacks == [f"{repo[0] / 'venv'}: has no ruff", f"{old.parents[1]}: has ruff 0.16.3, CI runs {rs.RUFF_VERSION}"]


def test_the_checkouts_own_venv_comes_first(repo, venvs, tmp_path):
    venvs(tmp_path / "share" / "venvs" / "command-bridge-dev", rs.RUFF_VERSION)
    own = venvs(repo[0] / "venv", rs.RUFF_VERSION)
    assert rs.interpreter(repo[0]) == (own, [])


def test_the_override_is_the_only_place_looked_at(repo, venvs, monkeypatch, tmp_path, capsys):
    venvs(repo[0] / "venv", rs.RUFF_VERSION)
    monkeypatch.setenv(rs.ENV, str(tmp_path / "gone"))
    assert rs.main(repo[0]) == 2
    assert f"{rs.ENV}={tmp_path / 'gone'}: no python there" in capsys.readouterr().out


def test_this_test_runs_with_the_pinned_ruff():
    """Never skipped: ruff is in the pinned dev extra, and a skip would read green while nothing was linted."""
    got = rs.ruff_version(pathlib.Path(sys.executable))
    assert got == rs.RUFF_VERSION, f"{sys.executable} has ruff {got}: pip install ruff=={rs.RUFF_VERSION}"


def test_a_ruff_of_another_version_refuses_with_the_pinned_one(repo, monkeypatch, capsys):
    monkeypatch.setattr(rs, "ruff_version", lambda py: "0.16.3")
    stage(repo, "command_bridge/a.py", GOOD)
    assert rs.main(repo[0]) == 2
    out = capsys.readouterr().out
    assert "0.16.3" in out and f"ruff=={rs.RUFF_VERSION}" in out


def test_the_version_is_read_from_ruffs_own_answer(monkeypatch):
    answers = {"ok": (0, "ruff 0.17.6\n"), "none": (1, ""), "odd": (0, "something else\n")}
    for name, (code, out) in answers.items():
        monkeypatch.setattr(rs.subprocess, "run", lambda *a, code=code, out=out, **k: subprocess.CompletedProcess(a, code, out, ""))
        assert rs.ruff_version(pathlib.Path("py")) == ("0.17.6" if name == "ok" else None), name


def test_the_pinned_ruff_is_the_one_the_hook_names():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    pin = re.search(r'"ruff==([\d.]+)"', pyproject)
    assert pin is not None and pin.group(1) == rs.RUFF_VERSION


def test_the_paths_are_the_ones_ci_lints():
    for wf in ("ci.yml", "release.yml"):
        text = (ROOT / ".github" / "workflows" / wf).read_text(encoding="utf-8")
        assert "ruff check " + " ".join(p.rstrip("/") + "/" for p in rs.PATHS) in text
