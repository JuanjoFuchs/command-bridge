"""Replies said to a phone that had gone to sleep.

Android suspends a backgrounded tab, so the socket drops every time the screen locks — and
`/say` used to answer 409 and throw the reply away. Over one live session that silently ate
several answers: the owner asked a question, got nothing back, and asked it again. Twice he asked the
same question three times.

Live, 2026-08-01: "whenever the client is disconnected or you detect that my phone is locked
or whatever, you should queue up your reply back to me. So whenever I reconnect, they all send
down to me."

The bounds are as much the feature as the queue is — see UNDELIVERED_MAX / _MAX_AGE_S.
"""
import asyncio
import time

import pytest

from command_bridge import config, server


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("t", token=None)


def queue(state, n, at=None):
    for i in range(n):
        state.undelivered.append({
            "header": {"id": f"clip-{i}", "type": "audio_header"},
            "pcm": b"\x00\x00",
            "at": time.time() if at is None else at,
        })


def test_nothing_is_queued_while_someone_is_listening(state):
    """The queue is a fallback, not the normal path."""
    assert state.undelivered == []


def test_no_clip_is_dropped_for_its_age_or_the_queues_length(state, monkeypatch):
    """The count cap and the age window this file used to pin are retired (JJ: *"I don't want a
    expiration. I want you To you know get a reminder"*). The stack he would come back to is handled by holding the
    stale ones for review and reminding the agent (tests/test_clip_reminders.py), never by dropping them silently,
    which is what this queue did. Mutation: trim the queue in the flush again and this goes red."""
    monkeypatch.setattr(server, "_send_clip", lambda *_a, **_k: asyncio.sleep(0, True))
    queue(state, config.UNDELIVERED_MAX + 4, at=time.time() - 3 * 86400)
    state.channel_open = True
    asyncio.run(server._flush_undelivered(state))
    held = state.lane_held.get(state.lanes.current, [])
    assert len(held) == config.UNDELIVERED_MAX + 4, "every one is still there, held for review"


def test_flushing_delivers_oldest_first_and_empties_the_queue(state, monkeypatch):
    sent = []

    async def fake_send(_state, header, pcm, inflight=None):
        sent.append(header["id"])
        return True

    monkeypatch.setattr(server, "_send_clip", fake_send)
    queue(state, 3)
    # A phone back with its orb ON. With the orb off the flush holds (spec 036, test_notices).
    state.channel_open = True

    # asyncio.run rather than a pytest-asyncio marker: this suite has no async plugin, and adding
    # a dependency to await two coroutines is a worse trade than three lines here.
    delivered = asyncio.run(server._flush_undelivered(state))

    assert delivered == 3
    assert state.undelivered == [], "a delivered clip must not be delivered twice"
    # ONE AT A TIME (vela): the oldest goes, the rest wait in the server for its receipt.
    assert sent == ["clip-0"]
    lane = state.lanes.current
    for _ in range(2):
        server._clip_played(state, sent[-1])          # its receipt
        asyncio.run(server._flush_lane_held(state, lane))
    assert sent == ["clip-0", "clip-1", "clip-2"], "replies must arrive in the order they were said"


def test_a_flushed_clip_says_how_long_it_waited(state, monkeypatch):
    """A reply arriving 90 seconds after the question, with no sign that time passed, reads as the
    agent being slow rather than the phone having been asleep."""
    sent = []

    async def fake_send(_state, header, pcm, inflight=None):
        sent.append(header)
        return True

    monkeypatch.setattr(server, "_send_clip", fake_send)
    queue(state, 1, at=time.time() - 45)
    state.channel_open = True

    asyncio.run(server._flush_undelivered(state))

    assert sent[0]["delayed_s"] >= 44
