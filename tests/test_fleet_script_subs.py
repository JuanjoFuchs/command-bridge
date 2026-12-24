"""A WORD TYPED AFTER A SCRIPT IS HIS, NEVER ITS SUBCOMMAND BY ITS PLACE ALONE. A script's word is its subcommand only when the script's own text declares it as a verb (declared.py, the
rule Tokens Not Included's gatherer follows) or the tools table names the script. Pure: scripts are written to tmp."""
import os
import sys

import pytest

from command_bridge import declared, fleet
from command_bridge.fleet import normalize_command as nc

WORD = "hedgehog"


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "notes.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\nsub = p.add_subparsers()\nsub.add_parser('search')\n"
        "sub.add_parser(\"status\")\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "import typer\napp = typer.Typer()\n@app.command()\ndef sync_all():\n    pass\n@app.command(\"prime\")\n"
        "def p():\n    pass\n", encoding="utf-8")
    (tmp_path / "watch.js").write_text(
        "const verb = process.argv[2];\nswitch (verb) {\n  case \"poll\": break;\n}\nif (process.argv[2] === \"tail\") {}\n",
        encoding="utf-8")
    (tmp_path / "grid.ps1").write_text("switch ($args[0]) {\n  'relaunch' { }\n}\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("line", [f"python watcher.py {WORD}", f"node watcher.js {WORD}",
                                  f"python tools/long_eval.py {WORD}", f"pwsh -File grid.ps1 {WORD}",
                                  f"bash run.sh {WORD}", f"./deploy.sh {WORD}"])
def test_a_lowercase_word_after_a_script_never_becomes_its_subcommand(line, repo):
    assert WORD not in repr(nc(line)) and WORD not in repr(nc(line, str(repo)))


@pytest.mark.parametrize("line,script,verb", [
    ("python tools/notes.py search", "notes.py", "search"),
    ("python tools/notes.py status --all", "notes.py", "status"),
    ("python app.py sync-all", "app.py", "sync-all"),
    ("python app.py prime", "app.py", "prime"),
    ("node watch.js poll", "watch.js", "poll"),
    ("node watch.js tail", "watch.js", "tail"),
    ("pwsh -NoProfile -File grid.ps1 relaunch", "grid.ps1", "relaunch"),
])
def test_a_verb_the_script_declares_is_still_its_subcommand(repo, line, script, verb):
    assert nc(line, str(repo)) == [(script, verb)]


@pytest.mark.parametrize("line", ["python tools/notes.py hedgehog", "python app.py hedgehog",
                                  "node watch.js hedgehog"])
def test_a_word_the_same_script_does_not_declare_is_nothing(repo, line):
    assert WORD not in repr(nc(line, str(repo)))


def test_never_a_flag_value_only_the_word_right_after_the_script(repo):
    assert nc(f"python tools/notes.py --who {WORD}", str(repo)) == [("notes.py", None)]
    assert nc("python tools/notes.py --mode search", str(repo)) == [("notes.py", None)], "even a declared verb"


def test_a_typed_word_in_capitals_is_never_a_verb(repo):
    assert nc("python tools/notes.py Search", str(repo)) == [("notes.py", None)]


def test_the_script_is_found_through_a_cd_earlier_on_the_line(repo, tmp_path_factory):
    elsewhere = str(tmp_path_factory.mktemp("elsewhere"))
    assert nc(f"cd {repo} && python tools/notes.py search", elsewhere) == [("notes.py", "search")]
    assert nc("cd tools && python notes.py search", str(repo)) == [("notes.py", "search")], "a relative cd"
    assert nc("python tools/notes.py search", elsewhere) == [("notes.py", None)], "not there: nothing declared"


def test_a_script_that_isnt_there_or_with_no_folder_declares_nothing(repo):
    assert nc("python gone.py search", str(repo)) == [("gone.py", None)]
    assert nc("python tools/notes.py search") == [("notes.py", None)], "a relative script with no folder"
    assert nc(f"python {repo / 'tools' / 'notes.py'} search") == [("notes.py", "search")], "an absolute one is found"


@pytest.mark.parametrize("path", ["\\\\host\\share\\notes.py", "//host/share/notes.py",
                                  "\\\\?\\UNC\\host\\share\\notes.py", "\\\\.\\pipe\\x.py"])
def test_a_network_path_is_never_opened(monkeypatch, path):
    opened = []

    def refuse(p, *a, **k):
        opened.append(p)
        raise OSError("touched")
    for name in ("stat", "lstat"):
        monkeypatch.setattr(declared.os, name, refuse)
    monkeypatch.setattr("builtins.open", refuse)
    assert nc(f"python {path} search") == [("notes.py" if "notes" in path else "x.py", None)]
    assert opened == [], "not stat-ed, lstat-ed or opened"
    assert declared.is_network(path)


@pytest.mark.skipif(sys.platform != "win32", reason="mapped drives are a Windows thing")
def test_a_mapped_network_drive_is_never_opened(monkeypatch):
    monkeypatch.setattr(declared.ctypes.windll.kernel32, "GetDriveTypeW", lambda root: 4, raising=False)
    assert declared.is_network("Z:\\tools\\notes.py")
    assert not declared.declares("Z:\\tools\\notes.py", "search", None)


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters are a Windows thing")
def test_a_drive_whose_type_cannot_be_read_counts_as_network(monkeypatch):
    def broken(root):
        raise OSError("no drive type")
    monkeypatch.setattr(declared.ctypes.windll.kernel32, "GetDriveTypeW", broken, raising=False)
    assert declared.is_network("Q:\\tools\\notes.py"), "fails closed"


@pytest.mark.skipif(sys.platform != "win32", reason="a junction needs Windows")
def test_a_script_reached_through_a_link_declares_nothing(repo, tmp_path_factory):
    """A local junction (or symlink) can point into a share, and resolving it opens its target: any link on the path
    makes the script declare nothing, read without following it."""
    import _winapi
    linked = tmp_path_factory.mktemp("links") / "via"
    _winapi.CreateJunction(str(repo), str(linked))
    assert nc("python tools/notes.py search", str(repo)) == [("notes.py", "search")], "the real folder"
    assert nc("python tools/notes.py search", str(linked)) == [("notes.py", None)], "the same script through a junction"
    assert declared.through_link(str(linked / "tools" / "notes.py"))
    assert not declared.through_link(str(repo / "tools" / "notes.py"))


def _spy(monkeypatch):
    """Every path lstat, stat or open is asked for, in order."""
    seen: list = []
    real_lstat, real_stat = os.lstat, os.stat
    monkeypatch.setattr(declared.os, "lstat", lambda p, *a, **k: seen.append(("lstat", str(p))) or real_lstat(p))
    monkeypatch.setattr(declared.os, "stat", lambda p, *a, **k: seen.append(("stat", str(p))) or real_stat(p, *a, **k))
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: seen.append(("open", str(p))) or real_open(p, *a, **k))
    return seen


def test_the_walk_starts_at_the_root_and_goes_down_one_folder_at_a_time(repo, monkeypatch):
    """An lstat of a deeper path passes through every folder above it, so each folder is read before anything below."""
    declared._cache.clear()
    seen = _spy(monkeypatch)
    assert declared.declares(str(repo / "tools" / "notes.py"), "search", None)
    walked = [p for op, p in seen if op == "lstat"]
    target = os.path.abspath(str(repo / "tools" / "notes.py"))
    assert walked[-1] == target and len(walked) == len(target.rstrip("\\/").split(os.sep)) - 1, walked
    assert all(walked[i + 1].startswith(walked[i]) and len(walked[i + 1]) > len(walked[i])
               for i in range(len(walked) - 1)), "root down, one component each"
    first_other = next(i for i, (op, _) in enumerate(seen) if op != "lstat")
    assert first_other == len(walked), "nothing is stat-ed or opened before the walk is done"


@pytest.mark.skipif(sys.platform != "win32", reason="a junction needs Windows")
def test_nothing_below_a_junction_is_ever_touched(repo, tmp_path_factory, monkeypatch):
    import _winapi
    linked = tmp_path_factory.mktemp("links") / "via"
    _winapi.CreateJunction(str(repo), str(linked))
    declared._cache.clear()
    seen = _spy(monkeypatch)
    assert not declared.declares(str(linked / "tools" / "notes.py"), "search", None)
    junction = os.path.abspath(str(linked))
    assert [p for _, p in seen if p.startswith(junction + os.sep)] == [], seen
    assert seen[-1] == ("lstat", junction), "the junction itself is the last thing read"


def test_a_script_the_tools_table_names_keeps_any_word():
    """The table is his own: a script named there is a tool whose words are its stations (herdr.py is `herdr`), so it keeps
    the word after it whatever it is. Name only a script whose first word is always a verb."""
    assert nc("python scripts/herdr.py pane list") == [("herdr", "pane")]
    assert nc(f"python scripts/herdr.py {WORD}") == [("herdr", WORD)]


@pytest.mark.parametrize("spec005", [False, True])
def test_the_command_boxes_read_a_calls_script_from_its_own_folder(repo, spec005):
    """The command boxes come from the session log, and each tool call carries the folder it ran in."""
    import datetime as dt
    import json
    now = dt.datetime.now(dt.timezone.utc)
    st = {"files": {}, "counts": fleet._blank_counts(), "last": None, "since": None}
    for i, c in enumerate(["python tools/notes.py search", f"python tools/notes.py {WORD}"]):
        fleet._ingest_line(json.dumps({"timestamp": now.isoformat(), "cwd": str(repo), "message": {"content": [
            {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": c}}]}}), st,
            now - dt.timedelta(hours=1), spec005=spec005)
    keys = set(st.get("cmds", {}))
    assert "notes.py search" in keys and "notes.py" in keys
    assert not any(WORD in k for k in keys) and WORD not in json.dumps(st.get("cmds"), default=str)
