"""Cohere 2B writes his turns behind COMMAND_BRIDGE_FINAL_ASR=cohere-2b, off by default; parakeet on the CPU behind it.

No model loads here: the real FinalReader drives a stand-in
worker script that speaks the worker's protocol, and _decode_turn runs with a stand-in recognizer and reader. The
real worker is not part of this file.
"""
import asyncio
import json
import sys
import types

import numpy as np
import pytest

from command_bridge import asr, config, final_asr, server, timing


# --------------------------------------------------------------------------------------------- 1. the settings
@pytest.mark.parametrize("value,want", [(None, "parakeet"), ("cohere-2b", "cohere-2b"), ("Cohere-2B ", "cohere-2b"),
                                        ("whisper", "parakeet"), ("", "parakeet")])
def test_the_final_is_parakeet_unless_it_says_cohere_2b(monkeypatch, value, want):
    if value is None:
        monkeypatch.delenv("COMMAND_BRIDGE_FINAL_ASR", raising=False)
    else:
        monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", value)
    assert config.final_asr() == want


@pytest.mark.parametrize("value,want", [(None, "v2-cpu"), ("none", "none"), ("v3-cpu", "v3-cpu"), ("gpu", "v2-cpu")])
def test_the_preview_is_his_pick_and_v2_cpu_by_default(monkeypatch, value, want):
    if value is None:
        monkeypatch.delenv("COMMAND_BRIDGE_PREVIEW_ASR", raising=False)
    else:
        monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", value)
    assert config.preview_asr() == want


def test_the_settings_are_registered():
    keys = {s["key"]: s for s in config.SETTINGS}
    assert keys["COMMAND_BRIDGE_FINAL_ASR"]["resolve"] is config.final_asr
    assert keys["COMMAND_BRIDGE_PREVIEW_ASR"]["resolve"] is config.preview_asr
    assert "COMMAND_BRIDGE_COHERE_2B_PYTHON" in keys


def test_the_2b_python_is_the_second_passes_unless_named(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_COHERE_2B_PYTHON", raising=False)
    monkeypatch.setenv("COMMAND_BRIDGE_SECOND_PASS_PYTHON", "C:/venv/python.exe")
    assert config.cohere_2b_python() == "C:/venv/python.exe"
    monkeypatch.setenv("COMMAND_BRIDGE_COHERE_2B_PYTHON", "D:/other/python.exe")
    assert config.cohere_2b_python() == "D:/other/python.exe"


@pytest.mark.parametrize("audio_s,want", [(1.0, 4.0), (8.0, 4.0), (20.0, 10.0), (100.0, 50.0)])
def test_a_turn_waits_for_2b_at_most_four_seconds_or_half_its_length(audio_s, want):
    assert config.final_2b_timeout(audio_s) == pytest.approx(want)


# ------------------------------------------------------------------------------- 5. parakeet leaves the GPU
@pytest.fixture
def models(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_MODELS_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_PARAKEET_DIR", raising=False)
    for d in (config.PREVIEW_DIRS["v2-cpu"], config.PREVIEW_DIRS["v3-cpu"], config.PARAKEET_GPU_DIR):
        (tmp_path / d).mkdir()
    return tmp_path


def test_with_2b_parakeet_runs_on_the_cpu_from_the_previews_int8_model(models, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_PROVIDER", "cuda")
    monkeypatch.delenv("COMMAND_BRIDGE_FINAL_ASR", raising=False)
    assert config.asr_provider() == "cuda" and config.parakeet_dir().endswith(config.PARAKEET_GPU_DIR)
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-2b")
    assert config.asr_provider() == "cpu"
    for pick, want in (("v2-cpu", "v2-cpu"), ("v3-cpu", "v3-cpu"), ("none", "v2-cpu")):
        monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", pick)
        assert config.parakeet_dir().endswith(config.PREVIEW_DIRS[want]), pick


# --------------------------------------------------------------------------------------------- 4. preview none
def test_with_no_preview_nothing_decodes_a_partial(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-2b")
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "none")
    r = asr.Recognizer(engine="parakeet")
    ran = []
    monkeypatch.setattr(r, "_run", lambda *a, **k: ran.append(1) or "partial")
    speech = (np.sin(np.arange(16000) / 5) * 0.3).astype(np.float32)
    assert r.try_transcribe(speech) is None and ran == []
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "v2-cpu")
    assert r.try_transcribe(speech) == "partial"


# ---------------------------------------------------------------------- 7. the reader, with a stand-in worker
WORKER = r'''
import json, sys, time
mode = sys.argv[1]
if mode == "noload":
    print(json.dumps({"error": "the model would not load"}), flush=True); sys.exit(1)
print(json.dumps({"ready": True, "load_s": 0.1, "imports_s": 10.0, "weights_s": 30.0, "warm_s": 2.0}), flush=True)
n = 0
for line in sys.stdin:
    job = json.loads(line)
    n += 1
    if mode == "count":
        print(json.dumps({"id": job["id"], "text": f"job {n}", "decode_s": 0.1}), flush=True); continue
    if mode == "slowfirst":
        if n == 1:
            time.sleep(1.5)
        print(json.dumps({"id": job["id"], "text": f"job {n}", "decode_s": 0.1}), flush=True); continue
    if mode == "slow":
        time.sleep(1.5)
    if mode == "die":
        sys.exit(3)
    if mode == "error":
        print(json.dumps({"id": job["id"], "error": "boom"}), flush=True); continue
    print("a library's own line", flush=True)
    print(json.dumps({"id": job["id"], "text": "Eleven onions." if mode != "blank" else "  ", "decode_s": 0.4}),
          flush=True)
'''


def _reader(tmp_path, mode, monkeypatch, timeout=4.0):
    script = tmp_path / "worker.py"
    script.write_text(WORKER, encoding="utf-8")
    monkeypatch.setattr(config, "final_2b_timeout", lambda audio_s: timeout)
    fails: list = []
    return final_asr.FinalReader([sys.executable, str(script), mode], fail=fails.append), fails


async def _ready(r):
    r.start()
    for _ in range(200):
        if r.ready or r.off:
            return
        await asyncio.sleep(0.05)


BOUND_S = 15.0
"""Every reader test ends within this, red if not: a broken timeout or queue would otherwise wait forever and stall the
whole suite. Its stand-in worker is killed by its own pid either way."""


def _bounded(coro, *readers):
    async def go():
        try:
            return await asyncio.wait_for(coro, BOUND_S)
        except asyncio.TimeoutError:
            pytest.fail(f"the reader did not finish within {BOUND_S:g} s")
        finally:
            for r in readers:
                if r.proc is not None and r.proc.returncode is None:
                    r.proc.kill()
                    await r.proc.wait()
    return asyncio.run(go())


@pytest.mark.parametrize("mode,text,why", [("ok", "Eleven onions.", None), ("error", None, "error"),
                                            ("blank", None, "blank")])
def test_the_reader_returns_2b_text_or_why_not(tmp_path, monkeypatch, mode, text, why):
    r, fails = _reader(tmp_path, mode, monkeypatch)

    async def go():
        await _ready(r)
        got = await r.read(str(tmp_path / "t.wav"), 3.0)
        await r.stop()
        return got
    assert _bounded(go(), r) == (text, why)
    assert fails == []
    # where its start went, from the worker's own ready line, for status: a slow start names its phase
    assert r.status()["load_phases"] == {"imports_s": 10.0, "weights_s": 30.0, "warm_s": 2.0}


def test_a_late_reply_is_late_and_the_next_turn_still_gets_its_own(tmp_path, monkeypatch):
    r, _ = _reader(tmp_path, "slow", monkeypatch, timeout=0.5)

    async def go():
        await _ready(r)
        first = await r.read("a.wav", 3.0)          # 1.5 s worker, 0.5 s wait
        await asyncio.sleep(2.0)                    # its reply arrives and is ignored
        monkeypatch.setattr(config, "final_2b_timeout", lambda audio_s: 4.0)
        second = await r.read("b.wav", 3.0)
        await r.stop()
        return first, second
    first, second = _bounded(go(), r)
    assert first == (None, "late") and second == ("Eleven onions.", None)


def test_turns_that_went_late_in_the_queue_never_reach_the_worker(tmp_path, monkeypatch):
    """No cascade: a slow turn holds the worker, the turns queued behind it go late and are dropped, not decoded one
    by one after it; the next turn is the worker's second job and comes straight back."""
    r, _ = _reader(tmp_path, "slowfirst", monkeypatch, timeout=0.4)

    async def go():
        await _ready(r)
        burst = await asyncio.gather(*(r.read(f"t{i}", 3.0) for i in range(4)))   # the first holds it 1.5 s
        await asyncio.sleep(1.6)
        monkeypatch.setattr(config, "final_2b_timeout", lambda audio_s: 2.0)
        after = await r.read("next", 3.0)
        await r.stop()
        return burst, after
    burst, after = _bounded(go(), r)
    assert burst == [(None, "late")] * 4
    assert after == ("job 2", None), "the three that went late in the queue were never sent to the worker"


@pytest.mark.parametrize("mode", ["noload", "die"])
def test_a_worker_that_will_not_load_or_dies_turns_2b_off_and_says_so(tmp_path, monkeypatch, mode):
    r, fails = _reader(tmp_path, mode, monkeypatch, timeout=1.0)

    async def go():
        await _ready(r)
        if mode == "die":
            await r.read("a.wav", 3.0)
            await asyncio.sleep(0.5)
        got = await r.read("b.wav", 3.0)
        await r.stop()
        return got
    assert _bounded(go(), r) == (None, "off")
    assert fails and "parakeet writes his turns" in fails[0] and r.status()["off"]


def test_before_it_is_ready_a_turn_is_parakeets():
    r = final_asr.FinalReader(["unused"], fail=lambda why: None)
    assert _bounded(r.read("a.wav", 3.0), r) == (None, "loading")


def test_the_worker_runs_2b_in_nf4_on_the_gpu_with_the_language_detected():
    argv = final_asr.worker_argv("py")
    assert argv[1].endswith("second_pass_worker.py")
    assert argv[2:] == ["--model", "2b", "--quant", "nf4", "--device", "cuda", "--language", "auto"]
    from command_bridge import second_pass_worker as w
    assert w.MODELS["2b"] == "CohereLabs/cohere-transcribe-2.0" and w.MODELS["nano"] == w.MODEL


# --------------------------------------------------------- 2 and 3. the turn's text: 2B's, else parakeet's
class _Rec:
    def __init__(self):
        self.calls = 0

    def transcribe(self, samples, piece=False):
        self.calls += 1
        return "A lemon onion."


class _Reader:
    def __init__(self, got):
        self.got, self.wavs, self.falls = got, [], []

    async def read(self, wav, audio_s):
        self.wavs.append((wav, audio_s))
        return self.got

    def fell_back(self, why):
        self.falls.append(why)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "short_turn_lead_s", lambda: 0.0)
    return server.TunnelState("f2b", token=None)


SPEECH = (np.sin(np.arange(32000) / 7) * 0.2).astype(np.float32)     # 2 s


def _decode(state, rec=None):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(server._decode_turn(state, rec or _Rec(), SPEECH, loop, None))
    finally:
        loop.close()


def test_without_the_flag_the_turn_is_parakeets_and_no_2b_is_asked(state):
    assert state.hub.final_2b is None
    assert _decode(state) == "A lemon onion."


def test_with_2b_the_turn_is_2bs_text_carrying_parakeets_and_his_audio_goes_as_pcm(state, monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_PREVIEW_ASR", raising=False)
    state.hub.final_2b = reader = _Reader(("Eleven onions.", None))
    got = _decode(state)
    assert got == "Eleven onions." and got.parakeet == "A lemon onion."
    ((pcm, audio_s),) = reader.wavs
    import base64
    back = np.frombuffer(base64.b64decode(pcm), dtype="<i2")
    assert audio_s == pytest.approx(2.0) and len(back) == len(SPEECH), "the turn itself, as PCM, never a path"
    assert abs(back.astype(np.float32) / 32767 - SPEECH).max() < 1e-3
    (row,) = [e for e in timing.read("f2b") if e.get("stage") == "final_read"]
    assert row["engine"] == "cohere-2b" and "fallback" not in row and "onion" not in json.dumps(row)


@pytest.mark.parametrize("why", ["late", "error", "blank", "loading", "off"])
def test_any_miss_gives_parakeets_text_never_an_empty_turn_and_is_counted(state, why):
    state.hub.final_2b = reader = _Reader((None, why))
    assert _decode(state) == "A lemon onion."
    assert reader.falls == [why]
    (row,) = [e for e in timing.read("f2b") if e.get("stage") == "final_read"]
    assert row["fallback"] == why


def test_his_voice_never_touches_the_disk_for_2b(state, monkeypatch):
    import tempfile
    import wave
    monkeypatch.setattr(tempfile, "mkstemp", lambda *a, **k: pytest.fail("a temp file for his voice"))
    monkeypatch.setattr(wave, "open", lambda *a, **k: pytest.fail("a WAV of his voice"))
    state.hub.final_2b = _Reader(("x", None))
    assert _decode(state) == "x"


def test_with_no_preview_parakeet_decodes_only_when_2b_misses(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "none")
    rec = _Rec()
    state.hub.final_2b = _Reader(("Eleven onions.", None))
    got = _decode(state, rec)
    assert got == "Eleven onions." and got.parakeet is None and rec.calls == 0
    state.hub.final_2b = _Reader((None, "late"))
    assert _decode(state, rec) == "A lemon onion." and rec.calls == 1


def test_with_no_preview_nothing_is_cut_into_pieces_while_he_speaks(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-2b")
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "none")
    assert config.asr_commit_pause_ms() == 0
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "v2-cpu")
    assert config.asr_commit_pause_ms() > 0


def test_the_turn_record_keeps_parakeets_reading_beside_2bs():
    src = open(server.__file__, encoding="utf-8").read()
    assert 'parakeet_final = getattr(text, "parakeet", None)' in src
    assert '"parakeet": parakeet_final}' in src


def test_the_worker_reads_pcm_jobs():
    from command_bridge import second_pass_worker as w
    out = w.read_pcm(final_asr.pcm_b64(SPEECH))
    assert len(out) == len(SPEECH) and abs(out - SPEECH).max() < 1e-3


def test_the_workers_job_loop_decodes_a_pcm_job(monkeypatch):
    """Through the worker's own loop: a {"id", "pcm"} job is decoded from the PCM, no file named or opened."""
    import queue

    from command_bridge import second_pass_worker as w
    q: queue.SimpleQueue = queue.SimpleQueue()
    q.put(json.dumps({"id": 7, "pcm": final_asr.pcm_b64(SPEECH)}))
    q.put("not json: the end of this test")
    monkeypatch.setattr(w, "jobs", lambda: q)
    monkeypatch.setattr(w, "load", lambda *a, **k: (lambda x: f"{len(x)} samples"))
    monkeypatch.setattr(w, "read_wav", lambda path: pytest.fail("a PCM job must not be read from a file"))
    monkeypatch.setattr(sys, "argv", ["worker", "--model", "2b", "--quant", "nf4"])
    out = []
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(write=out.append, flush=lambda: None))
    with pytest.raises(ValueError):
        w.main()
    rows = [json.loads(s) for s in "".join(out).splitlines() if s.strip()]
    assert rows[0]["ready"] is True and rows[0]["model"] == "2b"
    assert rows[1] == {"id": 7, "text": f"{len(SPEECH)} samples", "decode_s": rows[1]["decode_s"]}


def test_the_worker_warms_up_on_silence_before_it_says_ready_and_is_not_ready_if_that_fails(monkeypatch):
    """The first decode after a load is cold and can run past the 4 s limit, which would send the first turn to parakeet.
    So one decode of a second of silence runs before ready; a model that cannot do that says why and never is ready."""
    import queue

    from command_bridge import second_pass_worker as w
    for fails in (False, True):
        seen: list = []
        q: queue.SimpleQueue = queue.SimpleQueue()
        q.put("not json: the end of this test")

        def decode(x, _fails=fails, _seen=seen):
            _seen.append((len(x), float(abs(x).max())))
            if _fails:
                raise RuntimeError("no kernel image")
            return ""
        monkeypatch.setattr(w, "jobs", lambda _q=q: _q)
        monkeypatch.setattr(w, "load", lambda *a, _d=decode, **k: _d)
        monkeypatch.setattr(sys, "argv", ["worker", "--model", "2b", "--quant", "nf4"])
        out: list = []
        monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(write=out.append, flush=lambda: None))
        if fails:
            assert w.main() == 1
        else:
            with pytest.raises(ValueError):
                w.main()
        rows = [json.loads(s) for s in "".join(out).splitlines() if s.strip()]
        assert seen == [(16000, 0.0)], "one second of silence, decoded before anything else"
        if fails:
            assert rows == [{"error": "the model would not decode: RuntimeError: no kernel image"}]
        else:
            assert rows[0]["ready"] is True and "warm_s" in rows[0]


# --------------------------------------------------------------------- 5 and 6. start, status and doctor
def _no_real_worker(monkeypatch):
    """A start that should be refused and is not fails here at once, never by loading a real model (with the GPU guard
    dropped, that load hung the suite)."""
    def started(*a, **k):
        pytest.fail("the 2B worker was started")
    monkeypatch.setattr(final_asr, "FinalReader", started)


def test_the_worker_is_not_started_below_its_gpu_memory_or_with_no_python(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-2b")
    st = server.TunnelState("f2c", token=None)
    app = {"port": 9999, "state": st}
    _no_real_worker(monkeypatch)
    monkeypatch.setenv("COMMAND_BRIDGE_COHERE_2B_PYTHON", sys.executable)
    monkeypatch.setattr(server, "_gpu_free_mib", lambda: config.FINAL_2B_VRAM_MIN_MIB - 1)
    asyncio.run(server._start_final_2b(app))
    assert st.hub.final_2b is None and "parakeet writes his turns" in st.errors["final_asr"]
    monkeypatch.setenv("COMMAND_BRIDGE_COHERE_2B_PYTHON", "")
    monkeypatch.setenv("COMMAND_BRIDGE_SECOND_PASS_PYTHON", "")
    asyncio.run(server._start_final_2b(app))
    assert st.hub.final_2b is None and "COHERE_2B_PYTHON" in st.errors["final_asr"]


def test_off_by_default_nothing_starts(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_FINAL_ASR", raising=False)
    st = server.TunnelState("f2d", token=None)
    _no_real_worker(monkeypatch)
    asyncio.run(server._start_final_2b({"port": 9999, "state": st}))
    assert st.hub.final_2b is None and "final_asr" not in st.errors


def test_status_names_what_writes_his_turns(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("f2e", token=None)
    monkeypatch.delenv("COMMAND_BRIDGE_FINAL_ASR", raising=False)
    assert st.snapshot()["asr_final"] == {"engine": "parakeet"}
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-2b")
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "none")
    r = final_asr.FinalReader(["x"], fail=lambda why: None)
    r.fell_back("late")
    st.hub.final_2b = r
    got = st.snapshot()["asr_final"]
    assert got["engine"] == "cohere-2b-nf4" and got["preview"] == "none" and got["fallbacks"] == {"late": 1}


@pytest.mark.parametrize("engine,modules,model", [
    ("cohere-2b", "torch,transformers,bitsandbytes", "models--CohereLabs--cohere-transcribe-2.0"),
    ("cohere-nano", "torch,transformers", "models--CohereLabs--cohere-transcribe-2.0-nano")])
def test_doctor_checks_the_cohere_python_and_the_model_only_when_the_flag_is_on(monkeypatch, tmp_path, engine,
                                                                                 modules, model):
    """Through the doctor's own check: the probe asks the named Python for each engine's modules (Nano needs no
    bitsandbytes), and the model folder is that engine's. A Python with none of them is red and names them."""
    from command_bridge import cli
    monkeypatch.setenv("HF_HOME", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_COHERE_2B_PYTHON", sys.executable)
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", engine)
    seen = []

    def run(argv, **k):
        seen.append(argv[2])
        return types.SimpleNamespace(returncode=0, stdout=modules + "\n", stderr="")
    import subprocess
    monkeypatch.setattr(subprocess, "run", run)
    got = cli._cohere_final_check(engine, "x", tuple(modules.split(",")), model)
    assert not got["ok"] and f"missing: {modules}" in got["detail"] and model in got["detail"]
    assert all(f"'{m}'" in seen[0] for m in modules.split(",")) and ("bitsandbytes" in seen[0]) == (engine == "cohere-2b")
    (tmp_path / "hub" / model).mkdir(parents=True)
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: types.SimpleNamespace(returncode=0, stdout="\n", stderr=""))
    assert cli._cohere_final_check(engine, "x", tuple(modules.split(",")), model)["ok"]
    src = open(cli.__file__, encoding="utf-8").read()
    i = src.index('if config.final_asr() == "cohere-2b":')
    assert f'"{engine}"' in src[i:i + 900] and model in src[i:i + 900]


# ------------------------------------------------------------------- cohere-nano: Nano on the CPU, no GPU at all
def test_nano_is_a_final_and_takes_the_preview_but_leaves_the_parakeet_provider_alone(models, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-nano")
    assert config.final_asr() == "cohere-nano" and config.cohere_final()
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_PROVIDER", "cuda")
    assert config.asr_provider() == "cuda", "only 2B holds a GPU; Nano never forces parakeet's provider"
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_PROVIDER", "cpu")
    for pick, want in (("v2-cpu", "v2-cpu"), ("v3-cpu", "v3-cpu"), ("none", "v2-cpu")):
        monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", pick)
        assert config.parakeet_dir().endswith(config.PREVIEW_DIRS[want]), pick
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "none")
    assert config.asr_commit_pause_ms() == 0
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "parakeet")
    assert not config.cohere_final()


def test_with_nano_and_no_preview_nothing_decodes_a_partial(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-nano")
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "none")
    r = asr.Recognizer(engine="parakeet")
    monkeypatch.setattr(r, "_run", lambda *a, **k: "partial")
    speech = (np.sin(np.arange(16000) / 5) * 0.3).astype(np.float32)
    assert r.try_transcribe(speech) is None
    monkeypatch.setenv("COMMAND_BRIDGE_PREVIEW_ASR", "v2-cpu")
    assert r.try_transcribe(speech) == "partial", "the default: parakeet live words while Nano writes the turn"


def test_the_nano_worker_runs_on_the_cpu_in_english_with_its_own_threads():
    argv = final_asr.worker_argv("py", "cohere-nano")
    assert argv[1].endswith("second_pass_worker.py")
    assert argv[2:] == ["--model", "nano", "--device", "cpu", "--threads", str(config.FINAL_NANO_THREADS),
                        "--language", "en", "--nice", str(config.FINAL_NANO_NICE)]
    assert config.FINAL_NANO_NICE > 0, "measured at low priority, so it runs at low priority"
    assert final_asr.worker_argv("py") == final_asr.worker_argv("py", "cohere-2b"), "2B's line is unchanged"


def test_the_worker_lowers_its_own_priority_when_told(monkeypatch):
    import queue

    from command_bridge import second_pass_worker as w
    for flag, want in ((["--nice", "10"], [10]), ([], [])):
        niced: list = []
        q: queue.SimpleQueue = queue.SimpleQueue()
        q.put("not json: the end of this test")
        monkeypatch.setattr(w.os, "nice", niced.append, raising=False)
        monkeypatch.setattr(w, "jobs", lambda _q=q: _q)
        monkeypatch.setattr(w, "load", lambda *a, **k: (lambda x: ""))
        monkeypatch.setattr(sys, "argv", ["worker", "--model", "nano", *flag])
        monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(write=lambda s: None, flush=lambda: None))
        with pytest.raises(ValueError):
            w.main()
        assert niced == want


def test_nano_starts_with_no_gpu_check_and_says_its_name(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-nano")
    monkeypatch.setenv("COMMAND_BRIDGE_COHERE_2B_PYTHON", sys.executable)
    monkeypatch.setattr(server, "_gpu_free_mib", lambda: pytest.fail("Nano asked for GPU memory"))
    made = []

    class _Fake:
        def __init__(self, argv, fail, engine="cohere-2b"):
            made.append((argv, engine))

        def start(self):
            pass
    monkeypatch.setattr(final_asr, "FinalReader", _Fake)
    st = server.TunnelState("f2n", token=None)
    asyncio.run(server._start_final_2b({"port": 9999, "state": st}))
    ((argv, engine),) = made
    assert engine == "cohere-nano" and argv[2:4] == ["--model", "nano"] and "final_asr" not in st.errors
    monkeypatch.setenv("COMMAND_BRIDGE_COHERE_2B_PYTHON", "")
    monkeypatch.setenv("COMMAND_BRIDGE_SECOND_PASS_PYTHON", "")
    st2 = server.TunnelState("f2n2", token=None)
    asyncio.run(server._start_final_2b({"port": 9999, "state": st2}))
    assert "cohere-nano needs" in st2.errors["final_asr"] and "bitsandbytes" not in st2.errors["final_asr"]


def test_status_and_the_stamp_name_nano(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_FINAL_ASR", "cohere-nano")
    assert state.snapshot()["asr_final"]["engine"] == "cohere-nano-cpu", "not started yet, still named"
    r = final_asr.FinalReader(["x"], fail=lambda why: None, engine="cohere-nano")
    assert r.status()["engine"] == "cohere-nano-cpu"
    reader = _Reader(("Eleven onions.", None))
    reader.engine = "cohere-nano"
    state.hub.final_2b = reader
    assert _decode(state) == "Eleven onions."
    (row,) = [e for e in timing.read("f2b") if e.get("stage") == "final_read"]
    assert row["engine"] == "cohere-nano"


def test_a_nano_that_will_not_load_names_itself(tmp_path, monkeypatch):
    script = tmp_path / "worker.py"
    script.write_text(WORKER, encoding="utf-8")
    fails: list = []
    r = final_asr.FinalReader([sys.executable, str(script), "noload"], fail=fails.append, engine="cohere-nano")

    async def go():
        await _ready(r)
        got = await r.read("b", 3.0)
        await r.stop()
        return got
    assert _bounded(go(), r) == (None, "off")
    assert fails and fails[0].startswith("cohere-nano is off") and "parakeet writes his turns" in fails[0]
