"""The shadow re-decode: a logged turn with an empty piece of 1.5 s or more is decoded again
whole, after it is handed on and off his path, and only word counts are stamped (`asr_shadow`)."""

import asyncio
import threading

import numpy as np
import pytest

from command_bridge import asr, config, server, timing

SR = 16000


def tone(seconds: float) -> np.ndarray:
    t = np.arange(int(SR * seconds)) / SR
    return (0.2 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


@pytest.fixture
def stamps(monkeypatch):
    got: list[tuple[str, dict]] = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    monkeypatch.setattr(config, "ASR_SHADOW_POLL_S", 0.01)
    return got


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_SHADOW", "1")
    st = server.TunnelState("t", token=None, gate_enabled=False)
    st.buffer = asr.UtteranceBuffer(end_silence_ms=1500, grace_ms=0)
    rec = asr.Recognizer(engine="parakeet")
    rec.decoded = []

    def run(samples, final, piece=False):
        rec.decoded.append(round(samples.size / SR, 1))
        return "the whole turn has six words"

    rec._run = run              # (an instance attribute on the recognizer, not a routed name on the state)
    st.recognizer = rec
    return st


def empty_pieces(n: int = 1) -> server._Pieces:
    p = server._Pieces(base=1)
    p.empties = [(0, int(SR * 2.9))] * n
    return p


def shadows(stamps):
    return [kw for stage, kw in stamps if stage == "asr_shadow"]


async def settle(task, seconds: float = 2.0):
    await asyncio.wait_for(task, seconds)


def test_a_turn_with_an_empty_piece_is_decoded_whole_and_only_counts_are_stamped(state, stamps):
    async def go():
        task = server._shadow_redecode(state, empty_pieces(), 7, "three words here", tone(10.0),
                                       asyncio.get_running_loop())
        await settle(task)
    asyncio.run(go())
    assert state.recognizer.decoded == [10.0]
    [s] = shadows(stamps)
    assert s["turn"] == 7 and s["pieces_words"] == 3 and s["whole_words"] == 6 and s["empties"] == 1
    assert s["audio_s"] == 10.0 and "decode_ms" in s
    assert not any(isinstance(v, str) and "words" in v for v in s.values())   # no text rides along


def test_a_turn_without_an_empty_piece_is_not_decoded_again(state, stamps):
    async def go():
        assert server._shadow_redecode(state, server._Pieces(base=1), 7, "x", tone(5.0),
                                       asyncio.get_running_loop()) is None
        assert server._shadow_redecode(state, None, 7, "x", tone(5.0), asyncio.get_running_loop()) is None
        assert server._shadow_redecode(state, empty_pieces(), None, "x", tone(5.0),
                                       asyncio.get_running_loop()) is None
    asyncio.run(go())
    assert state.recognizer.decoded == [] and shadows(stamps) == []


def test_it_is_off_by_default_and_only_a_plain_yes_turns_it_on(state, stamps, monkeypatch):
    for on in ("1", "true", "yes", "ON"):
        monkeypatch.setenv("COMMAND_BRIDGE_ASR_SHADOW", on)
        assert config.asr_shadow() is True
    for off in ("", "0", "no", "2", "off"):
        monkeypatch.setenv("COMMAND_BRIDGE_ASR_SHADOW", off)
        assert config.asr_shadow() is False
    monkeypatch.delenv("COMMAND_BRIDGE_ASR_SHADOW")
    assert config.asr_shadow() is False

    async def go():
        assert server._shadow_redecode(state, empty_pieces(), 7, "x", tone(5.0),
                                       asyncio.get_running_loop()) is None
    asyncio.run(go())
    assert state.recognizer.decoded == []


def test_it_waits_while_a_turn_of_his_is_between_its_close_and_the_log(state, stamps):
    state.speech_pending = 1

    async def go():
        task = server._shadow_redecode(state, empty_pieces(), 7, "x", tone(5.0), asyncio.get_running_loop())
        await asyncio.sleep(0.1)
        assert state.recognizer.decoded == [] and not task.done()
        state.speech_pending = 0
        await settle(task)
    asyncio.run(go())
    assert state.recognizer.decoded == [5.0]


def test_it_waits_while_a_piece_is_decoding(state, stamps):
    async def go():
        loop = asyncio.get_running_loop()
        gate = asyncio.Event()
        state.pieces.task = loop.create_task(gate.wait())
        task = server._shadow_redecode(state, empty_pieces(), 7, "x", tone(5.0), loop)
        await asyncio.sleep(0.1)
        assert state.recognizer.decoded == []
        gate.set()
        await settle(task)
    asyncio.run(go())
    assert state.recognizer.decoded == [5.0]


def test_a_waiting_shadow_never_holds_the_next_turn(state, stamps):
    """The next turn closes while a shadow is waiting: its decode runs at once, and the shadow only after."""
    rec = state.recognizer
    state.speech_pending = 1                   # (the next turn: closed, not yet in the log)

    async def go():
        loop = asyncio.get_running_loop()
        task = server._shadow_redecode(state, empty_pieces(), 7, "x", tone(5.0), loop)
        await asyncio.sleep(0.05)
        live = await asyncio.wait_for(loop.run_in_executor(None, rec.transcribe, tone(3.0)), 1.0)
        assert live and rec.decoded == [3.0]   # the live decode went first, without waiting on the shadow
        state.speech_pending = 0
        await settle(task)
    asyncio.run(go())
    assert rec.decoded == [3.0, 5.0]


def test_it_never_queues_behind_a_live_decode_on_the_model_lock(state, stamps):
    """The model lock is held by a live decode: the shadow does not wait on it (no thread parked on the lock, where it
    could win the lock ahead of the next live call), it backs off and tries again once the lock is free."""
    rec = state.recognizer

    async def go():
        loop = asyncio.get_running_loop()
        rec._lock.acquire()
        try:
            task = server._shadow_redecode(state, empty_pieces(), 7, "x", tone(5.0), loop)
            await asyncio.sleep(0.1)
            assert rec.decoded == [] and not task.done()
        finally:
            rec._lock.release()
        await settle(task)
    asyncio.run(go())
    assert rec.decoded == [5.0]


def test_a_stall_drops_it_rather_than_run_it_on_the_recovery_recognizer(state, stamps):
    state.asr_stalled_from = object()

    async def go():
        task = server._shadow_redecode(state, empty_pieces(), 7, "x", tone(5.0), asyncio.get_running_loop())
        await settle(task)
    try:
        asyncio.run(go())
    finally:
        state.asr_stalled_from = None
    assert state.recognizer.decoded == []
    [s] = shadows(stamps)
    assert s["skipped"] == "stall" and "whole_words" not in s


def test_busy_past_the_wait_gives_up_and_says_so(state, stamps, monkeypatch):
    monkeypatch.setattr(config, "ASR_SHADOW_WAIT_S", 0.05)
    state.speech_pending = 1

    async def go():
        task = server._shadow_redecode(state, empty_pieces(2), 7, "a b", tone(5.0), asyncio.get_running_loop())
        await settle(task)
    asyncio.run(go())
    assert state.recognizer.decoded == []
    [s] = shadows(stamps)
    assert s["skipped"] == "busy" and s["empties"] == 2 and s["pieces_words"] == 2


def test_try_transcribe_whole_returns_none_while_the_lock_is_held_and_never_blocks(state):
    rec = state.recognizer
    rec._lock.acquire()
    try:
        done = threading.Event()
        out: list = []
        t = threading.Thread(target=lambda: (out.append(rec.try_transcribe_whole(tone(2.0))), done.set()))
        t.start()
        assert done.wait(1.0) and out == [None]
    finally:
        rec._lock.release()
    assert rec.try_transcribe_whole(tone(2.0)) == "the whole turn has six words"
    assert rec.try_transcribe_whole(np.zeros(SR, dtype=np.float32)) == ""   # silence: no decode
    assert rec.decoded == [2.0]


def test_the_setting_is_registered():
    assert "COMMAND_BRIDGE_ASR_SHADOW" in {s["key"] for s in config.SETTINGS}


def test_a_failing_shadow_keeps_the_recognizers_own_error(state, stamps):
    # (its failure is filed as its own subsystem: the live recognizer's error is what a diagnosis needs)
    state.errors["asr"] = "the live recognizer's error"

    def boom(samples, final, piece=False):
        raise RuntimeError("shadow boom")
    state.recognizer._run = boom

    async def go():
        await settle(server._shadow_redecode(state, empty_pieces(), 7, "x", tone(5.0), asyncio.get_running_loop()))
    asyncio.run(go())
    assert state.errors["asr"] == "the live recognizer's error"
    assert "shadow boom" in state.errors["asr_shadow"]


def test_a_waiting_shadow_is_held_until_it_ends(state, stamps, monkeypatch):
    # (the loop holds a task only weakly: a shadow waiting for the model is kept in server._SHADOWS until it ends)
    busy: dict[str, str | None] = {"why": "turn"}
    monkeypatch.setattr(server, "_shadow_busy", lambda st: busy["why"])
    monkeypatch.setattr(config, "ASR_SHADOW_WAIT_S", 30.0)

    async def go():
        task = server._shadow_redecode(state, empty_pieces(), 7, "x", tone(5.0), asyncio.get_running_loop())
        await asyncio.sleep(0.05)
        assert not task.done() and task in server._SHADOWS
        busy["why"] = None
        await settle(task)
        await asyncio.sleep(0)
        assert task not in server._SHADOWS
    asyncio.run(go())
