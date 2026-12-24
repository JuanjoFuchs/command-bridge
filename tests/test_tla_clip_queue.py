"""The clip queue's TLA+ model (tla/ClipQueue.tla) and the wrapper that runs TLC on it (scripts/tla.py).

The parser is pure and always runs. The model checks need Java and the pinned tla2tools.jar, take a second or two each,
and skip without Java:
  - the server as it is keeps the four rules of his the model checks;
  - each rule of the server's queue is needed: with any one off, the model breaks what it keeps.
tests/test_tla_covered.py says when the server changed after the model was last read against it.
"""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("tla_wrapper", os.path.join(ROOT, "scripts", "tla.py"))
assert _spec and _spec.loader
tla = importlib.util.module_from_spec(_spec)      # loaded by path: the repo's tla/ folder would shadow the name
_spec.loader.exec_module(tla)

VIOLATED = """Starting... (2026-12-01 17:47:44)
Error: Invariant NothingLostUntold is violated.
Error: The behavior up to this point is:
State 1: <Initial predicate>
/\\ inflight = <<>>
/\\ talking = FALSE
State 2: <Say line 65, col 8 to line 68, col 98 of module ClipQueue>
/\\ inflight = <<>>
/\\ talking = FALSE
State 3: <Sweep(1) line 120, col 13 to line 124 of module ClipQueue>
/\\ inflight = <<1>>
/\\ talking = TRUE
55 states generated, 40 distinct states found, 0 states left on queue.
"""

OK = """Model checking completed. No error has been found.
  Estimates of the probability that TLC did not check all reachable states
64,446 states generated, 3,516 distinct states found, 0 states left on queue.
"""


def test_a_violation_comes_back_as_its_invariant_and_the_actions_that_broke_it():
    r = tla.parse(VIOLATED)
    assert r["result"] == "violated" and r["invariant"] == "NothingLostUntold"
    assert r["trace"] == ["Init", "Say", "Sweep(1)"]
    assert r["last_state"] == {"inflight": "<<1>>", "talking": "TRUE"}
    assert (r["states"], r["distinct"]) == (55, 40)


def test_a_clean_run_is_ok_with_its_state_counts():
    r = tla.parse(OK)
    assert r == {"result": "ok", "states": 64446, "distinct": 3516}


def test_anything_else_is_an_error_carrying_tlcs_own_lines():
    r = tla.parse("Parse Error: Encountered \"Beginning of definition\"\nFatal errors while parsing TLA+ spec\n")
    assert r["result"] == "error" and r["error"][0].startswith("Parse Error")


def test_each_reads_every_invariant_in_the_config():
    cfg = "SPECIFICATION Spec\nCONSTRAINT Bounds\nINVARIANTS\n  A1\n  B2\n  C3\n"
    assert tla._invariants(cfg) == ["A1", "B2", "C3"]


needs_java = pytest.mark.skipif(not tla.java(), reason="TLC needs Java")
SPEC = os.path.join(ROOT, "tla", "ClipQueue.tla")


def _check(cfg_text: str, tmp_path) -> dict:
    cfg = tmp_path / "x.cfg"
    cfg.write_text(cfg_text, encoding="utf-8")
    p = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "tla.py"), SPEC, "--config", str(cfg), "--each"],
                       capture_output=True, text=True, timeout=600)
    return _results(p.stdout, p.stderr)


def _results(stdout: str, stderr: str) -> dict:
    """Each rule's result, or a failure saying what tla.py said: its own error, or TLC's on a rule it couldn't check."""
    try:
        rules = json.loads(stdout)["invariants"]
    except (ValueError, KeyError):
        pytest.fail(f"tla.py checked nothing: {stdout.strip()} {stderr.strip()}", pytrace=False)
    broken = {k: v.get("error") for k, v in rules.items() if v["result"] == "error"}
    if broken:
        pytest.fail(f"TLC could not check {broken}", pytrace=False)
    return {k: v["result"] for k, v in rules.items()}


def test_a_failed_check_says_what_tla_py_said():
    with pytest.raises(pytest.fail.Exception, match="jar_mismatch"):
        _results('{"error": "x", "code": "jar_mismatch"}\n', "")
    with pytest.raises(pytest.fail.Exception, match="Traceback"):
        _results("", "Traceback (most recent call last)")
    with pytest.raises(pytest.fail.Exception, match="Unrecognized option"):
        _results(json.dumps({"invariants": {"A": {"result": "error", "error": ["Unrecognized option"]}}}), "")


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """An empty cache, and the release's jar stood in for by b"the jar"."""
    monkeypatch.delenv("TLA2TOOLS_JAR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(tla, "SHA256", hashlib.sha256(b"the jar").hexdigest())
    return tmp_path / "command-bridge" / "tla"


def _serve(monkeypatch, got: bytes) -> None:
    def retrieve(url, to):
        with open(to, "wb") as f:
            f.write(got)
    monkeypatch.setattr(tla.urllib.request, "urlretrieve", retrieve)


def test_the_jar_is_downloaded_once_and_kept_under_its_version(cache, monkeypatch):
    _serve(monkeypatch, b"the jar")
    path = tla.ensure_jar()
    assert path == str(cache / f"tla2tools-{tla.VERSION}.jar") and os.listdir(cache) == [os.path.basename(path)]
    _serve(monkeypatch, b"another")
    assert tla.ensure_jar() == path               # (kept: not fetched again)


def test_a_download_with_another_hash_is_refused_and_not_kept(cache, monkeypatch):
    _serve(monkeypatch, b"another")
    with pytest.raises(tla.JarError) as e:
        tla.ensure_jar()
    assert e.value.args[0]["code"] == "jar_mismatch" and os.listdir(cache) == []


def test_a_kept_jar_with_another_hash_is_refused(cache, monkeypatch):
    cache.mkdir(parents=True)
    (cache / f"tla2tools-{tla.VERSION}.jar").write_bytes(b"another")
    with pytest.raises(tla.JarError) as e:
        tla.ensure_jar()
    assert e.value.args[0]["code"] == "jar_mismatch"


def test_no_network_is_an_error_of_its_own_and_keeps_nothing(cache, monkeypatch):
    def none(url, to):
        raise OSError("no route")
    monkeypatch.setattr(tla.urllib.request, "urlretrieve", none)
    with pytest.raises(tla.JarError) as e:
        tla.ensure_jar()
    assert e.value.args[0]["code"] == "jar_download" and os.listdir(cache) == []


def test_a_jar_error_is_printed_as_json_and_is_no_violation(cache, monkeypatch, capsys):
    _serve(monkeypatch, b"another")
    monkeypatch.setattr(tla.shutil, "which", lambda _: "java")
    monkeypatch.setattr(sys, "argv", ["tla.py", SPEC, "--config", "x.cfg"])
    assert tla.main() == 2
    assert json.loads(capsys.readouterr().out)["code"] == "jar_mismatch"


CODE = open(os.path.join(ROOT, "tla", "ClipQueueCode.cfg"), encoding="utf-8").read()


def _cfg(rules: list[str], **changed: str) -> str:
    """The server as it is (ClipQueueCode.cfg), with these constants changed and only these invariants checked."""
    text = CODE
    for name, value in changed.items():
        text, n = re.subn(rf"^(  {name} = ).*$", rf"\g<1>{value}", text, flags=re.M)
        assert n == 1, name
    return text[:text.index("INVARIANTS")] + "INVARIANTS\n" + "".join(f"  {r}\n" for r in rules)


RULES = tla._invariants(CODE)
RULE_OF = {"FixA": "NothingLostUntold", "FixB": "NoClipTwice", "FixR": "NoClipTwice",
           "FixC": "NothingIntoHim", "FixD": "InOrderSaid", "FixE": "HoldInOrder",
           "FixF": "NothingLostUntold", "FixG": "NonePassesDropped", "FixH": "CutStaysCut", "FixI": "InOrderSaid",
           "FixJ": "InOrderSaid", "FixK": "NothingLostUntold", "FixL": "NoClipTwice", "FixM": "InOrderSaid",
           "FixN": "InOrderSaid", "FixO": "NothingLostUntold", "FixP": "InOrderSaid",
           "FixQ": "HoldInOrder", "FixS": "NonePassesDropped"}
"""Each rule of the server's queue, and what it keeps: switched off, the model breaks that."""


@needs_java
def test_the_server_as_it_is_keeps_every_rule(tmp_path):
    """One search for all the rules, not one each: it stops at the first that breaks, and names it with its trace."""
    cfg = tmp_path / "x.cfg"
    cfg.write_text(_cfg(RULES), encoding="utf-8")
    p = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "tla.py"), SPEC, "--config", str(cfg)],
                       capture_output=True, text=True, timeout=600)
    run = json.loads(p.stdout).get("run", {})
    assert run.get("result") == "ok", (run.get("invariant"), run.get("trace"), run.get("error"), p.stdout[:500], p.stderr[:500])


@needs_java
@pytest.mark.parametrize("off", RULE_OF)
def test_each_rule_of_the_queue_is_needed(off, tmp_path):
    before = sorted(os.listdir(os.path.dirname(SPEC)))
    assert _check(_cfg([RULE_OF[off]], **{off: "FALSE"}), tmp_path) == {RULE_OF[off]: "violated"}
    assert sorted(os.listdir(os.path.dirname(SPEC))) == before      # (a violation leaves no _TTrace_ files beside the spec)


@needs_java
@pytest.mark.parametrize("assumed", ["Prompt", "OneFault"])
def test_each_thing_the_model_assumes_is_a_real_limit(assumed, tmp_path):
    """The order he hears depends on both. One that stops mattering should be taken out, not kept."""
    assert _check(_cfg(["InOrderSaid"], **{assumed: "FALSE"}), tmp_path) == {"InOrderSaid": "violated"}


@needs_java
def test_the_model_can_play_every_clip(tmp_path):
    """Or the rules would hold because nothing ever plays."""
    assert _check(_cfg(["NotAllHeard"]), tmp_path) == {"NotAllHeard": "violated"}


@needs_java
def test_the_drawing_of_a_clips_life_shows_no_lost_clip_and_every_way_it_ends():
    p = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "tla_clip_diagram.py"), "--config",
                        os.path.join(ROOT, "tla", "ClipQueueCode.cfg"), "--n", "1"], capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr
    stages = set(re.findall(r'state "([^"]+)"', p.stdout))
    assert {"heard", "cut, reported", "waiting for a player", "on its way back", "held", "in flight"} <= stages
    assert not {"LOST, nobody told", "heard twice"} & stages


def test_every_switch_of_the_model_is_checked_and_on_in_the_servers_config():
    switches = dict(re.findall(r"^  (Fix\w) = (\w+)$", CODE, re.M))
    assert set(switches.values()) == {"TRUE"}
    assert set(switches) == set(RULE_OF)
    assert set(switches) == set(re.findall(r"^(?:CONSTANTS.*)?\s+(Fix\w),", open(SPEC, encoding="utf-8").read(), re.M))


def test_java_is_found_on_path_or_unpacked_in_the_home_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("TLA_JAVA", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(tla.shutil, "which", lambda _: None)
    assert tla.java() is None
    for name in ("jdk-9", "jdk-17"):
        (tmp_path / ".local/opt" / name / "bin").mkdir(parents=True)
        (tmp_path / ".local/opt" / name / "bin/java").touch()
    assert "jdk-17" in (tla.java() or "")
    monkeypatch.setattr(tla.shutil, "which", lambda _: "/usr/bin/java")
    assert tla.java() == "/usr/bin/java"
    monkeypatch.setenv("TLA_JAVA", "/x/java")
    assert tla.java() == "/x/java"
