"""The real model on his real audio, through the real `_on_audio`.

Noise: the clips ASR returned empty on 2026-11-06, soldering at the desk on the SoloCast. Speech: his logged
turns, cut from the session WAVs by the turn log, picked for what is hard: the quietest, the shortest.

His audio is never committed (`sessions/` and `*.wav` are gitignored), so these need a corpus built outside
the repo, and they SKIP without one:

    python scripts/voicecheck_replay.py build --out <dir>
    COMMAND_BRIDGE_VOICE_CORPUS=<dir> python -m pytest tests/test_voicecheck_replay.py

`python scripts/voicecheck_replay.py noise|speech` is the same replay over everything, for the numbers.
"""
import asyncio
import glob
import importlib.util
import json
import os
from typing import Any

import numpy as np
import pytest

from command_bridge import config

CORPUS =os.environ.get("COMMAND_BRIDGE_VOICE_CORPUS")
pytestmark = pytest.mark.skipif(not CORPUS or not os.path.isdir(CORPUS),
                                reason="needs COMMAND_BRIDGE_VOICE_CORPUS: his audio isn't in the repo")

_spec = importlib.util.spec_from_file_location(
    "voicecheck_replay", os.path.join(os.path.dirname(__file__), "..", "scripts", "voicecheck_replay.py"))
assert _spec and _spec.loader
replay: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(replay)

SR = 16000


@pytest.fixture(scope="module")
def model():
    return replay.load_model()


@pytest.fixture(autouse=True)
def scratch(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")


def noise_clips() -> list[str]:
    return sorted(glob.glob(os.path.join(CORPUS or "", "noise", "*.wav")))


def manifest() -> list[dict]:
    with open(os.path.join(CORPUS or "", "manifest.json"), encoding="utf-8") as fh:
        return json.load(fh)


def speech(row: dict) -> np.ndarray:
    return replay.read_wav(os.path.join(CORPUS or "", "speech", row["file"]))


def spoken_part(row: dict) -> np.ndarray:
    return speech(row)[int(row["lead_s"] * SR):]


def refusals_during(model: Any, audio: np.ndarray, lead: np.ndarray | None = None) -> list[bool]:
    """Per 40 ms frame of `audio`: would `say` be refused right now?"""
    state = replay.make_state(model, "words")
    frames: list[bool] = []

    async def go() -> None:
        await replay.feed(state, replay.room(replay.PRE_ROOM_S) if lead is None else lead)
        await replay.feed(state, audio, lambda s: frames.append(bool(s.reply_held())))

    asyncio.run(go())
    return frames


def noise_bed(seconds: float) -> np.ndarray:
    """His real desk noise, looped: tool sounds, one after another."""
    parts = [replay.read_wav(p) for p in noise_clips()]
    bed = np.concatenate(parts)
    return np.tile(bed, int(seconds * SR / bed.size) + 1)[:int(seconds * SR)]


def test_his_desk_noise_never_counts_as_him(model):
    clips = noise_clips()
    assert len(clips) >= 15, "the corpus lost its noise clips"
    results = [replay.replay_clip(model, replay.read_wav(p)) for p in clips]
    assert sum(r["energy_refuses"] for r in results) >= len(clips) - 2, "fixture: energy must have refused these"
    assert [os.path.basename(c) for c, r in zip(clips, results, strict=True) if r["check_refuses"]] == []


def test_his_quiet_and_short_turns_refuse(model):
    """A false negative means talking over him. The count is pinned, not hoped."""
    missed = []
    rows = [r for r in manifest() if r["bucket"] in ("quiet", "short")]
    assert len(rows) >= 40
    for row in rows:
        frames = refusals_during(model, spoken_part(row))
        if not any(frames):
            missed.append((row["turn"], row["text"][:40], round(row["rms"], 4)))
    assert missed == []


def test_once_his_voice_is_caught_nothing_inside_his_turn_lets_an_agent_in(model, monkeypatch):
    """His turns today on the mic he's on, with whatever the desk did during them. Replayed with the audio
    that led into each one, so the utterance opens where it opened."""
    rows = [r for r in manifest() if r["bucket"] == "live"] or manifest()     # `--live-wav` is optional in a build
    assert rows
    monkeypatch.setenv("COMMAND_BRIDGE_MODELS_DIR", replay.live_models_dir())   # where an utterance closes matters here
    turn = replay.turn_model()
    released = []
    for row in rows:
        state = replay.make_state(model, "words", turn=turn)
        frames: list[tuple[bool, bool, int]] = []

        async def go(state=state, row=row, frames=frames) -> None:   # this turn's, bound explicitly
            await replay.feed(state, replay.room(0.5))
            await replay.feed(state, speech(row), lambda s: frames.append(
                (replay.energy_rule(s), bool(s.reply_held()), s.voice_check._voiced_windows)))

        asyncio.run(go())
        spoken = int(row["lead_s"] * SR / replay.FRAME)
        first = next((i for i, f in enumerate(frames) if i >= spoken and f[1]), None)
        assert first is not None, f"turn {row['turn']} was never refused"
        # A release is his utterance, already confirmed, letting a say through with more of his voice still to
        # come. Not noise after his last word, which SHOULD be let through; not a sound opening a new utterance
        # that hasn't held a voice yet, which lets a say through until he speaks and is the check working; not a
        # pause longer than the hold, where a quiet room would have closed the turn too (turn 19992 has one, about
        # 4.7 s, and a say gets through in its last second).
        last_voice = next((i for i in range(len(frames) - 1, first, -1)
                           if frames[i][2] > frames[i - 1][2]), first)
        hold_frames = config.VOICE_CHECK_HOLD_MS / (1000 * replay.FRAME / SR)
        gaps, voiced_at = 0, first
        for i in range(first, last_voice):
            energy, check, voiced = frames[i]
            if i and voiced > frames[i - 1][2]:
                voiced_at = i
            if energy and not check and voiced >= config.VOICE_CHECK_CONFIRM_WINDOWS and i - voiced_at < hold_frames - 2:
                gaps += 1
        if gaps:
            released.append((row["turn"], gaps * 40))
    assert released == []


def test_his_soft_speech_turned_down_12_db_refuses(model):
    """Softer than anything in the corpus, with the voice itself unchanged: a whisper-side check on the
    model, not only on how loud he happened to be that day."""
    missed = []
    rows = [r for r in manifest() if r["bucket"] == "quiet"]
    assert len(rows) >= 20
    for row in rows:
        frames = refusals_during(model, spoken_part(row) * 0.25)
        if not any(frames):
            missed.append((row["turn"], row["text"][:40]))
    assert missed == []


def test_the_moment_after_a_pause_inside_an_open_utterance_refuses(model):
    """His own words, a second's quiet, more of his words: refused all through the pause."""
    row = next(r for r in manifest() if r["bucket"] == "long")
    word = spoken_part(row)[:SR * 2]
    frames = refusals_during(model, np.concatenate([word, replay.room(1.0, 3), word]))
    spoken = int(2 * SR / replay.FRAME)
    assert any(frames[:spoken]), "he must have been caught at all"
    start = next(i for i, f in enumerate(frames) if f)
    assert all(frames[start:]), "a gap after confirm is a gap to talk over him in"


def test_noise_then_speech_in_one_utterance_refuses_on_his_voice_only(model):
    row = next(r for r in manifest() if r["bucket"] == "long")
    noise = noise_bed(4.0)
    words = spoken_part(row)[:SR * 3]
    frames = refusals_during(model, np.concatenate([noise, words]))
    at = int(noise.size / replay.FRAME)
    assert not any(frames[:at]), "the noise part must not refuse"
    assert any(frames[at:]), "his voice inside the same utterance must"


def test_speech_then_noise_in_one_utterance_releases_after_he_stops(model):
    row = next(r for r in manifest() if r["bucket"] == "long")
    words = spoken_part(row)[:SR * 3]
    frames = refusals_during(model, np.concatenate([words, noise_bed(12.0)]))
    at = int(words.size / replay.FRAME)
    assert any(frames[:at]), "his voice must refuse"
    assert not frames[-1], "and his desk noise, going on, must stop refusing"


def test_his_speech_over_continuous_noise_refuses(model):
    """The mix is the audio's own sum: the room's noise under each of his hard turns."""
    rows = [r for r in manifest() if r["bucket"] == "long"][:8]
    assert rows
    for row in rows:
        words = spoken_part(row)[:SR * 4]
        bed = noise_bed(4.0 + words.size / SR)
        mixed = bed.copy()
        mixed[-words.size:] += words
        frames = refusals_during(model, np.clip(mixed, -1, 1))
        at = bed.size - words.size
        assert any(frames[int(at / replay.FRAME):]), f"talked over turn {row['turn']}"


def test_the_cost_on_the_audio_path_is_small(model):
    """A window is 32 ms of audio. Under 2 ms is the whole budget on a busy machine, one thread."""
    replay.replay_clip(model, replay.read_wav(noise_clips()[0]))
    assert model.describe()["ms_per_window"] < 2.0
