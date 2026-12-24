"""A short command's final decode is done again with more silence in front, and kept.

The first sound of a turn of a word or two can be misread right after silence, and more silence in front reads it right. Only a
whole decode of four words or fewer pays the second decode; the count of redone short commands per day is how we see
whether it helps. A made-up recognizer and made-up turns: no model.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os

import numpy as np
import pytest

from command_bridge import asr, config, server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("short_redos", os.path.join(ROOT, "scripts", "short_redos.py"))
assert _spec and _spec.loader
redos = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(redos)


class Rec:
    """Answers by the audio's length: the turn as kept gets `first`, any longer audio gets `second`."""

    def __init__(self, first: str, second: str, n: int) -> None:
        self.first, self.second, self.n, self.calls = first, second, n, []

    def transcribe(self, samples, piece=False):
        self.calls.append(samples.size)
        return self.first if samples.size == self.n else self.second


@pytest.fixture(autouse=True)
def lead_on(monkeypatch):
    """The value to try, on for these tests: it ships off (config.SHORT_TURN_LEAD_S)."""
    monkeypatch.setenv("COMMAND_BRIDGE_SHORT_TURN_LEAD_S", "0.5")


def test_it_ships_off(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_SHORT_TURN_LEAD_S")
    assert config.short_turn_lead_s() == 0.0
    x = np.ones(16000, dtype=np.float32)
    rec = Rec("Oil the milk.", "Boil the milk.", x.size)
    assert _again(rec, x, "Oil the milk.") == "Oil the milk." and rec.calls == []


@pytest.fixture
def stamps(monkeypatch):
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    return got


def _again(rec, samples, text):
    st = server.TunnelState("t", token=None)

    async def go():
        return await server._short_turn_again(st, rec, samples, text, asyncio.get_running_loop())
    return asyncio.run(go())


def test_the_lead_in_adds_only_what_the_preroll_does_not_hold():
    x = np.ones(1600, dtype=np.float32)
    y = asr.with_lead_in(x, 0.5)
    assert y.size == 1600 + int(0.3 * config.TARGET_SR) and not y[:4800].any() and y.dtype == x.dtype
    assert asr.with_lead_in(x, 0.2) is x and asr.with_lead_in(x, 0.0) is x


def test_a_short_turn_is_decoded_again_with_more_silence_and_that_text_kept(stamps):
    x = np.ones(16000, dtype=np.float32)
    rec = Rec("Oil the milk.", "Boil the milk.", x.size)
    assert _again(rec, x, "Oil the milk.") == "Boil the milk."
    assert rec.calls == [x.size + int(0.3 * config.TARGET_SR)]
    [(stage, kw)] = stamps
    assert stage == "short_relead" and kw["changed"] is True and kw["words"] == 3
    assert isinstance(kw["ms"], float) and kw["ms"] >= 0, "the second decode's cost, read beside what it bought"
    assert "Boil" not in repr(kw) and "milk" not in repr(kw), "the stamp never holds his words"


def test_a_longer_turn_is_decoded_once(stamps):
    x = np.ones(16000, dtype=np.float32)
    rec = Rec("", "", x.size)
    assert _again(rec, x, "this one has five words") == "this one has five words"
    assert rec.calls == [] and stamps == []


def test_an_empty_turn_is_not_decoded_again(stamps):
    rec = Rec("", "x", 10)
    assert _again(rec, np.ones(10, dtype=np.float32), "") == "" and rec.calls == []


def test_an_empty_second_decode_keeps_the_first(stamps):
    x = np.ones(16000, dtype=np.float32)
    assert _again(Rec("Send it.", "  ", x.size), x, "Send it.") == "Send it."
    assert stamps[0][1]["changed"] is False


def test_the_setting_at_zero_turns_it_off(monkeypatch, stamps):
    monkeypatch.setenv("COMMAND_BRIDGE_SHORT_TURN_LEAD_S", "0")
    x = np.ones(16000, dtype=np.float32)
    rec = Rec("Oil the milk.", "Boil the milk.", x.size)
    assert _again(rec, x, "Oil the milk.") == "Oil the milk." and rec.calls == []


@pytest.mark.parametrize("raw, want", [("0.5", 0.5), ("0", 0.0), ("-1", 0.0), ("9", 2.0), ("nan", 0.0), ("x", 0.0)])
def test_the_setting_is_held_to_0_to_2(monkeypatch, raw, want):
    monkeypatch.setenv("COMMAND_BRIDGE_SHORT_TURN_LEAD_S", raw)
    assert config.short_turn_lead_s() == want


def test_a_whole_decode_goes_through_it(monkeypatch, stamps):
    x = np.ones(16000, dtype=np.float32)
    rec = Rec("Oil the milk.", "Boil the milk.", x.size)
    st = server.TunnelState("t", token=None)

    async def go():
        return await server._decode_turn(st, rec, x, asyncio.get_running_loop(), None)
    assert asyncio.run(go()) == "Boil the milk."


def test_a_short_turn_through_the_whole_turn_path_is_logged_as_the_second_decode_heard_it(monkeypatch, tmp_path):
    """The re-decode on, as in production, through the real `_emit`: his turn is logged with the second reading."""
    from command_bridge import store, voiceprint
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    (tmp_path / "titanet.onnx").write_bytes(b"x")
    st.embedder.model_path = str(tmp_path / "titanet.onnx")
    x = np.zeros(16000, dtype=np.float32)
    rec = Rec("hey magnus oil milk", "hey magnus boil milk", x.size)
    st.recognizer.transcribe = rec.transcribe
    monkeypatch.setattr(st.embedder, "embed", lambda _s: np.ones(192, dtype=np.float32))
    monkeypatch.setattr(voiceprint, "match_profile", lambda _e: (config.owner_name(), 0.8, "deskmic"))

    async def go():
        await server._emit(st, (x, 0.0, 1.0), asyncio.get_running_loop())
    asyncio.run(go())
    turn = store.read_turns("t")[-1]
    assert turn["text"] == "hey magnus boil milk" and turn["addressed"] is True, turn
    assert rec.calls == [x.size, x.size + int(0.3 * config.TARGET_SR)]


# ---- the count of redone short commands --------------------------------------------------------------------------------

def _turn(wall, text, addressed=True):
    return {"wall": wall, "text": text, "addressed": addressed}


def test_a_short_command_said_again_soon_is_a_redo():
    days = redos.per_day([
        _turn("2026-01-02T10:00:00-05:00", "Oil the milk."),
        _turn("2026-01-02T10:00:04-05:00", "Boil the milk."),       # the same last word, 4 s later: a redo
        _turn("2026-01-02T10:05:00-05:00", "Paint the wall."),
        _turn("2026-01-02T10:06:00-05:00", "Paint the door."),      # a minute later: not a redo
        _turn("2026-01-02T10:07:00-05:00", "Yes."),
        _turn("2026-01-02T10:07:03-05:00", "Yes."),                 # the same words: said twice, not misheard
        _turn("2026-01-03T09:00:00-05:00", "Go on then."),
        _turn("2026-01-03T09:00:05-05:00", "Okay so then."),        # shares a word that is not common: a redo
        _turn("2026-01-03T09:01:00-05:00", "this turn is far too long to count"),
    ])
    assert days == {"2026-01-02": {"short": 6, "redone": 1, "share": 0.167},
                    "2026-01-03": {"short": 2, "redone": 1, "share": 0.5}}


def test_unaddressed_turns_and_common_words_alone_never_count():
    days = redos.per_day([
        _turn("2026-01-02T10:00:00-05:00", "Send the thing."),
        _turn("2026-01-02T10:00:03-05:00", "Send the thing over.", addressed=False),
        _turn("2026-01-02T10:00:06-05:00", "I see a cat."),
        _turn("2026-01-02T10:00:08-05:00", "A dog, I think."),       # only `a` and `i` shared
    ])
    assert days["2026-01-02"]["redone"] == 0 and days["2026-01-02"]["short"] == 3     # the unaddressed one not counted


def test_the_bracket_of_the_second_pass_is_not_a_word():
    assert redos.words("Slice it thin. [or: sliced thin.]") == ["slice", "it", "thin"]
