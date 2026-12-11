"""Spec 053: Command Bridge lends the GPU while a transcription tool reprocesses.

JJ: "I actually liked option two better." · "Assuming that the reprocess by moving
Command Bridge to the CPU would be fast. And then after it finishes, we return Command Bridge to the
GPU." · "The same happens with the synthesization, right? We move it to the CPU while we're
lending the GPU."

The models are faked at their library boundary (sherpa-onnx, onnxruntime, kokoro-onnx): no GPU is
touched and nothing is downloaded.
"""
import asyncio
import json
import os
import sys
import threading
import time
import types
from typing import Any

import pytest

from command_bridge import asr, cli, config, server, tts


def _touch(d, *names):
    os.makedirs(d, exist_ok=True)
    for n in names:
        open(os.path.join(d, n), "w").close()


# ---- AC1: the recognizer ------------------------------------------------------------------------

@pytest.fixture
def recognizer(monkeypatch, tmp_path):
    """A Parakeet recognizer configured for CUDA, its fp32 dir and the CPU int8 dir both on disk."""
    models = tmp_path / "models"
    gpu = str(models / "gpu")
    cpu = str(models / "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8")
    _touch(gpu, "encoder.fp32.onnx", "decoder.fp32.onnx", "joiner.fp32.onnx", "tokens.txt")
    _touch(cpu, "encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")
    built = []

    class R:
        @staticmethod
        def from_transducer(**kw):
            built.append((kw["provider"], os.path.basename(kw["encoder"])))
            return object()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", types.SimpleNamespace(OfflineRecognizer=R))
    monkeypatch.setattr(config, "models_dir", lambda: str(models))
    monkeypatch.setenv("COMMAND_BRIDGE_PARAKEET_DIR", gpu)
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_PROVIDER", "cuda")
    monkeypatch.setattr(config, "asr_force_greedy", lambda: True)
    monkeypatch.setattr(asr, "_add_cuda_dll_dirs", lambda: 0)
    monkeypatch.setattr(asr, "_sherpa_has_cuda", lambda: True)
    r = asr.Recognizer(engine="parakeet")
    r._ensure_parakeet()
    return r, built


def test_lending_moves_the_recognizer_to_the_cpu_int8_model(recognizer):
    r, built = recognizer
    assert built == [("cuda", "encoder.fp32.onnx")]
    r.set_provider("cpu")
    assert built[-1] == ("cpu", "encoder.int8.onnx")        # loaded during the release, not on the next turn
    assert r.provider_effective == "cpu" and "lent" in (r.provider_note or "")


def test_restoring_moves_the_recognizer_back_to_cuda(recognizer):
    r, built = recognizer
    r.set_provider("cpu")
    r.set_provider(None)
    assert built[-1] == ("cuda", "encoder.fp32.onnx") and r.provider_effective == "cuda"
    assert r.provider_note is None


def test_a_swap_waits_for_an_in_flight_decode(recognizer):
    """The swap takes the model lock, so a decode running on the GPU model finishes first."""
    r, built = recognizer
    r._lock.acquire()                                        # a decode in flight
    t = threading.Thread(target=r.set_provider, args=("cpu",))
    t.start()
    time.sleep(0.2)
    assert built[-1][0] == "cuda"                            # not swapped under the decode
    r._lock.release()
    t.join(5)
    assert built[-1] == ("cpu", "encoder.int8.onnx")


# ---- AC2: the voice -------------------------------------------------------------------------------

@pytest.fixture
def kokoro(monkeypatch, tmp_path):
    sessions = []

    class Sess:
        def __init__(self, model, sess_options=None, providers=None):
            # onnxruntime takes a provider as a name or a (name, options) pair and reports names only
            self.providers = [p[0] if isinstance(p, tuple) else p for p in (providers or [])]
            self.options = {p[0]: p[1] for p in (providers or []) if isinstance(p, tuple)}
            sessions.append(self.providers)

        def get_providers(self):
            return self.providers

        def get_outputs(self):
            return []

    class RunOptions:
        def __init__(self):
            self.entries = {}

        def add_run_config_entry(self, key, value):
            self.entries[key] = value

    ort = types.SimpleNamespace(InferenceSession=Sess, SessionOptions=lambda: types.SimpleNamespace(),
                                RunOptions=RunOptions, preload_dlls=lambda: None)

    class Kokoro:
        sess: Any = None

        def __init__(self, *a, **k):
            raise AssertionError("the library's own constructor picks its providers itself")

        @classmethod
        def from_session(cls, sess, voices):
            k = cls.__new__(cls)
            k.sess = sess
            return k
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "kokoro_onnx", types.SimpleNamespace(Kokoro=Kokoro))
    monkeypatch.setattr(config, "kokoro_model", lambda: str(tmp_path / "kokoro.onnx"))
    monkeypatch.setattr(config, "kokoro_voices_bin", lambda: str(tmp_path / "voices.bin"))
    monkeypatch.setattr(config, "add_cuda_dll_dirs", lambda: 0)
    monkeypatch.setenv("COMMAND_BRIDGE_TTS_PROVIDER", "cuda")
    monkeypatch.setenv("COMMAND_BRIDGE_TTS_THREADS", "0")
    k = tts._ResidentKokoro()
    with k._lock:
        k._load()
    return k, sessions


def test_lending_moves_the_voice_to_a_cpu_only_session(kokoro):
    """CPU-ONLY, explicitly: with the thread cap at 0 the library's own constructor tries TensorRT and
    CUDA first (measured 2026-10-15), which would put the voice straight back on the GPU."""
    k, sessions = kokoro
    assert k.device == "gpu"
    k.set_provider("cpu")
    assert sessions[-1] == ["CPUExecutionProvider"] and k.device == "cpu"


def test_restoring_moves_the_voice_back_to_the_gpu(kokoro):
    k, sessions = kokoro
    k.set_provider("cpu")
    k.set_provider(None)
    assert sessions[-1][0] == "CUDAExecutionProvider" and k.device == "gpu"


def test_the_gpu_voice_pool_grows_only_by_what_a_run_asks(kokoro):
    """onnxruntime's default CUDA pool grows to the next power of two and never shrinks, and on Windows every
    MB of GPU memory is charged again to the process's commit (2026-11-13: a +533 MB step that stayed until
    restart). The literal vela decided: kSameAsRequested, and NO gpu_mem_limit (a limit turns growth into a
    failed synthesis)."""
    k, _ = kokoro
    opts = k._kokoro.sess.options["CUDAExecutionProvider"]
    assert opts["arena_extend_strategy"] == "kSameAsRequested"
    assert "gpu_mem_limit" not in opts


def test_restoring_from_a_lend_keeps_the_pool_option(kokoro):
    k, _ = kokoro
    k.set_provider("cpu")
    k.set_provider(None)
    assert k._kokoro.sess.options["CUDAExecutionProvider"]["arena_extend_strategy"] == "kSameAsRequested"


# The pool gives back after every run (procyon; magnus: bound the voice model's arena). The server
# held 6,011 MiB of GPU and 9,480 MiB of commit with ~970 MiB resident; commit grew ~2,200 MiB in an hour.

def test_a_gpu_voice_shrinks_its_pool_after_every_run(kokoro):
    k, _ = kokoro
    assert getattr(k._run_options, "entries", None) == {"memory.enable_memory_arena_shrinkage": "gpu:0"}


def test_a_lent_voice_runs_without_the_gpu_shrink_and_a_restore_brings_it_back(kokoro):
    k, _ = kokoro
    k.set_provider("cpu")
    assert k._run_options is None, "a CPU session has no gpu:0 pool to shrink"
    k.set_provider(None)
    assert getattr(k._run_options, "entries", None) == {"memory.enable_memory_arena_shrinkage": "gpu:0"}


def test_every_synthesis_pass_carries_the_run_options():
    import numpy as np
    k = tts._ResidentKokoro()
    ro = object()
    k._run_options = ro
    seen = []

    class Sess:
        def get_inputs(self):
            return [types.SimpleNamespace(name="input_ids")]

        def get_outputs(self):
            return [types.SimpleNamespace(name="waveform")]

        def run(self, names, feeds, run_options=None):
            seen.append(run_options)
            return [np.zeros(10, dtype=np.float32)]

    fake = types.SimpleNamespace(sess=Sess(), get_voice_style=lambda v: np.zeros((512, 1, 256), dtype=np.float32),
                                 tokenizer=types.SimpleNamespace(tokenize=lambda s: [1, 2, 3]))
    k._run(fake, "a b", "bm_daniel", 1.0)
    assert seen == [ro]


# NEVER A SAY LOST TO THE RUN OPTION: onnxruntime checks the shrink entry against the session's
# allocators on every run, and a session with no GPU arena raises INVALID_ARGUMENT, so every synthesis would fail.

class _Sess:
    """A session whose runs raise while `refuse` is set and a run options object is passed; records each call."""

    def __init__(self, refuse_options=False, always_fail=False):
        self.refuse_options, self.always_fail, self.calls = refuse_options, always_fail, []

    def run(self, names, feeds, run_options=None):
        self.calls.append(run_options)
        if self.always_fail:
            raise RuntimeError("the model itself failed")
        if run_options is not None and self.refuse_options:
            raise RuntimeError("[ONNXRuntimeError] : 2 : INVALID_ARGUMENT : Did not find an arena based allocator "
                               "registered for device-id  combination in the memory arena shrink list: gpu:0")
        return ["audio"]


def test_a_session_that_refuses_the_option_drops_it_stamps_why_and_still_speaks(monkeypatch):
    events = []
    monkeypatch.setattr(tts, "_event_sink", lambda stage, fields: events.append((stage, fields)))
    k = tts._ResidentKokoro()
    ro = object()
    k._run_options = ro
    sess = _Sess(refuse_options=True)
    fake = types.SimpleNamespace(sess=sess)
    assert k._run_once(fake, {}) == ["audio"], "his voice, whatever the option did"
    assert sess.calls == [ro, None]
    assert k._run_options is None and "INVALID_ARGUMENT" in (k.shrink_dropped or "")
    assert events and events[0][0] == "tts_shrink_dropped" and "INVALID_ARGUMENT" in events[0][1]["error"]
    assert events[0][1]["shrink"] == "gpu:0"
    assert k._run_once(fake, {}) == ["audio"] and sess.calls[-1] is None and len(events) == 1, "dropped for good"


def test_a_session_that_takes_the_option_keeps_it():
    k = tts._ResidentKokoro()
    ro = object()
    k._run_options = ro
    sess = _Sess()
    for _ in range(3):
        k._run_once(types.SimpleNamespace(sess=sess), {})
    assert sess.calls == [ro, ro, ro] and k._run_options is ro and k.shrink_dropped is None


def test_a_real_failure_is_still_raised():
    k = tts._ResidentKokoro()
    k._run_options = object()
    with pytest.raises(RuntimeError, match="the model itself failed"):
        k._run_once(types.SimpleNamespace(sess=_Sess(always_fail=True)), {})
    k2 = tts._ResidentKokoro()                     # no options: nothing to drop, the error is his
    with pytest.raises(RuntimeError, match="the model itself failed"):
        k2._run_once(types.SimpleNamespace(sess=_Sess(always_fail=True)), {})


def test_an_event_sink_that_raises_costs_no_reply(monkeypatch):
    def boom(stage, fields):
        raise OSError("disk full")
    monkeypatch.setattr(tts, "_event_sink", boom)
    k = tts._ResidentKokoro()
    k._run_options = object()
    assert k._run_once(types.SimpleNamespace(sess=_Sess(refuse_options=True)), {}) == ["audio"]


# ---- AC3: the route and the lease -----------------------------------------------------------------

class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self.remote = "127.0.0.1"
        self.headers, self.query, self.cookies = {}, {"token": "tok"}, {}
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture
def lender(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token="tok")
    swaps = []

    def swap(state, provider):
        swaps.append(provider)
        return {"asr_provider": provider or "cuda", "tts_device": "cpu" if provider else "gpu"}
    monkeypatch.setattr(server, "_gpu_swap", swap)
    monkeypatch.setattr(server, "_gpu_free_mib", lambda: 1234)

    def post(body) -> Any:
        r: Any = asyncio.run(server.handle_gpu(_Req(st, body)))   # type: ignore[arg-type]
        return r.status, json.loads(r.body)
    return st, swaps, post


def test_release_lends_and_status_says_so(lender):
    st, swaps, post = lender
    code, body = post({"action": "release", "minutes": 10})
    assert code == 200 and body["gpu"] == "lent" and swaps == ["cpu"]
    assert body["asr_provider"] == "cpu" and body["tts_device"] == "cpu"
    assert body["gpu_free_mib_before"] == 1234 and body["gpu_free_mib_after"] == 1234
    snap = st.snapshot()
    assert snap["gpu"] == "lent" and snap["gpu_lent_until"] == pytest.approx(time.time() + 600, abs=5)


def test_restore_gives_it_back(lender):
    st, swaps, post = lender
    post({"action": "release"})
    code, body = post({"action": "restore"})
    assert code == 200 and body["gpu"] == "held" and swaps == ["cpu", None]
    assert st.snapshot()["gpu"] == "held" and st.snapshot()["gpu_lent_until"] is None


def test_restore_while_held_is_a_no_op(lender):
    _st, swaps, post = lender
    code, body = post({"action": "restore"})
    assert code == 200 and body["gpu"] == "held" and swaps == [] and body["changed"] is False


def test_release_while_lent_renews_the_lease_without_a_second_swap(lender):
    st, swaps, post = lender
    post({"action": "release", "minutes": 1})
    post({"action": "release", "minutes": 20})
    assert swaps == ["cpu"]
    assert st.gpu_lent_until == pytest.approx(time.time() + 1200, abs=5)


def test_the_default_lease_is_config(lender):
    st, _swaps, post = lender
    post({"action": "release"})
    assert st.gpu_lent_until == pytest.approx(time.time() + config.GPU_LEASE_S, abs=5)


def test_an_expired_lease_restores_on_its_own(lender):
    st, swaps, post = lender
    post({"action": "release", "minutes": 1})
    assert server.gpu_lease_tick(st, now=time.time() + 30) is None          # not yet
    out = server.gpu_lease_tick(st, now=time.time() + 61)
    assert out is not None and out["restored_by"] == "lease" and swaps == ["cpu", None]
    assert st.snapshot()["gpu"] == "held"


def test_a_swap_that_raises_carries_its_remedy(lender, monkeypatch):
    st, _swaps, post = lender

    def boom(state, provider):
        raise RuntimeError("CUDA out of memory")
    monkeypatch.setattr(server, "_gpu_swap", boom)
    code, body = post({"action": "release"})
    assert code == 500 and body["code"] == "gpu_swap_failed"
    assert "command-bridge gpu restore" in body["remedy"] and "CUDA out of memory" in body["error"]


@pytest.mark.parametrize("body", [{"action": "lend"}, {"action": "release", "minutes": 0},
                                  {"action": "release", "minutes": "ten"}, {}])
def test_bad_input_is_invalid_input(lender, body):
    _st, swaps, post = lender
    code, out = post(body)
    assert code == 400 and out["code"] == "invalid_input" and swaps == []


# ---- AC4: the CLI and describe --------------------------------------------------------------------

def test_the_cli_maps_actions_to_the_route(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda s, p, b=None: sent.append((p, b)) or {"gpu": "lent"})
    ns = types.SimpleNamespace(session="dev", action="release", minutes=15)
    assert cli.cmd_gpu(ns) == {"gpu": "lent"}
    ns = types.SimpleNamespace(session="dev", action="restore", minutes=None)
    cli.cmd_gpu(ns)
    assert sent == [("/gpu", {"action": "release", "minutes": 15}), ("/gpu", {"action": "restore"})]


def test_the_cli_reads_the_state_with_no_action(monkeypatch):
    monkeypatch.setattr(cli, "_request", lambda s, p, b=None: {"gpu": "lent", "gpu_lent_until": 5.0,
                                                               "other": 1})
    out = cli.cmd_gpu(types.SimpleNamespace(session="dev", action=None, minutes=None))
    assert out == {"gpu": "lent", "gpu_lent_until": 5.0}


def test_minutes_out_of_range_is_refused_before_the_server(monkeypatch):
    monkeypatch.setattr(cli, "_request", lambda *a, **k: pytest.fail("must not reach the server"))
    with pytest.raises(ValueError):
        cli.cmd_gpu(types.SimpleNamespace(session="dev", action="release", minutes=0))


def test_describe_documents_gpu():
    g = cli.DESCRIBE["commands"]["gpu"]
    assert {"release", "restore", "--minutes"} <= set(" ".join(g["args"]).replace("|", " ").split())
    for field in ("gpu", "gpu_lent_until", "asr_provider", "tts_device", "gpu_free_mib_after"):
        assert field in g["returns"]
    assert "slower" in g["notes"] and "lease" in g["notes"]
