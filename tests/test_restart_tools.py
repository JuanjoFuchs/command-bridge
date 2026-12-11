"""The kokoro-arena restart's two tools: scripts/kokoro_shrink_probe.py (does onnxruntime take the pool-shrink run
option on this GPU?) and scripts/post_restart_check.py (is the new server speaking, on the GPU voice, with the code it
should run?). vela: make the restart one clean step for a quiet moment.

Fakes only: an onnxruntime stand-in for the probe, made-up stamps, status and doctor for the check. No GPU, no model,
no server.
"""
import importlib.util
import json
import os
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f"{name}.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


probe_mod = _load("kokoro_shrink_probe")
check_mod = _load("post_restart_check")


# ---- the probe -------------------------------------------------------------------------------------------------------

def _ort(provider="CUDAExecutionProvider", plain_fails=False, refuse=False, no_session=False):
    made = []

    class RunOptions:
        def __init__(self):
            self.entries = {}

        def add_run_config_entry(self, k, v):
            self.entries[k] = v

    class Sess:
        def __init__(self, model, providers=None):
            if no_session:
                raise RuntimeError("cannot load the model")
            self.providers = providers
            self.runs = []
            made.append(self)

        def get_providers(self):
            return [provider, "CPUExecutionProvider"]

        def get_inputs(self):
            return [types.SimpleNamespace(name="input_features", shape=["batch", 80, "frames"], type="tensor(float)")]

        def run(self, names, feeds, run_options=None):
            self.runs.append(getattr(run_options, "entries", None))
            if plain_fails:
                raise RuntimeError("bad input shape")
            # A CPU session refuses gpu:0 as the real one does (mizar, onnxruntime 1.24.4): it has no GPU arena.
            if run_options is not None and (refuse or provider != "CUDAExecutionProvider"):
                raise RuntimeError("[ONNXRuntimeError] : 2 : INVALID_ARGUMENT : Did not find an arena based allocator")
            return [0]

    return types.SimpleNamespace(InferenceSession=Sess, RunOptions=RunOptions), made


OPTS = {"arena_extend_strategy": "kSameAsRequested"}


def test_a_cuda_session_that_takes_the_option_is_accepted_with_the_voices_own_options():
    ort, made = _ort()
    r = probe_mod.probe(ort, "turn.onnx", OPTS, "gpu:0")
    assert r["verdict"] == "accepted" and r["provider"] == "CUDAExecutionProvider" and r["error"] is None
    assert made[0].providers[0] == ("CUDAExecutionProvider", OPTS)
    assert made[0].runs == [None, {"memory.enable_memory_arena_shrinkage": "gpu:0"}], "plain first, then the option"


def test_a_session_that_refuses_it_is_refused_with_the_error():
    ort, _ = _ort(refuse=True)
    r = probe_mod.probe(ort, "turn.onnx", OPTS, "gpu:0")
    assert r["verdict"] == "refused" and "INVALID_ARGUMENT" in r["error"]


def test_a_session_on_the_cpu_is_cpu_only_and_the_option_is_never_tried():
    """found on 7d428d6: a CUDA load that fell back to the CPU (the GPU near full) refused gpu:0 as a CPU session
    does, so the probe read `refused` and blamed the option. The provider is read first."""
    ort, made = _ort(provider="CPUExecutionProvider")
    r = probe_mod.probe(ort, "turn.onnx", OPTS, "gpu:0")
    assert r["verdict"] == "cpu_only" and r["error"] is None and r["provider"] == "CPUExecutionProvider"
    assert made[0].runs == [], "no run at all: the option is never tried on a CPU session"


def test_a_plain_run_that_fails_is_inconclusive_not_a_refusal():
    """The made-up inputs, not the option: calling it refused would blame the option for the model's shape."""
    ort, made = _ort(plain_fails=True)
    r = probe_mod.probe(ort, "turn.onnx", OPTS, "gpu:0")
    assert r["verdict"] == "inconclusive" and r["error"].startswith("plain run failed")
    assert made[0].runs == [None], "the option was never tried"


def test_no_session_is_inconclusive():
    ort, _ = _ort(no_session=True)
    r = probe_mod.probe(ort, "turn.onnx", OPTS, "gpu:0")
    assert r["verdict"] == "inconclusive" and r["error"].startswith("no session")


def test_dynamic_dimensions_are_fed_as_one_and_types_kept():
    import numpy as np
    feeds = probe_mod.feeds_for([types.SimpleNamespace(name="x", shape=["b", 80, None], type="tensor(float)"),
                                 types.SimpleNamespace(name="n", shape=[2], type="tensor(int64)")])
    assert feeds["x"].shape == (1, 80, 1) and feeds["x"].dtype == np.float32
    assert feeds["n"].shape == (2,) and feeds["n"].dtype == np.int64


# ---- the post-restart check ---------------------------------------------------------------------------------------

BOOT = "abcd-1"
# (`mono` is the boot's monotonic clock, seconds since 09:00:00 here, as every real stamp carries; memproof orders by it)
STAMPS = [
    {"stage": "proc_memory", "wall": "2026-12-01T09:00:00", "mono": 0.0, "private_mb": 1900.0, "gpu_used_mib": 2100},
    {"stage": "engine_loaded", "engine": "tts", "phase": "load", "ok": True, "provider": "gpu", "load_s": 5.1,
     "wall": "2026-12-01T09:00:05", "mono": 5.0},
    {"stage": "engine_loaded", "engine": "tts", "phase": "first_use", "ok": True, "wall": "2026-12-01T09:00:07",
     "mono": 7.0},
    {"stage": "proc_memory", "wall": "2026-12-01T09:01:00", "mono": 60.0, "private_mb": 3100.4, "gpu_used_mib": 2700},
    {"stage": "spoken", "wall": "2026-12-01T09:05:00", "mono": 300.0},
    {"stage": "engine_loaded", "engine": "asr", "phase": "load", "ok": True, "provider": "cuda",
     "wall": "2026-12-01T09:05:30", "mono": 330.0},
    {"stage": "engine_loaded", "engine": "asr", "phase": "first_use", "ok": True, "wall": "2026-12-01T09:05:31",
     "mono": 331.0},
    {"stage": "proc_memory", "wall": "2026-12-01T09:06:00", "mono": 360.0, "private_mb": 6400.0, "gpu_used_mib": 6000},
    {"stage": "proc_memory", "wall": "2026-12-01T09:07:00", "mono": 420.0, "private_mb": 6500.0, "gpu_used_mib": 6010},
]
NOT_SPOKEN = [s for s in STAMPS if s.get("engine") != "asr" and s["wall"] < "2026-12-01T09:05:30"]
STATUS = {"code": {"commit": "f00dfeed" * 5, "dirty": False},
          "voice_engine": {"backend": "kokoro", "loaded": True, "cannot_speak": None}}
DOCTOR = {"checks": [{"name": "server_voice", "ok": True, "detail": "the running server speaks: kokoro"}]}


def test_a_good_restart_reads_ok_on_every_row():
    out = check_mod.checks(BOOT, STAMPS, STATUS, DOCTOR, lambda c: True, "00199f3")
    assert out["ok"] is True, out
    assert "00199f3 is in it" in out["code"]["detail"]
    assert out["tts_load"]["provider"] == "gpu" and out["tts_first_use"]["ok"]
    assert out["shrink"]["dropped"] is False and out["spoken"]["ok"]
    assert out["memory"]["baseline"]["wall"].endswith("09:06:00"), "the first row after the recognizer's first use"
    assert "latest 09:07:00: private 6500 MiB" in out["memory"]["detail"]


def test_the_baseline_is_never_taken_before_the_recognizer_loads():
    """Boot d54-6b0ecbd2: the row after the voice's warm-up came before his first speech loaded the recognizer,
    so the proof read that load as +4136 MiB of growth. No row before the recognizer's first use is ever the baseline."""
    out = check_mod.checks(BOOT, STAMPS, STATUS, DOCTOR, lambda c: True, "00199f3")
    assert out["memory"]["baseline"]["private_mb"] == 6400.0
    assert "after the recognizer's first use at 09:05:31" in out["memory"]["detail"]


def test_before_he_has_spoken_there_is_no_baseline_and_that_is_not_a_failure():
    out = check_mod.checks(BOOT, NOT_SPOKEN, STATUS, DOCTOR, lambda c: True, "00199f3")
    assert out["ok"] is True and out["memory"]["ok"] is True, out
    assert out["memory"]["baseline"] is None and out["memory"]["detail"].startswith("no baseline yet: no recognizer")
    assert "latest 09:01:00: private 3100 MiB" in out["memory"]["detail"]


def test_a_first_use_with_no_row_after_it_yet_has_no_baseline_yet():
    stamps = [s for s in STAMPS if not (s["stage"] == "proc_memory" and s["wall"] >= "2026-12-01T09:05:31")]
    out = check_mod.checks(BOOT, stamps, STATUS, DOCTOR, lambda c: True, "00199f3")
    assert out["memory"]["ok"] is True and out["memory"]["baseline"] is None
    assert "recognizer first use at 09:05:31, no proc_memory row after it yet" in out["memory"]["detail"]


def test_a_dropped_shrink_is_reported_and_never_fails_the_restart():
    stamps = STAMPS + [{"stage": "tts_shrink_dropped", "error": "RuntimeError: INVALID_ARGUMENT", "wall": "x"}]
    out = check_mod.checks(BOOT, stamps, STATUS, DOCTOR, lambda c: True, "00199f3")
    assert out["ok"] is True and out["shrink"]["dropped"] is True and "REFUSED" in out["shrink"]["detail"]


@pytest.mark.parametrize("change, row", [
    (lambda s, st, d: st["voice_engine"].update(cannot_speak="no kokoro"), "voice"),
    (lambda s, st, d: d["checks"][0].update(ok=False), "voice"),
    (lambda s, st, d: s[1].update(provider="cpu"), "tts_load"),
    (lambda s, st, d: s.pop(2), "tts_first_use"),
])
def test_each_failure_names_its_row(change, row):
    s, st, d = json.loads(json.dumps(STAMPS)), json.loads(json.dumps(STATUS)), json.loads(json.dumps(DOCTOR))
    change(s, st, d)
    out = check_mod.checks(BOOT, s, st, d, lambda c: True, "00199f3")
    assert out["ok"] is False and out[row]["ok"] is False, out


def test_no_clip_played_is_fine_by_default_and_a_failure_only_when_asked():
    """magnus: a restart while he is away must not queue a clip he hears when the orb comes back, so the voice is
    proved by the warm-up synthesis (tts_first_use), and a played clip is required only with need_spoken."""
    quiet = [s for s in STAMPS if s["stage"] != "spoken"]
    out = check_mod.checks(BOOT, quiet, STATUS, DOCTOR, lambda c: True, "00199f3")
    assert out["ok"] is True and out["spoken"]["ok"] is True and "(not required)" in out["spoken"]["detail"]
    out = check_mod.checks(BOOT, quiet, STATUS, DOCTOR, lambda c: True, "00199f3", need_spoken=True)
    assert out["ok"] is False and out["spoken"]["ok"] is False
    assert check_mod.checks(BOOT, STAMPS, STATUS, DOCTOR, lambda c: True, "00199f3", need_spoken=True)["ok"] is True


def test_the_check_never_makes_a_clip():
    """It only reads: no say, no speak, no POST, in its source."""
    src = open(os.path.join(ROOT, "scripts", "post_restart_check.py"), encoding="utf-8").read()
    assert '"say"' not in src and "'say'" not in src and "/speak" not in src and "_request(" not in src


def test_a_server_without_the_wanted_commit_fails_code():
    out = check_mod.checks(BOOT, STAMPS, STATUS, DOCTOR, lambda c: False, "00199f3")
    assert out["ok"] is False and "is NOT in it" in out["code"]["detail"]


def test_no_server_reads_as_failures_not_a_crash():
    out = check_mod.checks(None, [], None, None, None, "")
    assert out["ok"] is False and out["voice"]["ok"] is False and out["memory"]["ok"] is False


def test_the_cli_calls_give_doctor_no_flags_and_status_the_session(tmp_path, monkeypatch, capsys):
    """The 16:57 restart (vela): `doctor --session main` exits 2 with usage, so server_voice read missing while doctor
    run by hand said the server speaks. Each call gets only the flags it takes."""
    (tmp_path / "s.timing.jsonl").write_text(
        "\n".join(json.dumps(dict(r, server_boot=BOOT)) for r in STAMPS), encoding="utf-8")
    calls = []

    def run(argv, **k):
        calls.append(argv)
        body = DOCTOR if argv[1] == "doctor" else STATUS
        ok = argv[1] != "doctor" or argv == ["command-bridge", "doctor"]   # the real CLI refuses any doctor flag
        return types.SimpleNamespace(stdout=json.dumps(body) if ok else "usage: ...", returncode=0 if ok else 2)
    monkeypatch.setattr(check_mod.subprocess, "run", run)
    assert check_mod.main(["--sessions", str(tmp_path), "--session", "s"]) == 0
    assert ["command-bridge", "doctor"] in calls
    assert ["command-bridge", "status", "--debug", "--session", "s"] in calls
    assert json.loads(capsys.readouterr().out)["voice"]["ok"] is True


def test_the_newest_boot_is_the_one_read():
    lines = [json.dumps({"stage": "spoken", "server_boot": "old", "wall": "a"}), "not json",
             json.dumps({"stage": "proc_memory", "server_boot": "new", "wall": "b"}),
             json.dumps({"stage": "spoken", "server_boot": "new", "wall": "c"})]
    boot, stamps = check_mod.boot_stamps(lines)
    assert boot == "new" and [s["wall"] for s in stamps] == ["b", "c"]
