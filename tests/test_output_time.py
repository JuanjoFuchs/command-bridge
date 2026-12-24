"""Every result says what time it is, and each turn of his says when he spoke.

An agent has no clock: without these it can't tell a two-second command from a two-minute one, or a turn he just said
from one that waited. His turn's `at` is when it was logged, which trails his last word by the closing silence and the
transcription, so when he began and stopped is taken from the audio at the close. No server, no model.
"""
import asyncio
import json
import re
import time

import numpy as np
import pytest

from command_bridge import asr, cli, config, server, store, turn_join, watch_text

SR = config.TARGET_SR
CLOCK = re.compile(r"\d\d:\d\d:\d\d")


def _speech(seconds):
    return (np.random.RandomState(0).randn(int(SR * seconds)) * 0.2).astype(np.float32)


def _feed(buffer, audio):
    for i in range(0, audio.size, SR // 10):
        if out := buffer.feed(audio[i:i + SR // 10]):
            return out
    return None


def _closed_by_silence():
    b = asr.UtteranceBuffer()
    _feed(b, np.zeros(SR * 3, np.float32))              # a quiet run-up is not him speaking
    _feed(b, _speech(2.0))
    assert _feed(b, np.zeros(SR * 10, np.float32)) is not None
    return b


# ---- when he spoke, from the audio -----------------------------------------------------------------------------------

def test_the_close_says_when_his_voice_began_and_stopped_not_when_the_wait_ended():
    began, stopped = _closed_by_silence().last_voice
    assert began - stopped == pytest.approx(2.0, abs=0.15), "the quiet before and the silence after are not speech"
    assert stopped == pytest.approx(config.END_OF_UTTERANCE_MS / 1000, abs=0.15)


def test_a_flush_says_it_too_and_never_keeps_the_last_turns():
    b = _closed_by_silence()
    _feed(b, _speech(1.0))
    assert b.flush() is not None                        # he muted, or the socket went, mid-word
    began, stopped = b.last_voice
    assert (began, stopped) == (pytest.approx(1.0, abs=0.15), pytest.approx(0.0, abs=0.05))


def test_a_close_on_his_voice_stops_there_whatever_noise_followed():
    b = asr.UtteranceBuffer()
    b.feed(np.zeros(SR, np.float32))
    b.feed(_speech(1.0))
    his_end = b.buffered_samples
    b.feed(_speech(2.0))                                # a loud room goes on after him
    assert b.close_on_voice(his_end) is not None
    began, stopped = b.last_voice
    tail = config.VOICE_CLOSE_TAIL_MS / 1000
    assert (began, stopped) == (pytest.approx(3.0, abs=0.15), pytest.approx(2.0 - tail, abs=0.15))


def test_the_turn_in_the_log_carries_both(monkeypatch, tmp_path):
    """Through the real close and `_emit`: a slow transcription moves `wall`, never when he spoke."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.channel_open, st.muted = True, False
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    st.buffer.last_voice = (5.0, 1.5)
    st.recognizer.transcribe = lambda _samples: time.sleep(1.1) or "hey claude carry on."
    closed = time.time()

    async def go():
        opened = server._closed_turn(st)
        await server._emit(st, (_speech(1.0), 0.0, 5.0), asyncio.get_running_loop(), opened=opened)
    asyncio.run(go())
    (turn,) = store.read_turns("t")
    assert turn["spoke_at"] == pytest.approx(closed - 5.0, abs=0.5) and turn["spoke_s"] == 3.5


def test_a_close_long_after_his_last_frame_counts_back_from_the_frame():
    """A socket that went quiet mid-word is flushed later. His voice stopped with the frames, not at the flush."""
    st = server.TunnelState("t", token=None)
    st.buffer.last_voice = (5.0, 1.5)                    # both counted back from the last frame
    st.utt_closed_by = {"closed": "flush", "frames_quiet_s": 20.0}
    now = time.time()
    began, for_s = server._closed_turn(st)["spoken"]
    assert abs((now - began) - 25.0) < 1.0 and abs(for_s - 3.5) < 0.01
    st.buffer.last_voice = (5.0, 1.5)                    # the next one, closed by its own silence
    began, _ = server._closed_turn(st)["spoken"]
    assert abs((now - began) - 5.0) < 1.0


def test_a_joined_turn_runs_from_his_first_word_to_his_last():
    def part(spoken):
        return turn_join.Part(record={"session": "t", "text": "a", "t_start": 0, "t_end": 1, "spoken": spoken},
                              plain="a", raw="a")
    assert turn_join.record_of([part((100.0, 2.0)), part((103.0, 4.0))])["spoken"] == (100.0, 7.0)


# ---- how an agent reads it -------------------------------------------------------------------------------------------

def test_a_turn_says_when_he_began_for_how_long_and_how_long_ago_he_stopped(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(cli.time, "time", lambda: now)
    turn = {"id": 3, "text": "hi", "wall": "2026-01-02T10:00:07-05:00", "spoke_at": now - 30, "spoke_s": 20.4}
    began = time.strftime("%H:%M:%S", time.localtime(now - 30))
    slim = cli._slim_turn(turn)
    assert slim == {"id": 3, "text": "hi", "at": "10:00:07", "spoken": f"{began} for 20s, ended 10s ago"}
    line = watch_text.render({"reason": "turns", "turns": [slim]}).split("\n")[1]
    assert line == f"HIM 3 10:00:07 (spoken: {began} for 20s, ended 10s ago): hi"


def test_a_turn_that_does_not_say_is_never_guessed():
    assert "spoken" not in cli._slim_turn({"id": 3, "text": "hi", "wall": "2026-01-02T10:00:07-05:00"})


@pytest.mark.parametrize("seconds, said", [(-3, "0s"), (0.4, "0s"), (119, "119s"), (120, "2m"), (7199, "119m"),
                                           (7200, "2h"), (172_800, "2d")])
def test_how_long_ago_is_short(seconds, said):
    assert cli._ago(seconds) == said


# ---- the time on every result ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("argv, handler", [(["watch", "--lane", "a"], "cmd_watch"), (["status"], "cmd_status"),
                                           (["watch", "--lane", "a", "--json"], "cmd_watch"),
                                           (["--human", "status"], "cmd_status"), (["held", "--lane", "a"], "cmd_held")])
def test_every_result_says_what_time_it_is(monkeypatch, tmp_path, capsys, argv, handler):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(cli, handler, lambda _args: {"finished": True, "reason": "quiet", "detail": 1, "error": "x"})
    monkeypatch.setattr(cli, "_after_watch_printed", lambda *_a: None)
    cli.main(argv)
    out = capsys.readouterr().out
    if argv == ["watch", "--lane", "a"]:
        assert CLOCK.fullmatch(out.split("\n")[0].removeprefix("watch: quiet · finished: true · now: ")), out
    else:
        got = json.loads(out)
        assert CLOCK.fullmatch(got["now"])
        assert list(got)[:3] == ["finished", "reason", "now"], "with the verdict, so a result cut short keeps it"
