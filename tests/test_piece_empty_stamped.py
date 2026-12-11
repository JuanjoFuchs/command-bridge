"""A long piece of a turn that decodes to NOTHING is stamped `asr_piece_empty` with its turn; no audio is kept.

From the empty-turn investigation (the parked whole-turn re-decode, 692b863): of the turns where a piece came back
empty inside a spoken line, only one still had audio, because only wholly-empty turns are kept (`<session>.empty/`, 20
newest). vela: "no new audio store, stamp asr_piece_empty (turn id, piece start and length, turn word
count), on by default, no audio kept. The audio question goes to magnus as the privacy call it is." So a replay finds
these turns in the timing log and pairs each with `<session>.turn-audio/<turn id>.wav` when that store is on.

NO MODEL AND NO SERVER: the recognizer is stubbed, through the real `_maybe_commit`, `_transcribe_turn` and `_emit`.
"""
import asyncio
import os
import types

import numpy as np
import pytest

from command_bridge import asr, config, server, store, timing

SR = config.TARGET_SR


def tone(seconds: float) -> np.ndarray:
    """Speech-like syllables with gaps, as test_asr_pieces.py (a steady tone becomes the segmenter's room)."""
    t = np.arange(int(SR * seconds)) / SR
    return (0.1 * np.sin(2 * np.pi * 220 * t) * ((t % 0.25) < 0.18)).astype(np.float32)


def quiet(seconds: float) -> np.ndarray:
    return np.zeros(int(SR * seconds), dtype=np.float32)


def _stamps():
    return [e for e in timing.read("t") if e.get("stage") == "asr_piece_empty"]


# -- what counts ----------------------------------------------------------------------------------

def test_only_a_blank_piece_of_at_least_the_threshold_is_noted():
    p = server._Pieces(base=1)
    p.note_empty("", 100, int(SR * 1.5), SR)           # blank, at the threshold: noted
    p.note_empty("  ", 200, int(SR * 4.0), SR)         # whitespace is blank
    p.note_empty("", 300, int(SR * 1.4), SR)           # a breath: left out
    p.note_empty("carry on", 400, int(SR * 4.0), SR)   # heard: left out
    assert p.empties == [(100, int(SR * 1.5)), (200, int(SR * 4.0))]
    assert config.ASR_EMPTY_PIECE_STAMP_S == 1.5


# -- where it is noted: a piece at a pause, and the tail ------------------------------------------

@pytest.fixture
def pstate(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_COMMIT_PAUSE_MS", "600")
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_COMMIT_MIN_S", "3.0")
    st = server.TunnelState("t", token=None, gate_enabled=False)
    st.buffer = asr.UtteranceBuffer(end_silence_ms=1500, grace_ms=0)
    st.embedder = types.SimpleNamespace(available=False)
    monkeypatch.setattr(config, "PARTIAL_INTERVAL_S", 0)
    return st


def _speak(st, answers, *parts):
    """The real ingest path in 20 ms chunks (as test_asr_pieces.py); the stub answers `answers` in order."""
    said = iter(answers)
    st.recognizer = types.SimpleNamespace(transcribe=lambda s, piece=False: next(said), try_transcribe=lambda s: None)
    out = []

    async def drive():
        loop = asyncio.get_running_loop()
        for part in (quiet(3.0), *parts):
            for i in range(0, part.size, 320):
                before = st.buffer.utterance_id
                completed = st.buffer.feed(part[i:i + 320])
                if completed is None:
                    server._maybe_commit(st, loop)
                    await asyncio.sleep(0)
                    if st.pieces.task is not None:
                        await st.pieces.task
                    continue
                pieces = server._take_pieces(st, before)
                text = await server._transcribe_turn(st, completed[0], loop, pieces)
                out.append((text, pieces))

    asyncio.run(drive())
    return out


def test_a_blank_piece_at_a_pause_is_noted_with_where_it_starts(pstate):
    (text, pieces), = _speak(pstate, ["", "part two.", "part three."],
                             tone(4.0), quiet(0.7), tone(4.0), quiet(0.7), tone(2.0), quiet(1.6))
    assert "two" in text and "three" in text           # the turn kept its words
    assert len(pieces.empties) == 1
    assert pieces.empties[0][1] / SR > 3.5             # the whole first piece, about 4 s of him


def test_a_blank_tail_is_noted_too(pstate):
    (text, pieces), = _speak(pstate, ["part one.", ""], tone(4.0), quiet(0.7), tone(2.5), quiet(1.6))
    assert text == "part one."
    assert len(pieces.empties) == 1
    assert pieces.empties[0][1] / SR >= 1.5            # the tail: the 2.5 s line and its closing quiet


# -- the stamp, through the real _emit ------------------------------------------------------------

@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", raising=False)
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    return st


def _emit(state, text, empties, cut=0, seconds=8.0):
    """One turn whose pieces noted `empties`; decoded whole by the stub (pieces.upto is None)."""
    state.recognizer.transcribe = lambda _samples: text
    samples = (0.05 * np.sin(np.arange(int(SR * seconds)) / 9)).astype(np.float32)
    p = server._Pieces(base=state.buffer.utterance_id)
    p.empties, p.cut = list(empties), cut

    async def go():
        await server._emit(state, (samples, 10.0, 10.0 + seconds), asyncio.get_running_loop(), p)
    asyncio.run(go())


def test_a_heard_turn_stamps_each_blank_piece_with_its_turn_id_start_length_and_words(state):
    _emit(state, "hey claude carry on with the merge", [(SR * 3, SR * 4)], cut=SR * 1)
    turn = store.read_turns("t")[-1]
    (s,) = _stamps()
    assert s["turn"] == turn["id"] and turn["id"] is not None
    assert s["start_s"] == 2.0                         # its place in the turn's audio: buffer start less the trim
    assert s["audio_s"] == 4.0
    assert s["words"] == 7


def test_the_stamp_carries_exactly_these_keys_and_never_his_words(state):
    # mizar: the stamp is kept on by default with no privacy call behind it, because it holds no speech. A later
    # edit adding `text=text[:40]` (or any field) passed every test above. So the key set is pinned exactly: a new
    # field has to come through here, in the open, and his words never sit in the timing log.
    # (`timing.stamp` puts its own envelope on every record: stage, mono, wall, plus `server_boot` in the server
    # process and `utt` while a turn is current; so the envelope is held to that set, and this stamp's own fields
    # exactly)
    envelope = {"stage", "mono", "wall", "server_boot", "utt"}
    said = "hey claude carry on with the merge"
    _emit(state, said, [(SR * 3, SR * 4)], cut=SR * 1)
    (s,) = _stamps()
    assert set(s) - envelope == {"turn", "start_s", "audio_s", "words"}, sorted(s)
    assert {"stage", "mono", "wall"} <= set(s) <= envelope | {"turn", "start_s", "audio_s", "words"}, sorted(s)
    assert not any(isinstance(v, str) and any(w in v for w in said.split()) for v in s.values()), s


def test_a_wholly_empty_turn_stamps_with_no_turn_and_no_words(state):
    _emit(state, "", [(0, SR * 5)])
    (s,) = _stamps()
    assert s["turn"] is None and s["words"] == 0 and s["audio_s"] == 5.0


def test_a_turn_with_no_blank_piece_stamps_nothing(state):
    _emit(state, "hey claude carry on", [])
    assert _stamps() == []


def test_no_audio_is_kept_for_a_blank_piece(state, monkeypatch):
    # His voice past a restart is the turn-audio store's to keep (switched off here), never this stamp's.
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "0")
    _emit(state, "hey claude carry on with the merge", [(SR * 3, SR * 4)])
    assert _stamps()
    left = [f for f in os.listdir(config.session_dir()) if os.path.isdir(os.path.join(config.session_dir(), f))]
    assert not any(f.endswith((".turn-audio", ".empty", ".piece-empty")) for f in left), left
