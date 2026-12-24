"""`voicecheck_replay.py build` places a recording on the turn log's clock by its sound, and builds nothing when it can't.

Made-up sound only: bursts of noise where the made-up log says somebody spoke.
"""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import wave

import numpy as np
import pytest

from command_bridge import asr

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "voicecheck_replay.py"
spec = importlib.util.spec_from_file_location("corpus_replay", SCRIPT)
assert spec and spec.loader
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)
SR = replay.SR


LEAD = asr.PREROLL_S


def logged(said, late=1.0):
    """The log's times for what was said: from a little before the first sound to `late` after the last."""
    return [{**t, "t_start": t["t_start"] - LEAD, "t_end": t["t_end"] + late} for t in said]


def talk(count=30, seed=3, start=4.0):
    """When the sound of each turn is there: uneven length and spacing, as a talk has."""
    rng, at, out = np.random.default_rng(seed), start, []
    for i in range(count):
        dur = float(rng.uniform(0.8, 7.0))
        out.append({"id": i, "text": "words", "addressed": True, "t_start": round(at, 2), "t_end": round(at + dur, 2)})
        at += dur + float(rng.uniform(1.0, 12.0))
    return out


def sound(turns, t0, seconds, seed=5):
    """The recording that began at `t0` on the log's clock."""
    rng = np.random.default_rng(seed)
    a = 0.001 * rng.standard_normal(int(seconds * SR))
    for t in turns:
        s, e = int((t["t_start"] - t0) * SR), int((t["t_end"] - t0) * SR)
        if e > 0 and s < a.size:
            part = a[max(0, s):e]
            part += 0.08 * rng.standard_normal(part.size)
    return a.astype(np.float32)


@pytest.mark.parametrize("t0", [0.0, 50.0, -2.0])
def test_the_clock_is_found_from_the_sound(t0):
    got = replay.find_t0(sound(talk(), t0, 150), logged(talk()))
    assert got["ok"] and abs(got["t0"] - t0) <= 0.05, got


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("late", [0.0, 1.0, 2.5])
def test_a_turn_logged_as_ending_late_does_not_cut_its_start(seed, late):
    """The sound fits anywhere between a turn's start and its late end; the start decides."""
    said = talk(seed=seed)
    got = replay.find_t0(sound(said, 40.0, 150), logged(said, late))
    assert got["ok"] or late > 1.0, "ends that late may be refused, never placed wrong"
    assert not got["ok"] or abs(got["t0"] - 40.0) <= 0.05, got


def test_sound_nobody_logged_does_not_move_it():
    a = sound(talk(), 40.0, 150)
    for s in (20, 71, 118):                                  # a chair, a door, a cough
        a[s * SR:s * SR + SR] += 0.1 * np.random.default_rng(s).standard_normal(SR).astype(np.float32)
    got = replay.find_t0(a, logged(talk()))
    assert got["ok"] and abs(got["t0"] - 40.0) <= 0.05, got


def test_another_talk_s_recording_is_refused():
    assert replay.find_t0(sound(talk(seed=8), 0.0, 150), talk())["ok"] is False


def test_two_places_that_fit_alike_are_refused():
    """A talk said twice the same way: the sound can't tell which time it was."""
    once = talk(count=8)
    span = once[-1]["t_end"] + 30
    twice = once + [{**t, "t_start": t["t_start"] + span, "t_end": t["t_end"] + span} for t in once]
    got = replay.find_t0(sound(once, 0.0, once[-1]["t_end"] + 2), twice)
    assert got["match"] > 0.9 and got["ok"] is False, got


@pytest.mark.parametrize("audio", [np.zeros(SR * 60, np.float32), np.zeros(10, np.float32)])
def test_silence_and_a_scrap_are_refused(audio):
    assert replay.find_t0(audio, talk())["ok"] is False


def test_a_few_turns_are_too_few():
    turns = talk(count=4)
    assert replay.find_t0(sound(turns, 0.0, 60), turns)["ok"] is False


def test_a_weak_match_is_refused_though_no_other_place_comes_near():
    """Most of what is said in the recording is in no log: the place may be right, and it is still not enough."""
    got = replay.find_t0(sound(talk(count=60), 0.0, 400), logged(talk(count=60))[::4])
    assert 0 < got["match"] < replay.T0_MIN_MATCH and got["match"] - got["next_best"] >= replay.T0_MIN_LEAD, got
    assert got["t0"] is not None and got["ok"] is False, got


def test_only_the_last_run_of_the_server_counts(tmp_path):
    """The clock starts again with the server, so an earlier run's turns lie on another one."""
    first, second = talk(count=6, seed=9), talk(count=4)
    wordless = {**second[-1], "id": 99, "text": ""}
    log = tmp_path / "main.jsonl"
    log.write_text("".join(json.dumps(t) + "\n" for t in [*first, *second, wordless]), encoding="utf-8")
    assert replay.last_run(str(log)) == second


def session(folder, turns, audio):
    folder.mkdir()
    # an older server run first, its clock further on: only the last run counts
    old = [{**t, "t_start": t["t_start"] + 5000, "t_end": t["t_end"] + 5000} for t in talk(count=6, seed=9)]
    (folder / "main.jsonl").write_text("".join(json.dumps(t) + "\n" for t in old + turns), encoding="utf-8")
    with wave.open(str(folder / "main.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(replay.to_pcm(audio))


def build(tmp_path):
    out = tmp_path / "corpus"
    r = subprocess.run([sys.executable, str(SCRIPT), "build", "--out", str(out)], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "COMMAND_BRIDGE_REPLAY_SESSIONS": str(tmp_path / "sessions")})
    return r, out


def test_build_takes_the_running_session_and_cuts_each_turn_where_it_was_said(tmp_path):
    session(tmp_path / "sessions", logged(talk()), sound(talk(), 50.0, 150))
    r, out = build(tmp_path)
    assert r.returncode == 0, r.stderr
    rows = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert {x["bucket"] for x in rows} >= {"live", "quiet"} and min(x["turn"] for x in rows) > 0
    for x in rows:
        a = replay.read_wav(str(out / "speech" / x["file"]))[int(x["lead_s"] * SR):]
        begin = int(LEAD * SR)
        assert np.abs(a[:begin - SR // 20]).max() < 0.01, "its lead is quiet"
        assert float(np.sqrt(np.mean(a[begin + SR // 20:begin + SR // 2] ** 2))) > 0.05, "then it begins at once"


def test_build_refuses_a_recording_it_cannot_place(tmp_path):
    session(tmp_path / "sessions", talk(), sound(talk(seed=8), 0.0, 150))
    r, out = build(tmp_path)
    assert r.returncode == 1 and "can't be placed" in r.stderr and not out.exists()
