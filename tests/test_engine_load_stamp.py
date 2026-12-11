"""Each engine's load is stamped with this process's memory before and after (`engine_loaded`, memstat.loading).

procyon's memory review: no growth per turn, but one step of about 4.2 GB at his first speech, and nothing said
which engine it was; the recognizer, the voiceprint extractor, the turn and voice checks and the voice all load lazily.
magnus OK 14:08. NO MODEL: memory reads and every engine's constructor are stubbed; the real load sites run.
"""
import sys
import threading
import types

import numpy as np
import pytest

from command_bridge import asr, memstat, server, timing, tts, turndetect, voicecheck, voiceprint


class Gpu:
    """A GPU reader that steps 500 MiB at each read and counts the threads it was read on."""
    def __init__(self) -> None:
        self.n, self.threads = 0, []

    def __call__(self) -> int:
        self.threads.append(threading.current_thread().name)
        self.n += 1
        return 1000 + 500 * (self.n - 1)


@pytest.fixture
def gpu():
    return Gpu()


@pytest.fixture
def records(monkeypatch, gpu):
    """The sink and the GPU reader set, memory reads that step 100 MB at each read (so each before/after is known), and
    the record's delivery run in place rather than on its own thread (that thread is its own test below)."""
    got: list[dict] = []
    reads = iter(range(1000))
    monkeypatch.setattr(memstat, "sample", lambda proc=None: (lambda n: {"rss_mb": 1000.0 + 100 * n,
                                                                         "private_mb": 900.0 + 100 * n,
                                                                         "peak_mb": None})(next(reads)))
    monkeypatch.setattr(memstat, "_off_path", lambda fn: fn())
    monkeypatch.setattr(memstat, "_gpu_seen", None)
    memstat.set_load_sink(got.append, gpu=gpu)
    yield got
    memstat.set_load_sink(None)


# -- the measure ----------------------------------------------------------------------------------

def test_a_load_is_measured_before_and_after_with_its_facts(records):
    with memstat.loading("asr") as facts:
        facts["provider"] = "cuda"
    (r,) = records
    assert r["engine"] == "asr" and r["ok"] is True and r["provider"] == "cuda" and r["overlapped"] is False
    assert (r["rss_mb_before"], r["rss_mb_after"]) == (1000.0, 1100.0)
    assert (r["private_mb_before"], r["private_mb_after"]) == (900.0, 1000.0)
    assert r["load_s"] >= 0 and r["phase"] == "load"
    # the GPU too (vela: the step moved with GPU memory), read before the load and after it
    assert (r["gpu_used_mib_before"], r["gpu_used_mib_after"], r["gpu_before_age_s"]) == (1000, 1500, 0.0)


def test_the_gpu_after_read_and_the_record_leave_the_load_s_path(monkeypatch, gpu):
    # (the real _off_path: the load returns while the after-read is still blocked; the record arrives once it is let go)
    got, go = [], threading.Event()
    monkeypatch.setattr(memstat, "sample", lambda proc=None: {"rss_mb": 1.0, "private_mb": 1.0})

    def slow_gpu():
        if gpu.n >= 1:                                    # the after-read: held until the test lets it go
            go.wait(5)
        return gpu()
    memstat.set_load_sink(got.append, gpu=slow_gpu)
    try:
        with memstat.loading("asr"):
            pass
        assert got == []                                  # the body is done; the record is not, and nobody waited for it
        go.set()
        for _ in range(100):
            if got:
                break
            threading.Event().wait(0.05)
    finally:
        memstat.set_load_sink(None)
    (r,) = got
    assert r["gpu_used_mib_after"] == 1500
    assert gpu.threads == ["MainThread", "engine-load-stamp"]


# -- the first use: once, and never a GPU read on his turn ----------------------------------------

def test_the_first_use_is_measured_once_with_the_last_gpu_reading_never_a_new_one(records, gpu):
    memstat.note_gpu(1200)                                # (the last reading seen: a load's, or the 10-minute row)
    owner = types.SimpleNamespace()
    with memstat.first_use(owner, "asr"):
        assert gpu.threads == []                          # no GPU read before the first decode, on his turn
    with memstat.first_use(owner, "asr"):
        pass
    (r,) = records
    assert r["phase"] == "first_use" and r["engine"] == "asr" and r["ok"] is True
    assert r["gpu_used_mib_before"] == 1200 and r["gpu_before_age_s"] is not None and r["gpu_before_age_s"] >= 0
    assert r["gpu_used_mib_after"] == 1000                # the after-read, off his path (inline in this fixture)


def test_no_sink_marks_nothing_so_a_later_first_use_is_still_measured(records):
    owner = types.SimpleNamespace()
    memstat.set_load_sink(None)
    with memstat.first_use(owner, "turn"):
        pass
    memstat.set_load_sink(records.append)
    with memstat.first_use(owner, "turn"):
        pass
    assert [r["phase"] for r in records] == ["first_use"]


def test_a_failed_load_is_stamped_not_ok_and_its_error_passes_through(records):
    with pytest.raises(RuntimeError, match="no model"):
        with memstat.loading("turn"):
            raise RuntimeError("no model")
    (r,) = records
    assert r["engine"] == "turn" and r["ok"] is False


def test_no_sink_measures_nothing_and_a_raising_sink_never_breaks_the_load(monkeypatch):
    read = []
    monkeypatch.setattr(memstat, "sample", lambda proc=None: read.append(1))
    memstat.set_load_sink(None)
    with memstat.loading("asr") as facts:
        facts["x"] = 1
    assert read == []                                     # a CLI command or a test: not even a read
    memstat.set_load_sink(lambda rec: 1 / 0)
    try:
        with memstat.loading("asr"):
            done = True
    finally:
        memstat.set_load_sink(None)
    assert done


def test_two_loads_at_once_each_say_overlapped_one_after_another_neither(records):
    inside, release = threading.Event(), threading.Event()

    def slow():
        with memstat.loading("tts"):
            inside.set()
            release.wait(5)

    t = threading.Thread(target=slow)
    t.start()
    inside.wait(5)
    with memstat.loading("turn"):                         # starts while tts is still loading
        pass
    release.set()
    t.join(5)
    assert {r["engine"]: r["overlapped"] for r in records} == {"turn": True, "tts": True}
    records.clear()
    with memstat.loading("asr"):
        pass
    with memstat.loading("voiceprint"):
        pass
    assert [r["overlapped"] for r in records] == [False, False]


# -- where: every lazily loaded engine ------------------------------------------------------------

def test_the_recognizer_load_is_stamped_asr_with_the_provider_it_landed_on(records, monkeypatch):
    r = asr.Recognizer(engine="parakeet")

    def fake_load(self):
        self._model, self.provider_effective = object(), "cuda"
    monkeypatch.setattr(asr.Recognizer, "_load_parakeet", fake_load)
    r._ensure_parakeet()
    r._ensure_parakeet()                                  # loaded: no second stamp
    (rec,) = records
    assert rec["engine"] == "asr" and rec["provider"] == "cuda" and rec["ok"] is True


def test_the_voiceprint_extractor_load_is_stamped(records, monkeypatch, tmp_path):
    fake = types.SimpleNamespace(SpeakerEmbeddingExtractorConfig=lambda **k: k,
                                 SpeakerEmbeddingExtractor=lambda cfg: object())
    monkeypatch.setitem(sys.modules, "sherpa_onnx", fake)
    voiceprint.Embedder(model_path=str(tmp_path / "nemo_en_titanet_large.onnx"))._ensure()
    (rec,) = records
    assert rec["engine"] == "voiceprint" and rec["model"] == "nemo_en_titanet_large.onnx"


def _fake_ort():
    opts = lambda: types.SimpleNamespace()  # noqa: E731 — any attribute may be set on it
    sess = types.SimpleNamespace(get_inputs=lambda: [types.SimpleNamespace(name="x")])
    return types.SimpleNamespace(SessionOptions=opts, InferenceSession=lambda *a, **k: sess,
                                 ExecutionMode=types.SimpleNamespace(ORT_SEQUENTIAL=0),
                                 GraphOptimizationLevel=types.SimpleNamespace(ORT_ENABLE_ALL=0))


def test_the_turn_detector_load_is_stamped(records, monkeypatch):
    monkeypatch.setitem(sys.modules, "onnxruntime", _fake_ort())
    monkeypatch.setitem(sys.modules, "transformers", types.SimpleNamespace(WhisperFeatureExtractor=lambda **k: object()))
    monkeypatch.setattr(turndetect, "installed", lambda: True)
    monkeypatch.setattr(turndetect, "model_path", lambda: "smart-turn.onnx")
    td = turndetect.TurnDetector()
    assert td._ensure() is not None, td.unavailable_reason
    (rec,) = records
    assert rec["engine"] == "turn" and rec["ok"] is True


def test_the_voice_check_load_is_stamped(records, monkeypatch):
    monkeypatch.setitem(sys.modules, "onnxruntime", _fake_ort())
    monkeypatch.setattr(voicecheck, "model_path", lambda: "silero.onnx")
    monkeypatch.setattr(voicecheck, "probability", lambda *a: 0.0)
    vm = voicecheck.VoiceModel()
    monkeypatch.setattr(vm, "score", lambda *a: (0.0, None))
    vm.warm()
    (rec,) = records
    assert rec["engine"] == "voicecheck" and rec["ok"] is True


def test_the_voice_load_is_stamped_tts_with_where_it_runs(records, monkeypatch, tmp_path):
    model, voices = tmp_path / "kokoro-v1.0.onnx", tmp_path / "voices-v1.0.bin"
    model.write_bytes(b"x")
    voices.write_bytes(b"x")
    monkeypatch.setattr(tts.config, "kokoro_model", lambda: str(model))
    monkeypatch.setattr(tts.config, "kokoro_voices_bin", lambda: str(voices))
    monkeypatch.setitem(sys.modules, "kokoro_onnx", types.SimpleNamespace(Kokoro=object))
    sess = types.SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"])

    def fake_build(self, Kokoro, model, voices):  # noqa: N803
        self._kokoro = types.SimpleNamespace(sess=sess)
        return self._kokoro
    monkeypatch.setattr(tts._ResidentKokoro, "_build_kokoro", fake_build)
    tts._ResidentKokoro()._load()
    (rec,) = records
    assert rec["engine"] == "tts" and rec["provider"] == "cpu" and rec["model"] == "kokoro-v1.0.onnx"


# -- where: every engine's first use (the pre-read: the step came at his first speech) ---------

def _phases(records):
    return [(r["engine"], r["phase"]) for r in records]


def test_the_recognizer_s_first_decode_is_stamped_once_after_its_load(records, monkeypatch):
    stream = types.SimpleNamespace(accept_waveform=lambda *a: None, result=types.SimpleNamespace(text="carry on"))
    model = types.SimpleNamespace(create_stream=lambda *a: stream, decode_stream=lambda s: None)

    def fake_load(self):
        self._model, self.provider_effective = model, "cuda"
    monkeypatch.setattr(asr.Recognizer, "_load_parakeet", fake_load)
    r = asr.Recognizer(engine="parakeet")
    samples = np.zeros(16000, dtype=np.float32)
    assert r._run(samples, final=True) == "carry on"
    r._run(samples, final=False)
    assert _phases(records) == [("asr", "load"), ("asr", "first_use")]
    assert [x["overlapped"] for x in records] == [False, False]      # the load ends before the first decode starts


def test_the_voiceprint_s_first_embedding_is_stamped_once(records, monkeypatch, tmp_path):
    ex = types.SimpleNamespace(create_stream=lambda: types.SimpleNamespace(accept_waveform=lambda **k: None,
                                                                          input_finished=lambda: None),
                               is_ready=lambda s: True, compute=lambda s: [0.1, 0.2])
    monkeypatch.setitem(sys.modules, "sherpa_onnx", types.SimpleNamespace(SpeakerEmbeddingExtractorConfig=lambda **k: k,
                                                                         SpeakerEmbeddingExtractor=lambda cfg: ex))
    path = tmp_path / "nemo_en_titanet_large.onnx"
    path.write_bytes(b"x")
    e = voiceprint.Embedder(model_path=str(path))
    samples = np.zeros(int(16000 * (voiceprint.ENROLL_MIN_SECONDS + 1)), dtype=np.float32)
    assert e.embed(samples) is not None and e.embed(samples) is not None
    assert _phases(records) == [("voiceprint", "load"), ("voiceprint", "first_use")]


def test_the_turn_detector_s_first_judgement_is_stamped_once(records, monkeypatch):
    ort = _fake_ort()
    sess = types.SimpleNamespace(get_inputs=lambda: [types.SimpleNamespace(name="x")],
                                 run=lambda out, feed: [np.array([[0.9]], dtype=np.float32)])
    ort.InferenceSession = lambda *a, **k: sess
    feats = lambda audio, **k: types.SimpleNamespace(input_features=np.zeros((1, 80, 10), dtype=np.float32))  # noqa: E731
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "transformers", types.SimpleNamespace(WhisperFeatureExtractor=lambda **k: feats))
    monkeypatch.setattr(turndetect, "installed", lambda: True)
    monkeypatch.setattr(turndetect, "model_path", lambda: "smart-turn.onnx")
    td = turndetect.TurnDetector()
    assert td.complete(np.zeros(16000, dtype=np.float32)) is True, td.unavailable_reason
    td.complete(np.zeros(16000, dtype=np.float32))
    assert _phases(records) == [("turn", "load"), ("turn", "first_use")]


def test_the_voice_check_s_first_window_is_stamped_once(records):
    vm = voicecheck.VoiceModel()
    vm._session = types.SimpleNamespace(run=lambda out, feed: (np.array([0.2]), feed["h"], feed["c"]))
    h = c = np.zeros((2, 1, 64), dtype=np.float32)
    w = np.zeros(576, dtype=np.float32)
    vm.score(w, h, c)
    vm.score(w, h, c)
    assert _phases(records) == [("voicecheck", "first_use")]


def _warm_voice(monkeypatch, synth):
    """tts.warm over a stand-in kokoro: loaded, and its synthesis is `synth`."""
    monkeypatch.setattr(tts.config, "tts_backend", lambda: "kokoro")
    monkeypatch.setattr(tts.config, "kokoro_voice", lambda: "bm_daniel")
    fake = types.SimpleNamespace(_lock=threading.Lock(), _load=lambda: object(), synthesize=synth,
                                 unavailable_reason=None)
    monkeypatch.setattr(tts, "_KOKORO", fake)
    return fake


def test_the_voice_s_warm_up_synthesis_is_stamped_as_its_first_use_once(records, monkeypatch):
    """mizar: no tts first_use had been written on any boot, so the check after a restart while he
    was away could not show the voice had run once (the warm-up's run, the first the pool-shrink option meets)."""
    said = []
    fake = _warm_voice(monkeypatch, lambda text, *a: said.append(text))
    assert tts.warm()["primed"] is True and said == ["Ready."]
    assert _phases(records) == [("tts", "first_use")] and records[0]["ok"] is True
    fake.synthesize("again")                              # a later say: no second stamp
    tts.warm()
    assert _phases(records) == [("tts", "first_use")]


def test_a_warm_up_synthesis_that_fails_is_stamped_not_ok_and_the_server_stays_up(records, monkeypatch):
    def broken(*a):
        raise RuntimeError("no voice")
    _warm_voice(monkeypatch, broken)
    assert tts.warm()["primed"] is False
    assert _phases(records) == [("tts", "first_use")] and records[0]["ok"] is False


# -- the server's sink ----------------------------------------------------------------------------

def test_the_server_stamps_engine_loaded_on_its_session(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    sink = server._engine_load_sink({"state": types.SimpleNamespace(session="t")})
    sink({"engine": "asr", "ok": True, "load_s": 1.2, "rss_mb_before": 1000.0, "rss_mb_after": 5200.0})
    (s,) = [e for e in timing.read("t") if e.get("stage") == "engine_loaded"]
    assert s["engine"] == "asr" and s["rss_mb_after"] - s["rss_mb_before"] == 4200.0
