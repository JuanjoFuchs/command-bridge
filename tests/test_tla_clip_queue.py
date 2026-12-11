"""The clip queue's TLA+ model (tla/ClipQueue.tla) and the wrapper that runs TLC on it (scripts/tla.py).

The parser is pure and always runs. The model checks need Java and the pinned tla2tools.jar, take a few seconds
each, and skip without Java: they hold the model to what it showed when first run, step 3 of the TLA+ trial.
  - today's design breaks each of JJ's four checked rules (gaps A-D, the same four the randomized checks found);
  - with the five fixes, every rule holds;
  - each fix is needed: switching any one off breaks exactly its rule (E was found by the model, not by step 2).
"""
import hashlib
import importlib.util
import json
import os
import shutil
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


needs_java = pytest.mark.skipif(not shutil.which("java"), reason="TLC needs Java")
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


def _cfg(fixes: dict, store: str = "inflight", fate: str = "cut") -> str:
    # FixG and FixH only change anything with the separate store; on, unless the caller says otherwise.
    fixes = {"FixG": True, "FixH": True, **fixes}
    consts = "\n".join(f"  {k} = {'TRUE' if v else 'FALSE'}" for k, v in fixes.items())
    return (f"SPECIFICATION Spec\nCONSTANTS\n  N = 3\n{consts}\n  Store = \"{store}\"\n  BargeFate = \"{fate}\"\n"
            "CONSTRAINT Bounds\n"
            "INVARIANTS\n  NothingLostUntold\n  NoClipTwice\n  InOrderSaid\n  NothingIntoHim\n")


FIXES = ["FixA", "FixB", "FixC", "FixD", "FixE", "FixF"]
RULE_OF = {"FixA": "NothingLostUntold", "FixB": "NoClipTwice", "FixC": "NothingIntoHim",
           "FixD": "InOrderSaid", "FixE": "InOrderSaid", "FixF": "NothingLostUntold"}


@needs_java
def test_todays_design_breaks_all_four_rules(tmp_path):
    before = sorted(os.listdir(os.path.dirname(SPEC)))
    assert set(_check(_cfg(dict.fromkeys(FIXES, False)), tmp_path).values()) == {"violated"}
    assert sorted(os.listdir(os.path.dirname(SPEC))) == before      # (a violation leaves no _TTrace_ files beside the spec)


@needs_java
def test_with_the_five_fixes_every_rule_holds(tmp_path):
    assert set(_check(_cfg(dict.fromkeys(FIXES, True)), tmp_path).values()) == {"ok"}


@needs_java
@pytest.mark.parametrize("off", FIXES)
def test_each_fix_is_needed_for_its_rule(off, tmp_path):
    got = _check(_cfg({f: f != off for f in FIXES}), tmp_path)
    assert {k for k, v in got.items() if v == "violated"} == {RULE_OF[off]}


# The code keeps a barged or disconnected clip in its own store (state.barged_inflight), not in flight. Modelled that
# way, the model finds gap G itself and one more.
ALL = dict.fromkeys(FIXES, True)


@needs_java
def test_the_separate_store_with_fixes_g_and_h_holds_every_rule(tmp_path):
    assert set(_check(_cfg(ALL, store="separate"), tmp_path).values()) == {"ok"}


@needs_java
@pytest.mark.parametrize("off", ["FixG", "FixH"])
def test_the_separate_store_needs_g_and_h_for_rule_5(off, tmp_path):
    """G: a clip a disconnect left tracked must hold back what comes after it. H: a restart must give a barged clip
    its fate, not the hold, since clips said after it may already have played."""
    got = _check(_cfg({**ALL, off: False}, store="separate"), tmp_path)
    assert {k for k, v in got.items() if v == "violated"} == {"InOrderSaid"}


@needs_java
def test_a_barged_clip_returned_to_its_hold_breaks_rule_5(tmp_path):
    """BARGE_UNHEARD_FATE = "return" plays a clip he barged over after the ones said since, so only "cut" keeps rule 5."""
    got = _check(_cfg(ALL, store="separate", fate="return"), tmp_path)
    assert {k for k, v in got.items() if v == "violated"} == {"InOrderSaid"}
