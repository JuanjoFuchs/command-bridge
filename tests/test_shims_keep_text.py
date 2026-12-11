"""A brief's or a say's text reaches the CLI byte for byte through the launcher a shell picks.

From PowerShell the `.cmd` shim runs under cmd.exe, which splits the line at `&` and expands `%VAR%` before the batch
file even starts: a brief holding a link with three utm parameters was cut at the first ampersand and the rest RUN as
commands, while the result still said queued. No change inside a .cmd can see that. So `setup` puts an exe launcher
beside it, `bin/command-bridge.exe` (pip's console-script stub, generated and gitignored because it holds this
machine's Python path); by PATHEXT an .exe resolves ahead of the .cmd in cmd.exe and in pwsh, and it needs no cmd.exe
and no execution policy. The .cmd stays as the fallback for a clone where setup has not run; the bash shim passes
"$@" and is checked too.

Run through the real launchers, in an isolated sessions folder with no server: every CLI call records its argv in
`<session>.commands.jsonl` before it reaches a server, so the text the CLI received is read back from there.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from command_bridge import launcher

ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
TEXTS = [
    "see https://x.test/p?utm_source=a&utm_medium=b&utm_campaign=c then send",
    "100% sure ^caret %PATH% and a&b",
    "quotes \"double\" and 'single' & (parens) | pipe > redirect < in",
]
windows = pytest.mark.skipif(os.name != "nt", reason="the .cmd and .exe launchers are Windows'")
needs_pwsh = pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")


@pytest.fixture()
def bindir(tmp_path):
    """A bin folder holding this checkout's .cmd shim and an exe launcher built the way setup builds it."""
    d = tmp_path / "bin"
    d.mkdir()
    shutil.copy(BIN / "command-bridge.cmd", d / "command-bridge.cmd")
    exe = launcher.install(d, ROOT, sys.executable)
    assert exe == d / "command-bridge.exe" and exe.is_file()
    return d


def _received(sessions: pathlib.Path) -> list[str]:
    log = sessions / "main.commands.jsonl"
    if not log.exists():
        return []
    out = []
    for line in log.read_text(encoding="utf-8").splitlines():
        rec = json.loads(line)
        if rec.get("verb") == "brief":
            argv = rec["argv"]
            out.append(" ".join(argv[argv.index("vela") + 1:]))
    return out


def _ps(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _env(sessions: pathlib.Path) -> dict:
    return {**os.environ, "COMMAND_BRIDGE_DIR": str(sessions)}


def _pwsh(script: str, sessions: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(["pwsh", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=120,
                          env=_env(sessions), check=False)


@windows
@needs_pwsh
@pytest.mark.parametrize("text", TEXTS)
def test_from_powershell_the_exe_launcher_is_picked_and_the_text_arrives_byte_for_byte(bindir, tmp_path, text):
    sessions = tmp_path / "s"
    r = _pwsh(f"$env:PATH = {_ps(str(bindir))} + ';' + $env:PATH; "
              f"command-bridge brief --lane vela {_ps(text)} *> $null; (Get-Command command-bridge).Source", sessions)
    assert r.stdout.strip().lower().endswith("command-bridge.exe"), r.stdout + r.stderr
    assert _received(sessions) == [text]


@windows
@needs_pwsh
def test_from_powershell_the_cmd_shim_cuts_the_text_which_is_why_the_exe_exists(bindir, tmp_path):
    """The fault, kept visible: the same call through the .cmd arrives cut at the ampersand."""
    sessions = tmp_path / "s"
    _pwsh(f"& {_ps(str(bindir / 'command-bridge.cmd'))} brief --lane vela {_ps(TEXTS[0])} *> $null", sessions)
    assert _received(sessions) != [TEXTS[0]]


@windows
@needs_pwsh
def test_from_powershell_text_piped_on_stdin_arrives_whole(bindir, tmp_path):
    """The relay form describe recommends: `$msg | command-bridge brief --lane <l> -`."""
    sessions = tmp_path / "s"
    _pwsh(f"$env:PATH = {_ps(str(bindir))} + ';' + $env:PATH; "
          f"{_ps(TEXTS[1])} | command-bridge brief --lane vela - *> $null", sessions)
    log = (sessions / "main.commands.jsonl").read_text(encoding="utf-8")
    assert any(json.loads(line).get("verb") == "brief" for line in log.splitlines())


@windows
def test_from_cmd_exe_quoted_text_reaches_the_exe_whole(bindir, tmp_path):
    """cmd.exe expands %VAR% in its own line before any launcher runs, so a cmd.exe caller quotes and keeps % out
    (describe says: pass such text on stdin). What it hands over quoted arrives whole."""
    sessions = tmp_path / "s"
    text = "see https://x.test/p?a=1&b=2 ^caret (parens) | pipe"
    env = {**_env(sessions), "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    subprocess.run(f'cmd /d /c command-bridge brief --lane vela "{text}" >nul 2>&1', shell=False, env=env,
                   capture_output=True, text=True, timeout=120, check=False)
    assert _received(sessions) == [text]


@pytest.mark.parametrize("text", TEXTS)
def test_from_bash_the_text_arrives_byte_for_byte(tmp_path, text):
    bash = shutil.which("bash") if os.name != "nt" else r"C:\Program Files\Git\bin\bash.exe"
    if not bash or not os.path.exists(bash):
        pytest.skip("no bash")
    sessions = tmp_path / "s"
    env = {**_env(sessions), "PATH": f"{pathlib.Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    subprocess.run([bash, str(BIN / "command-bridge").replace("\\", "/"), "brief", "--lane", "vela", text],
                   capture_output=True, text=True, timeout=120, env=env, check=False)
    assert _received(sessions) == [text]


@windows
def test_the_exe_runs_the_checkout_it_was_built_for_not_whatever_the_venv_installed(tmp_path):
    """pip's stock launcher imports the venv's installed copy, which for a worktree is another checkout. Built against
    a root whose cli.main prints a marker, the exe must print that marker."""
    fake = tmp_path / "checkout"
    (fake / "command_bridge").mkdir(parents=True)
    (fake / "command_bridge" / "__init__.py").write_text("", encoding="utf-8")
    (fake / "command_bridge" / "cli.py").write_text("def main():\n    print('THIS CHECKOUT')\n    return 0\n",
                                                     encoding="utf-8")
    exe = launcher.install(tmp_path / "bin", fake, sys.executable)
    r = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60, check=False)
    assert r.stdout.strip() == "THIS CHECKOUT", r.stdout + r.stderr


@windows
def test_setup_launcher_builds_only_the_exe_and_doctor_then_reads_ok(tmp_path, monkeypatch):
    """`setup --launcher` is what a live checkout runs after the merge, beside a voice session: the exe and nothing
    else. pip and every model download are trapped to fail the test if called."""
    import types as _types

    from command_bridge import cli, download

    def trap(*a, **k):
        raise AssertionError("setup --launcher must not run pip or download a model")
    monkeypatch.setattr(subprocess, "run", trap)
    for name in ("download_voice", "download_asr", "download_voiceprint", "download_turn"):
        monkeypatch.setattr(download, name, trap)
    root = tmp_path / "checkout"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "command-bridge-run.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(cli, "_checkout_root", lambda: root)
    out = cli.cmd_setup(_types.SimpleNamespace(launcher=True, engines_only=False, models_only=False))
    assert out["ok"] is True and [s["step"] for s in out["steps"]] == ["launcher"], out
    exe = root / "bin" / "command-bridge.exe"
    assert exe.is_file()
    assert cli._launcher_check(str(exe), str(root / "bin"))["status"] == "ok"


# ---- describe keeps the stdin line ------------------------------------------------------------------------------------

def test_describe_tells_brief_and_say_to_put_such_text_on_stdin():
    """For good, not only until setup has run: a caller inside cmd.exe has its line cut before any launcher."""
    from command_bridge import cli
    for verb in ("brief", "say"):
        text = json.dumps(cli.DESCRIBE["commands"][verb]["args"]["text"])
        assert "GOES ON STDIN" in text and "command-bridge.exe" in text, verb


# ---- doctor names the launcher ---------------------------------------------------------------------------------------

def _state(check: dict) -> str:
    return check["status"]


def test_doctor_warns_when_the_cmd_is_what_runs(tmp_path):
    from command_bridge import cli
    (tmp_path / "command-bridge.cmd").write_text("@echo off\n", encoding="ascii")
    c = cli._launcher_check(str(tmp_path / "command-bridge.cmd"), str(tmp_path))
    assert c["name"] == "launcher" and _state(c) == "degraded"
    assert "cmd.exe" in c["detail"] and "command-bridge setup" in c["remedy"] and "stdin" in c["remedy"]


@windows
def test_doctor_is_ok_when_the_exe_runs_and_says_when_its_python_is_gone(bindir, tmp_path):
    from command_bridge import cli
    exe = bindir / "command-bridge.exe"
    assert launcher.python_of(exe) == sys.executable
    ok = cli._launcher_check(str(exe), str(bindir))
    assert _state(ok) == "ok" and sys.executable in ok["detail"]
    other = cli._launcher_check(str(bindir / "command-bridge.cmd"), str(bindir))
    assert _state(other) == "degraded" and "resolves to" in other["detail"]
    gone = launcher.install(tmp_path / "gone", ROOT, str(tmp_path / "no-such" / "python.exe"))
    stale = cli._launcher_check(str(gone), str(gone.parent))
    assert _state(stale) == "degraded" and "not there" in stale["detail"]


# ---- where the launcher builder comes from ---------------------------------------------------------------------------
# distlib is a declared Windows dependency, so a fresh install has it; pip's vendored copy is only the fallback for a
# checkout installed before it was declared (pip internals are no interface, and a venv made by uv has no pip at all).

class _Maker:
    pass


def _modules(monkeypatch, distlib: bool, pip: bool) -> None:
    """Make `distlib.scripts` and pip's vendored copy importable or not, each independently."""
    import types
    if distlib:
        pkg, mod = types.ModuleType("distlib"), types.ModuleType("distlib.scripts")
        mod.ScriptMaker = _Maker  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "distlib", pkg)
        monkeypatch.setitem(sys.modules, "distlib.scripts", mod)
    else:
        monkeypatch.setitem(sys.modules, "distlib", None)
        monkeypatch.setitem(sys.modules, "distlib.scripts", None)
    if not pip:
        for name in ("pip", "pip._vendor", "pip._vendor.distlib", "pip._vendor.distlib.scripts"):
            monkeypatch.setitem(sys.modules, name, None)


def test_the_launcher_is_built_with_the_declared_distlib_first(monkeypatch):
    """With both importable, distlib wins: pip's vendored copy is never reached while the declared one is there."""
    _modules(monkeypatch, distlib=True, pip=True)
    assert launcher._script_maker() is _Maker
    _modules(monkeypatch, distlib=True, pip=False)
    assert launcher._script_maker() is _Maker


def test_without_distlib_the_launcher_falls_back_to_pips_copy(monkeypatch):
    pytest.importorskip("pip._vendor.distlib.scripts")
    _modules(monkeypatch, distlib=False, pip=True)
    from pip._vendor.distlib.scripts import ScriptMaker
    assert launcher._script_maker() is ScriptMaker


def test_with_neither_the_launcher_fails_naming_the_install(monkeypatch):
    _modules(monkeypatch, distlib=False, pip=False)
    with pytest.raises(ImportError) as err:
        launcher._script_maker()
    assert "pip install distlib" in str(err.value) or "pip install -e ." in str(err.value)
