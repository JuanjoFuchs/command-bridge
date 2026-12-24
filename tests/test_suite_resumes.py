"""scripts/suite.py: a run that is interrupted keeps what it finished, and never calls a cut-off file done."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location("suite_script", Path(__file__).resolve().parent.parent / "scripts/suite.py")
assert SPEC and SPEC.loader
suite = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(suite)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the script stops process groups, which are POSIX")


def child(code: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], start_new_session=True)


def go(files, done, start, why=lambda: None, **kw):
    return suite.run(files, done, workers=2, start=start, save=lambda d: None, why_stop=why, poll_s=0.01,
                     check_s=0.01, **kw)


def test_only_what_is_left_runs_and_a_failure_is_kept():
    started: list[str] = []

    def start(name):
        started.append(name)
        return child(f"raise SystemExit({1 if name == 'b' else 0})")

    done = {"a": 0}
    assert go(["a", "b", "c"], done, start) is None
    assert started == ["b", "c"]
    assert done == {"a": 0, "b": 1, "c": 0}


def test_a_file_cut_off_is_killed_and_not_done():
    live: list[subprocess.Popen] = []

    def start(name):
        live.append(child("import time; time.sleep(60)" if name == "slow" else "pass"))
        return live[-1]

    done: dict[str, int] = {}
    t0 = time.monotonic()
    assert go(["quick", "slow"], done, start, why=lambda: "somebody is talking" if "quick" in done else None)
    assert done == {"quick": 0}
    assert all(p.poll() is not None for p in live)
    assert time.monotonic() - t0 < 20


def test_nothing_starts_while_somebody_talks():
    def start(name):
        raise AssertionError("started")

    assert go(["a"], {}, start, why=lambda: "somebody is talking") == "somebody is talking"


@pytest.mark.parametrize("status,want", [
    ('{"channel_open": true, "muted": false}', True),
    ('{"channel_open": true, "muted": true}', False),
    ('{"channel_open": false, "capturing": true, "muted": false}', False),
    ("not json", False),
])
def test_talking_is_an_open_conversation_unmuted(monkeypatch, status, want):
    monkeypatch.setattr(suite.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, status, ""))
    assert suite.talking() is want


def test_a_server_too_busy_to_answer_counts_as_talking(monkeypatch):
    def slow(*a, **k):
        raise subprocess.TimeoutExpired(a, 20)
    monkeypatch.setattr(suite.subprocess, "run", slow)
    assert suite.talking() is True


def test_a_result_of_changed_code_is_not_kept():
    done: dict[str, int] = {}
    assert go(["a"], done, lambda name: child("pass"), same_code=lambda: False) == "the code changed"
    assert done == {}


@pytest.fixture
def made_up(tmp_path):
    """The script in a made-up repository, and a way to start it there. An empty PATH but for what it needs: no server
    is asked, so a microphone open on this machine doesn't stop the run."""
    repo, bins = tmp_path / "repo", tmp_path / "bin"
    for d in (repo / "scripts", repo / "tests", bins):
        d.mkdir(parents=True)
    (repo / "scripts/suite.py").write_text((suite.ROOT / "scripts/suite.py").read_text())
    (repo / ".gitignore").write_text("__pycache__/\n")
    for tool in ("git", "nice"):
        (bins / tool).symlink_to(shutil.which(tool) or tool)

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)

    def commit(test: str):
        (repo / "tests/test_x.py").write_text(test)
        git("add", ".")
        git("commit", "-qm", "one")

    def begin(out: Path, *files: str) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, str(repo / "scripts/suite.py"), "--out", str(out), *files], text=True,
                                env={"PATH": str(bins), "HOME": str(tmp_path)}, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    git("init", "-q")
    return SimpleNamespace(repo=repo, commit=commit, begin=begin)


def test_the_logs_stay_outside_the_repository(made_up):
    made_up.commit("def test_x(): pass\n")
    out = made_up.repo / "suite-out"
    p = made_up.begin(out)
    p.communicate(timeout=60)
    assert p.returncode == 2 and not out.exists()


def test_a_result_is_used_again_only_for_the_code_it_ran_on(made_up, tmp_path):
    def ran_before() -> int:
        p = made_up.begin(tmp_path / "out")
        said, _ = p.communicate(timeout=60)
        assert p.returncode == 0, said
        return json.loads(said)["ran_before"]

    made_up.commit("def test_x(): pass\n")
    assert [ran_before(), ran_before()] == [0, 1]
    made_up.commit("def test_x(): assert True\n")
    assert ran_before() == 0


def test_a_plain_kill_stops_the_tests_it_started(made_up, tmp_path):
    pid = tmp_path / "pid"
    made_up.commit(f"import os, time\ndef test_x():\n    open({str(pid)!r}, 'w').write(str(os.getpid()))\n"
                   "    time.sleep(60)\n")
    p = made_up.begin(tmp_path / "out")
    until = time.monotonic() + 20
    while not (pid.exists() and pid.read_text()) and time.monotonic() < until:
        time.sleep(0.05)
    child_pid = int(pid.read_text())
    p.terminate()
    p.communicate(timeout=20)
    assert p.returncode == 143
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


MIXED = """import pytest
def test_runs(): pass
@pytest.mark.skip(reason="made-up reason")
def test_not(): pass
"""
CORPUS_ONLY = """import pytest
pytestmark = pytest.mark.skipif(True, reason="needs COMMAND_BRIDGE_VOICE_CORPUS: not in the repo, on Windows or here")
def test_a(): pass
def test_b(): pass
"""
MODULE_ONLY = "import pytest\npytest.importorskip('no_such_module_at_all')\ndef test_a(): pass\n"
ELSEWHERE = "import pytest\n@pytest.mark.skip(reason='the made-up call is Windows only')\ndef test_a(): pass\n"


def said(made_up, out, *files):
    p = made_up.begin(out, *files)
    text, _ = p.communicate(timeout=90)
    return p.returncode, json.loads(text)


def test_a_file_where_nothing_ran_is_named_and_never_passed(made_up, tmp_path):
    for name, text in (("corpus", CORPUS_ONLY), ("module", MODULE_ONLY), ("elsewhere", ELSEWHERE), ("empty", "")):
        (made_up.repo / f"tests/test_{name}.py").write_text(text)
    made_up.commit(MIXED)
    code, got = said(made_up, tmp_path / "out")
    assert code == 3 and got["failed"] == []
    assert got["tests"] == {"passed": 1, "failed": 0, "skipped": 5}
    assert sorted(got["not_proven"]) == ["tests/test_corpus.py", "tests/test_empty.py", "tests/test_module.py"]
    assert got["not_proven"]["tests/test_corpus.py"].startswith("needs COMMAND_BRIDGE_VOICE_CORPUS")
    assert got["not_proven"]["tests/test_module.py"].startswith("could not import 'no_such_module_at_all'")
    assert got["other_system"] == {"tests/test_elsewhere.py": "the made-up call is Windows only"}
    assert got["skipped_because"]["made-up reason"] == 1


def test_the_same_is_said_when_a_run_is_gone_on_with(made_up, tmp_path):
    made_up.commit(CORPUS_ONLY)
    first, again = said(made_up, tmp_path / "out"), said(made_up, tmp_path / "out")
    assert again[1]["ran_before"] == 1
    for code, got in (first, again):
        assert code == 3 and got["tests"]["skipped"] == 2 and list(got["not_proven"]) == ["tests/test_x.py"]


def test_only_the_files_named_run(made_up, tmp_path):
    (made_up.repo / "tests/test_red.py").write_text("def test_a(): assert False\n")
    made_up.commit("def test_x(): pass\n")
    code, got = said(made_up, tmp_path / "out", "tests/test_x.py")
    assert (code, got["files"], got["tests"]["passed"]) == (0, 1, 1)
    code, got = said(made_up, tmp_path / "out")
    assert (code, got["ran_before"], got["failed"], got["tests"]["failed"]) == (1, 1, ["tests/test_red.py"], 1)
    code, got = said(made_up, tmp_path / "out", "tests/test_x.py")
    assert (code, got["failed"]) == (0, []), "another file's failure is not this one's"
    assert made_up.begin(tmp_path / "out", "tests/test_none.py").wait(60) == 2


LEAVES = "def test_a(tmp_path):\n    (tmp_path / 'left').write_text('x')\n    assert {}\n"


def test_a_green_files_temporary_folder_goes_and_a_red_ones_is_kept_and_named(made_up, tmp_path):
    (made_up.repo / "tests/test_red.py").write_text(LEAVES.format(False))
    (made_up.repo / "tests/test_empty.py").write_text("")
    made_up.commit(LEAVES.format(True))
    out = tmp_path / "out"
    code, got = said(made_up, out)
    assert code == 1 and got["tmp_kept"] == [str(out / "tmp/tests_test_red")]
    assert [p.name for p in (out / "tmp").iterdir()] == ["tests_test_red"]
    assert list((out / "tmp/tests_test_red").rglob("left"))
    assert (out / "tests_test_x.xml").exists() and (out / "tests_test_x.log").exists(), "the reports stay"
    (made_up.repo / "tests/test_red.py").write_text(LEAVES.format(True))
    code, got = said(made_up, out)
    assert "tmp_kept" not in got and not (out / "tmp").exists(), "green now, so nothing of it is left"


def test_a_green_files_folder_goes_while_the_rest_still_runs(made_up, tmp_path):
    """A full run must not hold every file's leftovers until its end. The first file, the larger one, is green."""
    (made_up.repo / "tests/test_slow.py").write_text("import time\ndef test_a(tmp_path): time.sleep(60)\n")
    made_up.commit(LEAVES.format(True) + "#" * 200)
    out = tmp_path / "out"
    p = made_up.begin(out, "tests/test_x.py", "tests/test_slow.py")
    try:
        until = time.time() + 30
        while time.time() < until and not (out / "tests_test_slow.log").exists():
            time.sleep(0.05)
        assert (out / "tests_test_x.xml").exists() and not (out / "tmp/tests_test_x").exists()
    finally:
        p.terminate()
        p.wait(20)


def test_a_file_that_dies_is_failed_though_no_test_says_so(made_up, tmp_path):
    made_up.commit("import os\ndef test_x(): os._exit(7)\n")
    code, got = said(made_up, tmp_path / "out")
    assert (code, got["failed"]) == (1, ["tests/test_x.py"])


def test_a_changed_or_new_file_is_other_code(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)
    git("init", "-q")
    (tmp_path / "x.py").write_text("1")
    git("add", "x.py")
    git("commit", "-qm", "one")
    ids = [suite.code_id(tmp_path)]
    (tmp_path / "x.py").write_text("2")
    ids.append(suite.code_id(tmp_path))
    (tmp_path / "new.py").write_text("3")
    ids.append(suite.code_id(tmp_path))
    assert len(set(ids)) == 3 and ids[-1] == suite.code_id(tmp_path)
