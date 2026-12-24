"""One thought that closes as two turns reaches the agent as one.

He often starts again within half a second of a close. A turn that is ready for the log while he is already speaking
again is held, and the rest of what he says is joined to it; a turn he finished never waits. Through the real `_emit`,
as test_turn_audio_kept.py; whether he is speaking is set by hand.
"""
import asyncio
import json
import os
import pathlib
import subprocess
import sys
import time
import wave

import numpy as np
import pytest

from command_bridge import config, server, store, timing, turn_join


def _part(text="One.", **record):
    return turn_join.Part(record={"session": "t", "text": text, "t_start": 1.0, "t_end": 2.0, "addressed": True,
                                  "lane": "claude", **record}, plain=text, raw=text)


# ---- what the joined turn says ---------------------------------------------------------------------------------------

def test_the_joined_turn_is_the_first_with_the_words_and_the_end_of_the_last():
    got = turn_join.record_of([_part("The gate sticks.", t_start=1.0, t_end=3.0, reason="wake"),
                               _part("when it is wet.", t_start=3.2, t_end=6.0, reason="voice:me")])
    assert got["text"] == "The gate sticks when it is wet.", "the stop he never said goes"
    assert (got["t_start"], got["t_end"], got["reason"]) == (1.0, 6.0, "wake")
    assert turn_join.record_of([_part("Send it."), _part("What's next?")])["text"] == "Send it. What's next?"


def test_what_either_part_carries_is_on_the_joined_turn():
    got = turn_join.record_of([_part("Water the beans.", readings={"preview": "Water the beans.", "final": "Water the beams."}),
                               _part("Thanks, vela.", raw="Thanks, fellow.", corrected=["vela"], near=["vela"])])
    assert got["readings"] == {"preview": "Water the beans. Thanks, vela.", "final": "Water the beams. Thanks, vela."}
    assert got["raw"] == "Water the beans. Thanks, fellow."
    assert got["corrected"] == ["vela"] and got["near"] == ["vela"]
    assert "readings" not in turn_join.record_of([_part(), _part()])


@pytest.mark.parametrize("record", [{"addressed": False}, {"speaker": "guest"}, {"vision": {"consent": "refused"}},
                                    {"lane": None}])
def test_only_his_words_to_an_agent_are_held_or_joined(record):
    assert turn_join.holdable(_part())
    odd = _part(**record)
    assert not turn_join.holdable(odd)
    assert not turn_join.joins(_part(), odd) and not turn_join.joins(odd, _part())


def test_words_to_another_agent_are_not_joined():
    assert turn_join.joins(_part(), _part()) and not turn_join.joins(_part(), _part(lane="vela"))


# ---- the holding -----------------------------------------------------------------------------------------------------

@pytest.fixture
def stamps(monkeypatch):
    got = []
    real = timing.stamp
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: (got.append((stage, f)), real(session, stage, **f)))
    return got


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_TURN_JOIN", raising=False)
    monkeypatch.setattr(config, "TURN_JOIN_LOOK_S", 0.01)
    st = server.TunnelState("t", token=None)
    st.consumed_cursor, st.channel_open, st.muted = -1, True, False
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    st.lanes.add("vela")
    monkeypatch.setattr(st, "frames_stale", lambda: False)
    monkeypatch.setattr(st.voice_check, "verdict", lambda _buffer: True)
    return st


def _speaking(state, on):
    state.buffer._seen_speech = on


async def _say(state, text, then_speaking, seconds=1.0, at=10.0):
    """One closed utterance through `_emit`, as the turn worker runs it; `then_speaking`: he has started again."""
    state.recognizer.transcribe = lambda _samples: text
    samples = (0.05 * np.sin(np.arange(int(config.TARGET_SR * seconds)) / 9)).astype(np.float32)
    _speaking(state, then_speaking)
    state.speech_pending += 1
    await server._emit(state, (samples, at, at + seconds), asyncio.get_running_loop())
    state.speech_pending -= 1


def _turns():
    return [t["text"] for t in store.read_turns("t")]


async def _until(cond, s=3.0):
    end = time.monotonic() + s
    while not cond() and time.monotonic() < end:
        await asyncio.sleep(0.01)


def test_a_turn_he_finished_is_logged_at_once(state):
    asyncio.run(_say(state, "hey claude carry on.", False))
    assert _turns() == ["hey claude carry on."] and state.held_turn is None and state.speech_pending == 0


def test_the_rest_of_a_thought_is_one_turn(state, stamps):
    async def go():
        await _say(state, "hey claude the gate sticks.", True)
        assert _turns() == [] and state.speech_pending == 1, "held, and still counted as speech to wait for"
        await _say(state, "when it is wet.", False, at=14.0)
    asyncio.run(go())
    assert _turns() == ["hey claude the gate sticks when it is wet."] and state.speech_pending == 0
    assert [f["parts"] for s, f in stamps if s == "turn_logged"] == [2]
    (turn,) = store.read_turns("t")
    with wave.open(os.path.join(config.session_dir(), "t.turn-audio", f"{turn['id']}.wav")) as w:
        assert w.getnframes() == 2 * config.TARGET_SR, "both parts' audio is kept"


def test_the_second_pass_reads_a_joined_turn_whole_and_times_it_from_his_last_word(state):
    """Its audio is kept whole, so the words it is compared with are too, and it is late only since he stopped."""
    jobs = []
    state.hub.second_pass = type("Listener", (), {"submit": staticmethod(jobs.append)})()

    async def go():
        await _say(state, "hey claude the gate sticks.", True)
        await asyncio.sleep(0.2)
        before = time.monotonic()
        await _say(state, "when it is wet.", False, seconds=2.0, at=14.0)
        return before
    before = asyncio.run(go())
    (job,) = jobs
    assert job.final == "hey claude the gate sticks when it is wet." and job.preview is None
    assert job.audio_s == 3.0 and job.closed_at >= before and 0 <= job.final_s < 0.2
    assert job.held is True
    asyncio.run(_say(state, "hey claude carry on.", False, at=20.0))
    assert jobs[1].held is False, "a turn that was never held"


@pytest.mark.parametrize("previews, want", [((None, None), None), (("One,", "two"), "One, two"), (("One,", None), "One, two.")])
def test_the_second_pass_gets_the_preview_of_every_part(state, previews, want):
    jobs = []
    state.hub.second_pass = type("Listener", (), {"submit": staticmethod(jobs.append)})()
    parts = [_part("One."), _part("two.")]
    for p, preview in zip(parts, previews, strict=True):
        p.preview, p.samples, p.opened, p.voice = preview, np.zeros(config.TARGET_SR, np.float32), {"socket": {}}, (None, False, None, 0.0)
    asyncio.run(_log(state, parts))
    assert [j.preview for j in jobs] == [want]


async def _log(state, parts):
    await server._log_turn(state, asyncio.get_running_loop(), parts)


def test_he_stops_and_nothing_more_comes_of_it(state, stamps):
    async def go():
        await _say(state, "hey claude carry on.", True)
        _speaking(state, False)
        await _until(_turns)
    asyncio.run(go())
    assert _turns() == ["hey claude carry on."] and state.held_turn is None and state.speech_pending == 0
    assert [f["why"] for s, f in stamps if s == "turn_let_go"] == ["stopped"]


def test_a_sound_that_is_no_voice_holds_a_turn_only_for_the_grace(state, monkeypatch):
    monkeypatch.setattr(config, "TURN_JOIN_GRACE_S", 0.05)
    monkeypatch.setattr(state.voice_check, "verdict", lambda _buffer: False)

    async def go():
        await _say(state, "hey claude carry on.", True)
        assert _turns() == []
        await _until(_turns)
    asyncio.run(go())
    assert _turns() == ["hey claude carry on."]


def test_past_the_limit_the_part_goes_out_alone_while_he_talks_on(state, stamps, monkeypatch):
    monkeypatch.setattr(config, "TURN_JOIN_MAX_S", 0.1)

    async def go():
        await _say(state, "hey claude one.", True)
        await _until(_turns)
        assert _turns() == ["hey claude one."]
        await _say(state, "Two.", False, at=12.0)
    asyncio.run(go())
    assert _turns() == ["hey claude one.", "Two."]
    assert [f["why"] for s, f in stamps if s == "turn_let_go"] == ["limit"]


def test_the_limit_runs_from_the_first_part(state):
    async def go():
        await _say(state, "hey claude one.", True)
        until = state.held_turn.until
        await _say(state, "Two.", True, at=14.0)
        assert state.held_turn.until == until and _turns() == []
        await _say(state, "Three.", False, at=13.0)
    asyncio.run(go())
    assert _turns() == ["hey claude one. Two. Three."]


def test_words_to_another_agent_come_after_it_as_their_own_turn(state):
    async def go():
        await _say(state, "hey claude one.", True)
        await _say(state, "hey vela two.", False, at=14.0)
    asyncio.run(go())
    assert _turns() == ["hey claude one.", "hey vela two."]
    assert [t["lane"] for t in store.read_turns("t")] == [state.lanes.default, "vela"]


def test_speech_that_reached_no_agent_is_never_joined(state, monkeypatch):
    async def go():
        await _say(state, "hey claude one.", True)
        monkeypatch.setattr(server.voiceprint, "should_address", lambda *_a, **_k: (False, "no"))
        await _say(state, "pass the salt.", False, at=14.0)
    asyncio.run(go())
    assert [(t["text"], t["addressed"]) for t in store.read_turns("t")] == [("hey claude one.", True),
                                                                           ("pass the salt.", False)]


def test_a_mute_said_next_lets_the_turn_go(state):
    async def go():
        await _say(state, "hey claude one.", True)
        await _say(state, "hey vela, mute", False, at=14.0)
        await _until(_turns)
    asyncio.run(go())
    assert _turns() == ["hey claude one."] and state.muted is True


def test_switched_off_nothing_is_held_and_what_it_would_have_done_is_stamped(state, stamps, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_TURN_JOIN", "0")
    asyncio.run(_say(state, "hey claude one.", True))
    assert _turns() == ["hey claude one."] and "turn_not_held" in [s for s, _ in stamps]


def test_settling_the_session_logs_a_held_turn(state):
    async def go():
        await _say(state, "hey claude one.", True)
        await server._turns_settled(state)
        assert _turns() == ["hey claude one."] and state.speech_pending == 0
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert _turns() == ["hey claude one."], "and only once"


# ---- a turn is never dropped -----------------------------------------------------------------------------------------

_CRASH = """
import asyncio, os
import numpy as np
from command_bridge import config, server
st = server.TunnelState("t", token=None)
st.channel_open, st.muted, st.consumed_cursor = True, False, -1
st.embedder.model_path = "no-such-voiceprint.onnx"
st.frames_stale = lambda: False
st.voice_check.verdict = lambda _b: True
async def go():
    for text, at in %s:
        st.recognizer.transcribe = lambda _s, text=text: text
        st.buffer._seen_speech = True
        st.speech_pending += 1
        await server._emit(st, (np.full(config.TARGET_SR, 0.05, dtype=np.float32), at, at + 1.0), asyncio.get_running_loop())
        st.speech_pending -= 1
    assert st.held_turn is not None
    os._exit(9)
asyncio.run(go())
"""


@pytest.mark.parametrize("said,want", [([["hey claude one.", 10.0]], "hey claude one."),
                                       ([["hey claude one.", 10.0], ["Two.", 14.0]], "hey claude one. Two.")])
def test_a_crash_in_the_middle_of_a_hold_loses_nothing(state, tmp_path, said, want):
    """The process dies with the turn held, no goodbye; the next start logs it, once, for the agent it was said to."""
    root = pathlib.Path(__file__).resolve().parents[1]
    died = subprocess.run([sys.executable, "-c", _CRASH % json.dumps(said)], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "COMMAND_BRIDGE_DIR": str(tmp_path), "PYTHONPATH": str(root)})
    assert died.returncode == 9, died.stderr
    assert _turns() == [], "nothing was in the log when it died"
    for _start in range(2):
        server._restore_held(state)
        (turn,) = store.read_turns("t")
        assert (turn["text"], turn["addressed"], turn["lane"]) == (want, True, state.lanes.default)


def test_a_held_turn_is_off_the_disk_once_it_is_in_the_log(state):
    async def go():
        await _say(state, "hey claude one.", True)
        assert os.path.exists(turn_join.path("t"))
        await _say(state, "Two.", False, at=14.0)
    asyncio.run(go())
    assert _turns() == ["hey claude one. Two."] and not os.path.exists(turn_join.path("t"))


def test_a_crash_after_the_log_and_before_the_clearing_is_not_a_second_turn(state):
    async def go():
        await _say(state, "hey claude one.", True)
        kept = pathlib.Path(turn_join.path("t")).read_bytes()
        await _say(state, "Two.", False, at=14.0)
        pathlib.Path(turn_join.path("t")).write_bytes(kept)
    asyncio.run(go())
    server._restore_held(state)
    assert _turns() == ["hey claude one. Two."] and not os.path.exists(turn_join.path("t"))


def test_a_turn_that_cannot_be_saved_is_not_held(state, monkeypatch):
    def full(*_a):
        raise OSError("no space")
    monkeypatch.setattr(turn_join, "save", full)
    asyncio.run(_say(state, "hey claude one.", True))
    assert _turns() == ["hey claude one."] and state.held_turn is None and state.speech_pending == 0


def test_a_kept_turn_that_cannot_be_read_is_set_aside_not_deleted(state):
    p = pathlib.Path(turn_join.path("t"))
    p.write_text("{half", encoding="utf-8")
    server._restore_held(state)
    assert _turns() == [] and not p.exists() and (p.parent / (p.name + ".unreadable")).read_text() == "{half"


@pytest.fixture
def busy(monkeypatch):
    """The system refuses to delete the held turn's file, as Windows does while a scanner has it open."""
    real, on = os.remove, [False]

    def remove(p, *a):
        if on[0] and str(p).endswith("held-turn.json"):
            raise PermissionError(13, "used by another process")
        return real(p, *a)
    monkeypatch.setattr(turn_join.os, "remove", remove)
    return on


def test_a_delete_the_system_refuses_costs_the_turn_nothing(state, stamps, busy):
    async def go():
        await _say(state, "hey claude one.", True)
        busy[0] = True
        await _say(state, "Two.", False, at=14.0)
    asyncio.run(go())
    assert _turns() == ["hey claude one. Two."] and state.turns_logged == 1 and dict(state.lane_awaiting_read)
    assert "held_turn_not_cleared" in [s for s, _ in stamps]


def test_an_order_whose_file_was_left_behind_never_comes_back(state, busy):
    """However many turns later: the turn in the log carries the hold's own id."""
    async def go():
        await _say(state, "hey claude send it.", True)
        busy[0] = True
        await _say(state, "Now.", False, at=14.0)
        for i in range(8):
            await _say(state, f"hey claude turn {i}.", False, at=100.0 + 10 * i)
    asyncio.run(go())
    before = _turns()
    assert os.path.exists(turn_join.path("t")) and len(before) == 9
    server._restore_held(state)
    assert _turns() == before


def test_the_same_word_held_twice_is_two_turns(state):
    """A start that finds "Yes." held logs it, though a "Yes." with the same times was logged before."""
    async def go():
        for _ in range(2):
            await _say(state, "hey claude yes.", True)
            kept = pathlib.Path(turn_join.path("t")).read_bytes()
            _speaking(state, False)
            state.held_turn.parts[0].record["t_start"] = 10.0
            await server._turns_settled(state)
        return kept
    asyncio.run(go())
    assert len({t["held"] for t in store.read_turns("t")}) == 2


def test_a_recovered_turn_keeps_the_time_he_said_it_and_is_marked(state):
    asyncio.run(_say(state, "hey claude buy it.", True))
    p = pathlib.Path(turn_join.path("t"))
    kept = json.loads(p.read_text(encoding="utf-8"))
    p.write_text(json.dumps({**kept, "said": "2026-12-01T09:00:00-05:00"}), encoding="utf-8")
    server._restore_held(state)
    (turn,) = store.read_turns("t")
    assert turn["recovered"] is True and turn["wall"] == "2026-12-01T09:00:00-05:00"


def test_a_turn_that_was_never_held_carries_none_of_it(state):
    asyncio.run(_say(state, "hey claude carry on.", False))
    assert not {"held", "parts", "recovered"} & set(store.read_turns("t")[0])


def test_the_number_of_parts_is_on_the_turn(state):
    async def go():
        await _say(state, "hey claude one.", True)
        await _say(state, "Two.", False, at=14.0)
    asyncio.run(go())
    assert store.read_turns("t")[0]["parts"] == 2


def test_an_unreadable_file_is_said(state):
    pathlib.Path(turn_join.path("t")).write_text("{half", encoding="utf-8")
    server._restore_held(state)
    assert "held-turn.json" in state.last_error


def test_a_save_that_fails_leaves_none_of_his_words_behind(state, monkeypatch):
    monkeypatch.setattr(turn_join.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("no space")))
    asyncio.run(_say(state, "hey claude one.", True))
    assert _turns() == ["hey claude one."]
    assert not [n for n in os.listdir(config.session_dir()) if "held-turn" in n]


def test_a_signal_to_stop_logs_a_held_turn(state):
    async def go():
        await _say(state, "hey claude one.", True)
        await server._flush_on_shutdown({"state": state})
        assert _turns() == ["hey claude one."], "before the process goes, not at the next start"
    asyncio.run(go())


def test_a_push_that_fails_never_leaves_a_turn_held(state, monkeypatch):
    real = server._set_agent_state

    async def bad(st, what, who=None):
        if what == "idle":
            monkeypatch.setattr(server, "_set_agent_state", real)
            raise RuntimeError("push failed")
        return await real(st, what, who)

    async def go():
        monkeypatch.setattr(server, "_set_agent_state", bad)
        with pytest.raises(RuntimeError):
            await _say(state, "hey claude one.", True)
        _speaking(state, False)
        state.speech_pending = 1                   # (the held turn's own: `_say` was cut short before lowering its)
        await _until(_turns)
    asyncio.run(go())
    assert _turns() == ["hey claude one."] and state.held_turn is None


def test_what_he_types_comes_after_what_he_was_saying(state):
    class Page:
        async def send_json(self, _msg):
            pass

    async def go():
        await _say(state, "hey claude send it.", True)
        await server._on_typed(state, {"type": "typed", "text": "no, wait"}, Page())
    asyncio.run(go())
    assert _turns() == ["hey claude send it.", "no, wait"]


def test_a_failed_log_of_the_held_turn_never_drops_the_next(state, monkeypatch):
    real, failed = store.append_turn, []

    def once(**k):
        if not failed:
            failed.append(k["text"])
            raise OSError("no space")
        return real(**k)

    async def go():
        await _say(state, "hey claude one.", True)
        monkeypatch.setattr(store, "append_turn", once)
        await _say(state, "hey vela two.", False, at=14.0)
    asyncio.run(go())
    assert failed == ["hey claude one."] and _turns() == ["hey vela two."]
    server._restore_held(state)
    assert _turns() == ["hey vela two.", "hey claude one."], "and the first is still on disk"


@pytest.mark.parametrize("voice,joined", [((None, False, None, 0.0), True), ((None, True, "me", 0.6), True),
                                          ((None, True, "me", 0.3), True), ((None, True, "me", 0.1), False),
                                          ((None, True, "guest", 0.7), False), (("guest", True, "me", 0.6), False)])
def test_only_his_own_voice_is_joined(voice, joined, monkeypatch):
    monkeypatch.setattr(config, "owner_name", lambda: "me")
    then = _part()
    then.his = server._his_turn(then.record, *voice)
    assert turn_join.joins(_part(), then) is joined


@pytest.mark.parametrize("who,score,why", [("me", 0.3, "not his voice"), (None, 0.0, "not his voice"), ("me", 0.6, None)])
def test_another_voice_keeps_a_turn_held_three_seconds_at_most(state, stamps, monkeypatch, who, score, why):
    """A television, a child: once enough of it is in to tell, only his own voice keeps the turn."""
    sr, asked = config.TARGET_SR, []
    monkeypatch.setattr(config, "owner_name", lambda: "me")
    monkeypatch.setattr(type(state.embedder), "available", True, raising=False)
    monkeypatch.setattr(state.embedder, "embed", lambda a, *_r: asked.append(len(a)) or a)
    monkeypatch.setattr(server.voiceprint, "match", lambda _e: (who, score))

    async def go():
        await _say(state, "hey claude one.", False)
        (turn,) = store.read_turns("t")
        asked.clear()                              # (the first turn's own voice was asked too)
        record = {k: turn[k] for k in ("session", "text", "t_start", "t_end", "addressed", "lane", "reason")}
        part = turn_join.Part(record={**record, "text": "two.", "stamp_lane": True}, plain="two.", raw="two.",
                              opened={"socket": {}}, opener="claude")
        state.buffer._buf = np.zeros(int(sr * 1.0), dtype=np.float32)
        _speaking(state, True)
        state.speech_pending += 1
        await server._log_or_hold(state, asyncio.get_running_loop(), part)
        state.speech_pending -= 1
        await asyncio.sleep(0.1)
        assert state.held_turn is not None and asked == [], "too little of it yet to tell"
        state.buffer._buf = np.zeros(int(sr * (config.TURN_JOIN_VOICE_S + 1)), dtype=np.float32)
        await _until(lambda: state.held_turn is None, 0.6)
        assert asked == [int(sr * config.TURN_JOIN_VOICE_S)], "asked once, of the first three seconds"
        held = state.held_turn is not None
        await server._turns_settled(state)
        return held
    assert asyncio.run(go()) is (why is None)
    assert [f["why"] for s, f in stamps if s == "turn_let_go"] == ([why] if why else [])


def test_a_watch_that_fails_lets_the_turn_go(state, monkeypatch):
    async def broken(*_a):
        raise RuntimeError("the check broke")
    monkeypatch.setattr(server, "_someone_else", broken)

    async def go():
        await _say(state, "hey claude one.", True)
        await _until(_turns)
    asyncio.run(go())
    assert _turns() == ["hey claude one."] and state.held_turn is None and state.speech_pending == 0


def test_a_turn_that_could_not_be_logged_is_never_written_over(state, monkeypatch):
    """A disk error: the first stays in its file for the next start, so the next turn is not held but logged."""
    real, failed = store.append_turn, []

    def once(**k):
        if not failed:
            failed.append(k["text"])
            raise OSError("no space")
        return real(**k)

    async def go():
        await _say(state, "hey claude one.", True)
        monkeypatch.setattr(store, "append_turn", once)
        await _say(state, "hey vela two.", True, at=14.0)
        assert state.held_turn is None
    asyncio.run(go())
    server._restore_held(state)
    assert _turns() == ["hey vela two.", "hey claude one."]


def test_a_file_left_behind_after_its_turn_was_logged_stops_no_later_hold(state, busy):
    async def go():
        await _say(state, "hey claude one.", True)
        busy[0] = True
        await _say(state, "Two.", False, at=14.0)
        busy[0] = False
        await _say(state, "hey claude three.", True, at=20.0)
        assert state.held_turn is not None
        await server._turns_settled(state)
    asyncio.run(go())
    assert _turns() == ["hey claude one. Two.", "hey claude three."]
