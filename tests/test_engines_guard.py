"""The engines that hear him fail loud too: what he relies on but is broken refuses to start; a soft fallback is said.

magnus, on the design (procyon/design-engine-guards): "(1) voiceprint set up but broken =
refuse to start (security gate); (2) soft fallbacks (Whisper instead of Parakeet, GPU to CPU) = one alert per start. The
broken install that loses his first word counts as broken = refuse." The speaking voice has refused
(tests/test_engines_fail_loud.py); before this, the transcriber picked whisper in silence, a broken one failed at his
first word, and a voiceprint that couldn't load quietly turned off the stranger veto.
"""
import json
import sys
import time
import types

import pytest

from command_bridge import alerts, cli, config, degraded, server, voiceprint


def _clean():
    """Every test here starts and ENDS with no engine noted: `degraded` is module state, and an engine one test noted
    (with a made-up `since` of 1.0) stayed untold, so the next heartbeat pass anywhere in the suite told it, and its
    alert failed on that epoch. A plain generator, so a test below can hold the fixture to it."""
    degraded.reset()
    yield
    degraded.reset()


@pytest.fixture(autouse=True)
def _no_engine_left_degraded():
    yield from _clean()


def test_an_engine_a_test_notes_is_gone_when_the_test_ends():
    around = _clean()
    next(around)
    degraded.note("transcriber GPU", "the CPU", "a made-up reason", now=1.0)
    next(around, None)
    assert degraded.view() == [], "an engine noted here would reach the next heartbeat pass in the suite"


@pytest.mark.parametrize("epoch", [0.0, 1.0, -1.0, 1e20, float("nan")])
def test_an_alerts_time_never_raises_whatever_the_epoch(epoch):
    """`since` is display text: Windows refuses local time for an epoch near 1970, and an alert must not die of it."""
    assert isinstance(alerts._iso(epoch), str)


def _serve(monkeypatch, tmp_path, capsys, *, model: str | None = "parakeet-dir", sherpa=True, sherpa_error=None,
           whisper=True,
           whisper_error=None, forced="", enrolled=False, titanet=True):
    """cmd_serve with every engine stood in for: kokoro off the table (backend none), the rest as given."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_ASR", forced)
    monkeypatch.setattr(config, "tts_backend", lambda: "none")
    monkeypatch.setattr(config, "parakeet_dir", lambda: model)
    mods = {"sherpa_onnx": sherpa, "faster_whisper": whisper}
    monkeypatch.setattr(config, "have_module", lambda name: mods.get(name, True))
    errors = {"sherpa_onnx": sherpa_error, "faster_whisper": whisper_error}
    monkeypatch.setattr(config, "module_import_error", lambda *names: next(
        (errors[n] for n in names if errors.get(n)), None))
    if enrolled:
        (tmp_path / "voiceprints.json").write_text(json.dumps(
            {"version": 1, "speakers": {config.owner_name(): {"profiles": {"phone": {"n": 30}}}}}), encoding="utf-8")
    monkeypatch.setattr(voiceprint.Embedder, "available", property(lambda self: titanet))
    ran, wrote = [], []
    monkeypatch.setattr(server, "run", lambda **kw: ran.append(kw))
    monkeypatch.setattr(cli, "write_runtime", lambda *a, **kw: wrote.append(a))
    degraded.reset()
    args = types.SimpleNamespace(session="s", host="127.0.0.1", port=1, token="t", no_wake_gate=False,
                                 lan=False, wake=None)
    code = None
    try:
        cli.cmd_serve(args)
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr().out
    first = out.strip().splitlines()[0] if out.strip() else ""
    printed: dict = json.loads(first) if first.startswith("{") else {}
    return code, printed, ran, wrote


# ------------------------------------------------------------------------- (1) broken = refuse to start
@pytest.mark.parametrize("setup,says", [
    ({"sherpa": False}, "sherpa-onnx is not importable"),                     # the model on disk, no runtime
    ({"sherpa_error": "OSError: DLL load failed"}, "won't import"),           # found, but won't load
    ({"model": None, "forced": "parakeet"}, "no Parakeet model"),             # named, not there
    ({"model": None, "whisper_error": "ImportError: ctranslate2"}, "faster-whisper"),   # whisper is the engine
    ({"model": None, "whisper": False}, "faster-whisper is not importable"),  # mizar M4: absent, not just broken
])
def test_a_transcriber_set_up_but_broken_refuses_to_start(monkeypatch, tmp_path, capsys, setup, says):
    """The broken install used to start, and his first word was the one that failed."""
    code, out, ran, wrote = _serve(monkeypatch, tmp_path, capsys, **setup)
    assert code == 1 and out["code"] == "asr_unavailable", out
    assert says in out["error"], out["error"]
    assert not ran and not wrote, "a refused serve starts nothing and leaves no runtime file"


def test_the_transcriber_refusal_names_the_interpreter(monkeypatch, tmp_path, capsys):
    _, out, _, _ = _serve(monkeypatch, tmp_path, capsys, sherpa=False)
    assert sys.executable in out["error"]


@pytest.mark.parametrize("setup,says", [
    ({"titanet": False}, "voiceprint model is missing"),
    ({"sherpa_error": "OSError: DLL load failed"}, "won't import"),
    ({"sherpa": False}, "sherpa-onnx is not importable"),                  # mizar M1: absent, not just broken
])
def test_his_voiceprint_set_up_but_broken_refuses_to_start(monkeypatch, tmp_path, capsys, setup, says):
    """The security gate: with no embedder the stranger veto never fires, so anyone in the window counts as him.
    (The sherpa cases leave the transcriber on whisper, so the voiceprint is what refuses.)"""
    asr = {"model": None} if ("sherpa_error" in setup or "sherpa" in setup) else {}
    code, out, ran, _ = _serve(monkeypatch, tmp_path, capsys, enrolled=True, **asr, **setup)
    assert code == 1 and out["code"] == "voiceprint_unavailable", out
    assert says in out["error"] and not ran


def test_not_enrolled_it_serves_without_a_voiceprint(monkeypatch, tmp_path, capsys):
    """Nothing to protect yet: a fresh install is not held to a voiceprint it never had."""
    code, _, ran, _ = _serve(monkeypatch, tmp_path, capsys, enrolled=False, titanet=False)
    assert code is None and len(ran) == 1


def test_everything_loading_it_serves(monkeypatch, tmp_path, capsys):
    code, _, ran, wrote = _serve(monkeypatch, tmp_path, capsys, enrolled=True)
    assert code is None and len(ran) == 1 and len(wrote) == 1
    assert degraded.news() == [], "Parakeet set up and loading: nothing to say"


def _plant(monkeypatch, tmp_path, name, body):
    pkg = tmp_path / "planted" / name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(body, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path / "planted"))
    for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        monkeypatch.delitem(sys.modules, mod)


def test_a_sherpa_that_is_found_but_wont_import_is_caught_for_real(monkeypatch, tmp_path):
    """No stand-in for the import itself: a package find_spec finds, whose import raises (as a broken DLL does)."""
    _plant(monkeypatch, tmp_path, "sherpa_onnx", "raise OSError('DLL load failed while importing _sherpa_onnx')")
    monkeypatch.setenv("COMMAND_BRIDGE_ASR", "")
    monkeypatch.setattr(config, "parakeet_dir", lambda: "parakeet-dir")
    assert config.have_module("sherpa_onnx")
    reason = config.asr_cannot_start()
    assert reason and "won't import" in reason and "DLL load failed" in reason and sys.executable in reason


# ------------------------------------------------------------------ (2) a soft fallback = one alert per start
def test_whisper_in_parakeets_place_serves_and_is_noted(monkeypatch, tmp_path, capsys):
    code, _, ran, _ = _serve(monkeypatch, tmp_path, capsys, model=None)
    assert code is None and len(ran) == 1
    [d] = degraded.news()
    assert (d["engine"], d["fallback"]) == ("transcriber", "whisper") and "no Parakeet model" in d["why"]


def test_whisper_named_by_him_is_no_fallback(monkeypatch, tmp_path, capsys):
    _serve(monkeypatch, tmp_path, capsys, model=None, forced="whisper")
    assert degraded.news() == []


class _State:
    def __init__(self, liaisons, session="s"):
        self.liaisons, self.teams, self.session = liaisons, None, session


def test_a_fallback_is_told_once_to_the_liaison_that_speaks_to_him(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    degraded.reset()
    queued = []
    monkeypatch.setattr(server, "queue_alerts", lambda state, new: queued.extend(new))
    # (a real recent time: Windows can't format an epoch near 1970 in local time, OSError 22)
    degraded.note("transcriber GPU", "the CPU", "cudnn64_9.dll not found", now=time.time() - 60)
    nobody = _State({})
    server._tell_engine_degraded([nobody])
    assert queued == [] and degraded.news(), "no liaison on: kept, and asked again next pass"
    lead = _State({"vela": ["procyon"]})
    server._tell_engine_degraded([lead])
    assert [(a["kind"], a["lead"], a["engine"], a["fallback"]) for a in queued] == [
        ("engine_degraded", "vela", "transcriber GPU", "the CPU")]
    assert "cudnn64_9.dll" in queued[0]["text"] and queued[0]["next"]
    server._tell_engine_degraded([lead])
    assert len(queued) == 1, "once per start"
    stamps = [json.loads(line) for line in (tmp_path / "s.timing.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [s["engine"] for s in stamps if s.get("stage") == "engine_degraded"] == ["transcriber GPU"]


def test_status_names_each_engine_on_a_fallback(monkeypatch, tmp_path):
    """mizar M10: status carries `engines_degraded`, told or not, so a lead reading status sees it without the alert."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    degraded.reset()
    st = server.TunnelState("guard", token=None, gate_enabled=True)
    assert st.snapshot()["engines_degraded"] == []
    degraded.note("transcriber", "whisper", "no Parakeet model in models", now=time.time() - 5)
    degraded.told(["transcriber"])
    [d] = st.snapshot()["engines_degraded"]
    assert (d["engine"], d["fallback"], d["told"]) == ("transcriber", "whisper", True) and "Parakeet" in d["why"]


def test_the_first_reason_per_engine_is_kept():
    degraded.reset()
    assert degraded.note("transcriber GPU", "the CPU", "first", now=1.0)
    assert not degraded.note("transcriber GPU", "the CPU", "second", now=2.0)
    assert [d["why"] for d in degraded.view()] == ["first"]


def test_the_gpu_fallback_notes_itself():
    """asr.py's on_cpu builds a real model, so it is read here: the CPU fallback notes its reason."""
    import inspect

    from command_bridge import asr
    src = inspect.getsource(asr)
    on_cpu = src[src.index("def on_cpu("):src.index("return cpu_model()", src.index("def on_cpu("))]
    assert 'degraded.note("transcriber GPU", "the CPU", why)' in on_cpu


def test_the_codes_and_the_alert_kind_are_declared():
    assert {"asr_unavailable", "voiceprint_unavailable"} <= set(cli.ERROR_CODES)
    assert "engine_degraded" in alerts.KINDS and "engine_degraded" in alerts.WAKE_KINDS
