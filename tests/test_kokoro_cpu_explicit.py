"""A voice set to the CPU runs on the CPU: COMMAND_BRIDGE_TTS_PROVIDER=cpu never hands kokoro_onnx the choice of
providers, which on the onnxruntime-gpu build tries TensorRT and then CUDA and so puts the voice on the GPU. Stand-in
onnxruntime and kokoro_onnx; no model loads."""
import sys
import types

import pytest

from command_bridge import config, tts


@pytest.fixture
def built(monkeypatch, tmp_path):
    sessions = []

    class Sess:
        def __init__(self, model, sess_options=None, providers=None):
            self.providers = [p[0] if isinstance(p, tuple) else p for p in (providers or [])]
            self.options = sess_options
            sessions.append(self)

        def get_providers(self):
            return self.providers

        def get_outputs(self):
            return []

    class Kokoro:
        def __init__(self, *a, **k):
            raise AssertionError("the library's own constructor picks its providers itself: TensorRT, then CUDA")

        @classmethod
        def from_session(cls, sess, voices):
            k = cls.__new__(cls)
            k.sess = sess
            return k
    ort = types.SimpleNamespace(InferenceSession=Sess, SessionOptions=lambda: types.SimpleNamespace(),
                                RunOptions=lambda: None, preload_dlls=lambda: None)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "kokoro_onnx", types.SimpleNamespace(Kokoro=Kokoro))
    monkeypatch.setattr(config, "kokoro_model", lambda: str(tmp_path / "kokoro.onnx"))
    monkeypatch.setattr(config, "kokoro_voices_bin", lambda: str(tmp_path / "voices.bin"))
    (tmp_path / "kokoro.onnx").write_bytes(b"x")
    (tmp_path / "voices.bin").write_bytes(b"x")

    def build(provider: str, threads: str):
        monkeypatch.setenv("COMMAND_BRIDGE_TTS_PROVIDER", provider)
        monkeypatch.setenv("COMMAND_BRIDGE_TTS_THREADS", threads)
        k = tts._ResidentKokoro()
        with k._lock:
            k._load()
        assert k._kokoro is not None, k.unavailable_reason
        return sessions[-1]
    return build


def test_a_cpu_voice_with_no_thread_cap_is_an_explicit_cpu_session(built):
    sess = built("cpu", "0")
    assert sess.providers == ["CPUExecutionProvider"]
    assert not hasattr(sess.options, "intra_op_num_threads"), "no cap asked: onnxruntime's own thread count"


def test_a_cpu_voice_with_a_cap_keeps_it(built):
    sess = built("cpu", "4")
    assert sess.providers == ["CPUExecutionProvider"] and sess.options.intra_op_num_threads == 4
