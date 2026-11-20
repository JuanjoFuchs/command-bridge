"""Follow-ups to the live-lane hold release (the fifth verifier, 2026-11-17; magnus 18:14: delay-only, fixed next).

1. A barge that never becomes a turn (noise the segmenter drops, a mute, the orb off, a closed page) left `barge_open`
   set until his next real turn, so the held clip waited, and a newer clip played before it.
2. `command-bridge consumed` sent no lane, so a lane's own read never moved its cursor and its held clip waited.

NO SERVER IS STARTED HERE.
"""
import argparse
import asyncio
import time
from typing import Any, cast

import pytest

from command_bridge import cli, server
from tests.test_live_hold_release import (  # noqa: F401  (_fake_tts: an autouse fixture, so imported to apply here)
    _fake_tts,
    _state,
    barge_returns_one_to_the_live_hold,
    texts,
)


@pytest.fixture
def room(monkeypatch, tmp_path):
    """test_live_hold_release's room, built here rather than imported (an imported fixture is shadowed by its use)."""
    return _state(monkeypatch, tmp_path, gate_enabled=True)


def test_a_noise_barge_ends_when_he_goes_quiet_and_the_hold_plays(room):
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    st.barge_open, st.barge_open_at = True, time.monotonic()   # a barge fired on a burst the segmenter will drop
    st.user_speaking = True
    asyncio.run(server._release_live_hold(st, "read"))     # nothing releases while it is open
    assert texts(sock) == []
    asyncio.run(server._on_control(st, '{"type": "speaking", "value": false}', cast(Any, sock)))
    assert st.barge_open is False
    assert texts(sock) == ["second"]


def test_going_quiet_while_a_turn_is_still_being_transcribed_releases_nothing_yet(room, monkeypatch):
    """That burst closes through `_emit`, whose turn-end release decides; going quiet is not the end of it."""
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    st.barge_open, st.barge_open_at = True, time.monotonic()
    st.speech_pending = 1
    asyncio.run(server._on_control(st, '{"type": "speaking", "value": false}', cast(Any, sock)))
    assert st.barge_open is True and texts(sock) == []


def test_a_mute_ends_the_barge_so_the_unmute_releases(room):
    st, sock = room
    barge_returns_one_to_the_live_hold(st, sock)
    st.barge_open, st.barge_open_at = True, time.monotonic()
    asyncio.run(server._set_mute(st, True, "cli"))
    assert st.barge_open is False
    asyncio.run(server._set_mute(st, False, "cli"))
    assert texts(sock) == ["second"]


def test_a_new_reply_waits_out_a_barge_and_plays_when_the_flag_proves_stuck(room, monkeypatch):
    """magnus, 18:49: hold new replies on the barge flag too, and if it is still up after a bound with no speech from
    him, clear it, log it loudly, and play the reply rather than drop it."""
    import time
    st, sock = room
    monkeypatch.setattr(server.config, "BARGE_OPEN_MAX_QUIET_S", 0.4)
    st.barge_open, st.barge_open_at = True, time.monotonic()
    t0 = time.monotonic()
    asyncio.run(server._speak(st, "fresh", None, lane="magnus"))
    waited = time.monotonic() - t0
    assert texts(sock) == ["fresh"], "played, not dropped"
    assert waited >= 0.35, f"it went out after {waited:.2f}s: the barge did not hold it"
    assert st.barge_open is False and "barge" in st.errors, "cleared as stuck, and said so"


def test_his_ongoing_speech_keeps_the_barge_up(room, monkeypatch):
    """The bound counts from his LAST speech: a long turn never trips it."""
    import time
    st, _sock = room
    monkeypatch.setattr(server.config, "BARGE_OPEN_MAX_QUIET_S", 0.4)
    st.barge_open, st.barge_open_at = True, time.monotonic() - 30
    st.last_speech_at = time.monotonic()
    assert server._barge_holds(st) is True and st.barge_open is True


def test_consumed_sends_the_lane_it_was_given(monkeypatch):
    sent = {}
    monkeypatch.setattr(cli, "_request", lambda session, path, payload: sent.update(path=path, **payload) or {})
    cli.cmd_consumed(argparse.Namespace(session="main", cursor=7, not_responding=False, lane="magnus"))
    assert sent == {"path": "/consumed", "cursor": 7, "lane": "magnus"}
    sent.clear()
    cli.cmd_consumed(argparse.Namespace(session="main", cursor=7, not_responding=False, lane=None))
    assert "lane" not in sent
