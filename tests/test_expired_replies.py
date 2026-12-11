"""Spec 021 — a reply that expires tells the AGENT, and waits half an hour before it does.

**The two halves came from one turn.** JJ, after losing replies to a bound he had
never agreed to:

    "But why are replies expiring after ten minutes? I haven't made that call."
    "I think 10 minutes is too short. I think we should make it 30 minutes. And when it expires,
     it shouldn't tell me. It should tell the agent. The agent should be aware that their replies
     had expired and did not reach me. Maybe it helps them restate."

🔴 **The silence was the real defect, not the number.** An expiry used to be invisible in both
directions: he never learned a reply had existed, and the agent that wrote it went on believing it
had been delivered — so it never restated, and the exchange simply had a hole in it that neither
party could see. Telling HIM would be noise on a phone; telling the AGENT is actionable, because
the agent is the only party that can do anything about it.
"""
import time

import pytest

from command_bridge import server


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("dev", "tok", True)


def hold(state, lane, text, age_s=0.0, clip="clip-1"):
    """Put a clip on a lane's hold queue, optionally already `age_s` seconds old."""
    state.lane_held.setdefault(lane, []).append({
        "header": {"id": clip, "text": text, "lane": lane},
        "pcm": b"\x00\x00" * 8,
        "at": time.time() - age_s,
    })


# ================================================ no clip expires any more (JJ)


def test_no_reply_expires_by_age_and_none_is_reported_expired(state):
    """The age bounds this file used to pin (10 min, 30 min, then 8 h) are retired: *"I don't want a expiration. I
    want you To you know get a reminder and have the ability to edit the queueed up turns."* A clip three days old is
    still waiting, and nothing tells the agent it expired; it is reminded instead (tests/test_clip_reminders.py).
    The `expired` notice itself stays, for a `say --now` that failed and a clip dropped as it would start into him."""
    hold(state, "atlas", "three days old", age_s=3 * 86400)
    server._prune_lane_held(state, "atlas")

    assert len(state.lane_held.get("atlas", [])) == 1
    assert not state.lane_expired.get("atlas")


def test_a_single_agent_session_never_populates_this(state):
    """NFR1. Nothing is held off-lane when there is only one lane, so this whole mechanism stays
    invisible to the common case — including on the memory it would otherwise occupy."""
    server._prune_lane_held(state, "magnus")

    assert state.lane_expired == {}
    assert state.lane_held == {}


# ============================================= and `next` now tells the agent to reissue (2026-09-09)


def test_the_next_hint_leads_with_the_reissue_when_a_reply_expired():
    """JJ: recording the notice was not enough — the `expired` field alone was read as
    FYI and walked past (*"you haven't reissued it ... improve the next hint telling you to
    reissue"*). So when a watch carries expired replies, `next` — the field the agent acts on — LEADS
    with the restate, ahead of the wait it displaced, and still names the wait."""
    from command_bridge import cli

    result = {"next": "command-bridge watch --lane magnus --since 42",
              "expired": [{"text": "the answer he never heard", "clip": "c1", "waited_s": 1904.3}]}
    cli._lead_next_with_reissue(result, _args("magnus"))

    # Spec 061: `next` is a command, so the reissue IS the next command — the runnable say — and
    # the reason rides in `next_why` every time (an event, not a state).
    assert result["next"] == 'command-bridge say --lane magnus --now "…"', "the reissue leads"
    assert "REISSUE" in result["next_why"] and "EXPIRED" in result["next_why"]


def test_the_reissue_hint_is_absent_when_nothing_expired():
    """The common case pays nothing: no `expired`, `next` is untouched."""
    from command_bridge import cli

    result = {"next": "command-bridge watch --lane magnus --since 7"}
    cli._lead_next_with_reissue(result, _args("magnus"))

    assert result == {"next": "command-bridge watch --lane magnus --since 7"}


def test_the_reissue_hint_counts_and_pluralises_and_names_the_lane():
    from command_bridge import cli

    result = {"next": "X", "expired": [{"text": "a"}, {"text": "b"}]}
    cli._lead_next_with_reissue(result, _args("atlas"))

    assert "2 earlier replies" in result["next_why"]
    assert "--lane atlas" in result["next"]


def test_the_reissue_hint_drops_the_lane_flag_for_a_single_lane_session():
    """A single-lane session has no `--lane`; the say command must still be runnable as written."""
    from command_bridge import cli

    result = {"next": "X", "expired": [{"text": "a"}]}
    cli._lead_next_with_reissue(result, _args(None))

    assert 'command-bridge say --now "…"' in result["next"]
    assert "--lane" not in result["next"]


def _args(lane):
    """The caller's invocation, as `_lead_next_with_reissue` reads it (spec 061: it builds the say)."""
    import types
    return types.SimpleNamespace(session="main", lane=lane)
