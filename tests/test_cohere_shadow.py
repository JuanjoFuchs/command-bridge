"""scripts/cohere_shadow.py: each turn of his is decoded from its own kept audio, the samples parakeet heard, and nothing
else: never cut from the session WAV, so a next turn that starts close behind never leaks into it.

Made-up audio and turns only: no model (the decoder is a recorder), no WAV of his, no server.
"""
import datetime as dt
import importlib.util
import json
import os
import wave

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("cohere_shadow", os.path.join(ROOT, "scripts", "cohere_shadow.py"))
assert _spec and _spec.loader
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

SR = 16000


def tone(hz: float, seconds: float) -> np.ndarray:
    return (0.3 * np.sin(2 * np.pi * hz * np.arange(int(SR * seconds)) / SR)).astype(np.float32)


def write_wav(path, x: np.ndarray, rate: int = SR, channels: int = 1) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pcm = (np.clip(x, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.repeat(pcm, channels).tobytes() if channels > 1 else pcm.tobytes())


def turn(tid: int, t_start: float, t_end: float, text: str) -> dict:
    return {"id": tid, "from": "him", "wall": "2026-01-02T10:00:00+00:00", "t_start": t_start, "t_end": t_end,
            "text": text}


def run_shadow(monkeypatch, sessions, the_turns):
    heard = {}
    calls = []

    def fake_load(device, threads):
        def decode(x):
            calls.append(np.asarray(x, dtype=np.float32))
            return f"clip {len(calls)}"
        return decode
    monkeypatch.setattr(cs, "load_cohere", fake_load)
    monkeypatch.setattr(cs, "turns", lambda args: the_turns)
    monkeypatch.setattr(cs, "below_normal", lambda: None)
    out = os.path.join(sessions, "cohere-shadow.jsonl")
    assert cs.main(["--sessions", str(sessions), "--session", "s", "--device", "cpu", "--once",
                    "--since", "2026-01-01T00:00", "--out", out]) == 0
    rows = [json.loads(line) for line in open(out, encoding="utf-8")]
    for r, x in zip([r for r in rows if "cohere" in r], calls, strict=True):
        heard[r["turn"]] = x
    return heard, rows


def test_each_turn_is_decoded_from_its_own_kept_audio_when_the_next_starts_close_behind(tmp_path, monkeypatch):
    # turn 1 is a 440 Hz tone for 1.0 s; turn 2, a 880 Hz tone, starts 0.05 s after it in the session WAV. A cut by
    # the segmenter clock with any air either side takes 880 Hz samples into turn 1: the kept file has none
    one, two = tone(440, 1.0), tone(880, 1.0)
    gap = np.zeros(int(SR * 0.05), dtype=np.float32)
    write_wav(tmp_path / "s.wav", np.concatenate([np.zeros(SR, np.float32), one, gap, two]))
    write_wav(tmp_path / "s.turn-audio" / "1.wav", one)
    write_wav(tmp_path / "s.turn-audio" / "2.wav", two)
    heard, _ = run_shadow(monkeypatch, tmp_path, [turn(1, 1.0, 2.0, "one"), turn(2, 2.05, 3.05, "two")])
    np.testing.assert_allclose(heard[1], one, atol=1e-4)
    np.testing.assert_allclose(heard[2], two, atol=1e-4)


def test_a_turn_with_no_kept_audio_is_logged_and_never_cut_from_the_session_wav(tmp_path, monkeypatch):
    write_wav(tmp_path / "s.wav", tone(440, 3.0))                        # the audio is there, but not kept
    heard, rows = run_shadow(monkeypatch, tmp_path, [turn(7, 1.0, 2.0, "seven")])
    assert heard == {}
    assert [r["error"] for r in rows if r.get("turn") == 7] == ["no_kept_audio"]


@pytest.mark.parametrize("out", ["rescore.jsonl", "cohere-shadow.txt", "../cohere-shadow-2.jsonl", "sub/cohere-shadow-2.jsonl"])
def test_a_rescore_that_would_never_expire_is_refused_before_any_turn_is_read(tmp_path, monkeypatch, capsys, out):
    """The server drops his words by the file's name and folder: one it would not find keeps them for good."""
    (tmp_path / "sessions" / "sub").mkdir(parents=True)
    monkeypatch.setattr(cs, "load_cohere", lambda *a: pytest.fail("it went on"))
    with pytest.raises(SystemExit) as e:
        cs.main(["--sessions", str(tmp_path / "sessions"), "--once", "--out", out])
    assert e.value.code == 2 and "cohere-shadow*.jsonl" in capsys.readouterr().err
    assert not [f for f in tmp_path.rglob("*") if f.is_file()]


def test_a_kept_file_in_another_format_is_not_read(tmp_path):
    write_wav(tmp_path / "s.turn-audio" / "3.wav", tone(440, 0.5), rate=8000)
    write_wav(tmp_path / "s.turn-audio" / "4.wav", tone(440, 0.5), channels=2)
    assert cs.kept_audio(str(tmp_path), "s", 3) is None
    assert cs.kept_audio(str(tmp_path), "s", 4) is None
    assert cs.kept_audio(str(tmp_path), "s", 5) is None


def test_since_takes_a_time_today_or_a_moment_on_another_day():
    now = dt.datetime(2026, 1, 3, 9, 0).astimezone()
    assert cs.parse_since(None, now) == now
    assert cs.parse_since("08:30", now) == dt.datetime(2026, 1, 3, 8, 30).astimezone()
    assert cs.parse_since("2026-01-01T06:00", now) == dt.datetime(2026, 1, 1, 6, 0).astimezone()


def test_word_diff_reports_only_the_changed_words():
    d = cs.word_diff("Row past the gold boy slowly.", "Row past the old buoy slowly.")
    assert d == [{"op": "replace", "parakeet": "gold boy", "cohere": "old buoy"}]
