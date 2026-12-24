"""How Command Bridge asks git: five subcommands that read, each with the same settings and environment."""
import ast
import os
import pathlib
import subprocess

import pytest

from command_bridge import gitruns


@pytest.fixture
def started(monkeypatch):
    """What `run` would start: (arguments, environment) of each git, none of them started."""
    seen = []

    def counted(args, *, env, **_kw):
        seen.append((args, env))
        return subprocess.CompletedProcess(args, 0, f"command\0{gitruns.HEEDED}\0", "")
    monkeypatch.setattr(gitruns, "counted", counted)
    return seen


def test_five_subcommands_and_no_more():
    assert set(gitruns.READS) == {"config", "ls-files", "rev-parse", "status", "diff"}


@pytest.mark.parametrize("sub", sorted(gitruns.READS))
def test_every_call_gets_the_same_settings_and_environment(started, monkeypatch, tmp_path, sub):
    monkeypatch.setenv("GIT_DIR", "elsewhere")
    monkeypatch.setenv("GIT_PAGER", "less")
    gitruns.run(["git", "-C", str(tmp_path), sub, "--x"], capture_output=True)
    assert started and gitruns.subcommand(started[-1][0]) == sub
    for args, env in started:                             # (a status or a diff asks for the filters first)
        settings = [args[i + 1] for i, a in enumerate(args) if a == "-c"]
        assert settings == ["core.fsmonitor=false", "core.hooksPath=/dev/null", "safe.bareRepository=explicit"]
        assert {k: env[k] for k in ("GIT_ALLOW_PROTOCOL", "GIT_NO_LAZY_FETCH", "GIT_OPTIONAL_LOCKS",
                                    "GIT_TERMINAL_PROMPT")} == {
            "GIT_ALLOW_PROTOCOL": "none", "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
        assert "GIT_DIR" not in env and "GIT_PAGER" not in env, "none of the caller's own"
        assert env["PATH"] == os.environ["PATH"]


def test_a_status_and_a_diff_get_their_own_flags(started, tmp_path):
    for sub in ("status", "diff"):
        gitruns.run(["git", "-C", str(tmp_path), sub, "--x"], capture_output=True)
        args = started[-1][0]
        at = args.index(sub)
        assert tuple(args[at + 1:]) == (*gitruns.READS[sub], "--x")
    assert gitruns.READS["status"] == ("--ignore-submodules=dirty",)
    assert gitruns.READS["diff"] == ("--no-ext-diff", "--no-textconv", "--submodule=short", "--ignore-submodules=dirty")


def test_a_subcommand_nobody_reviewed_is_refused():
    with pytest.raises(ValueError):
        gitruns.run(["git", "-C", "d", "fetch"])


def test_no_other_module_starts_git():
    """A list that begins with "git" is a command: every one in the package is the first argument of gitruns.run."""
    root = pathlib.Path(gitruns.__file__).parent
    found, outside = 0, []
    for path in sorted(root.rglob("*.py")):
        if path.name == "gitruns.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        through = {id(c.args[0]) for c in ast.walk(tree) if isinstance(c, ast.Call) and c.args
                   and ast.unparse(c.func) == "gitruns.run"}
        found += len(through)
        for n in ast.walk(tree):
            if isinstance(n, (ast.List, ast.Tuple)) and n.elts:
                first = n.elts[0]
                named = first.value if isinstance(first, ast.Constant) else None
                if named in ("git", "git.exe") and id(n) not in through:
                    outside.append(f"{path.name}:{n.lineno}")
            if isinstance(n, ast.Call) and ast.unparse(n.func).endswith("which") and n.args \
                    and isinstance(n.args[0], ast.Constant) and n.args[0].value == "git":
                outside.append(f"{path.name}:{n.lineno}")
    assert found >= 6 and not outside, outside
