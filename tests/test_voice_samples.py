"""scripts/voice_samples.py with stand-ins for the voice and the recognizer: no model loads."""
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import voice_samples as vs  # noqa: E402


def test_each_voice_is_written_and_heard_back_at_16k(tmp_path):
    written, heard_at = [], []
    pcm = struct.pack("<4800h", *([1000] * 4800))                         # 0.2 s at 24 kHz

    def hear(x):
        heard_at.append(x.size)
        return "hola  soy tu agente"
    rows = vs.samples(["em_alex", "ef_dora"], "Hola, soy tu agente.", str(tmp_path), 1.0,
                      lambda t, v, s: (pcm, 24000), lambda p, b, r: written.append((Path(p).name, r)), hear,
                      lambda t, v: f"{v}:{t}")
    assert [r["voice"] for r in rows] == ["em_alex", "ef_dora"]
    assert written == [("em_alex.wav", 24000), ("ef_dora.wav", 24000)]
    assert heard_at == [3200, 3200]                                       # 0.2 s at 16 kHz
    assert rows[0]["heard"] == "hola soy tu agente" and rows[0]["seconds"] == 0.2
    assert rows[1]["handed"] == "ef_dora:Hola, soy tu agente."


def test_each_sample_is_synthesized_in_its_own_voice(tmp_path):
    """Three samples in one voice would pass a stand-in synth that ignores the voice: the voice each call gets is the
    voice its file is named for."""
    asked = []

    def synth(t, v, s):
        asked.append(v)
        return b"\0\0" * 10, 16000
    rows = vs.samples(["em_alex", "ef_dora", "em_santa"], "Hola.", str(tmp_path), 1.0, synth,
                      lambda p, b, r: None, None, lambda t, v: t)
    assert asked == ["em_alex", "ef_dora", "em_santa"]
    assert [Path(r["wav"]).stem for r in rows] == asked


def test_the_real_synth_is_handed_the_voice(monkeypatch, tmp_path):
    """main's synth closure passes each voice through to tts.synthesize, not a default."""
    from command_bridge import tts
    asked = []

    def synth(text, voice=None, speed=1.0, backend=None):
        asked.append((voice, backend))
        return b"\0\0" * 10, 16000
    monkeypatch.setattr(tts, "synthesize", synth)
    for key in ("COMMAND_BRIDGE_TTS", "COMMAND_BRIDGE_TTS_PROVIDER", "COMMAND_BRIDGE_TTS_THREADS"):
        monkeypatch.setenv(key, "")                    # main sets these; teardown puts them back
    vs.main(["--out", str(tmp_path), "--no-asr", "--voices", "ef_dora,em_santa"])
    assert asked == [("ef_dora", "kokoro"), ("em_santa", "kokoro")]


def test_without_a_recognizer_nothing_is_heard(tmp_path):
    rows = vs.samples(["em_alex"], "Hola.", str(tmp_path), 1.0, lambda t, v, s: (b"\0\0" * 10, 16000),
                      lambda p, b, r: None, None, lambda t, v: t)
    assert "heard" not in rows[0]


def test_the_voice_never_runs_on_the_gpu(monkeypatch, tmp_path):
    seen = {}

    def stop(*a, **k):
        import os
        seen.update(tts=os.environ.get("COMMAND_BRIDGE_TTS"), provider=os.environ.get("COMMAND_BRIDGE_TTS_PROVIDER"),
                    threads=os.environ.get("COMMAND_BRIDGE_TTS_THREADS"))
        raise SystemExit(0)
    monkeypatch.setattr(vs, "samples", stop)
    monkeypatch.setenv("COMMAND_BRIDGE_TTS_PROVIDER", "cuda")
    monkeypatch.setenv("COMMAND_BRIDGE_TTS_THREADS", "0")
    try:
        vs.main(["--out", str(tmp_path), "--no-asr"])
    except SystemExit:
        pass
    assert seen == {"tts": "kokoro", "provider": "cpu", "threads": "4"}, "a cap, so the session is explicitly CPU"
