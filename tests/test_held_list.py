"""`held` lists a lane's unheard clips with their words, and demoting a lead reports what it was holding.

JJ, on demoting kepler from lead with clips still held: "Have them
dropped, but first understand what Kepler was trying to say." · "that should be a normal part of normal
operation when demoting an agent." `retract` already drops them; nothing let the lead READ them first.

Drives the real `handle_say` / `handle_held` / `handle_liaison` with TTS stubbed; he is on magnus.
"""
import asyncio
import json

import pytest

from command_bridge import server
from tests.test_replaces import _Req, _Sock


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("kepler")
    st.channel_open = True
    st.cues_enabled = False
    st.clients.add(_Sock())
    return st


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None: (text.encode() * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


def _call(handler, state, body=None, query=None):
    req = _Req(state, body or {})
    req.query = query or {}
    resp = asyncio.run(handler(req))
    return resp.status, json.loads(resp.body.decode("utf-8"))


def test_held_lists_a_lanes_unheard_clips_with_their_words(state):
    _call(server.handle_say, state, {"text": "The audit is done.", "lane": "kepler"})
    _call(server.handle_say, state, {"text": "Two findings need you.", "lane": "kepler"})
    code, r = _call(server.handle_held, state, query={"lane": "kepler"})
    assert code == 200
    assert [c["text"] for c in r["held"]] == ["The audit is done.", "Two findings need you."]
    assert all(c["id"] and c["at"] for c in r["held"])
    # reading changes nothing: the clips are still held
    assert len(state.lane_held["kepler"]) == 2


def test_held_lists_every_place_an_unheard_clip_waits(state):
    """JJ: magnus read `held` as [] while five clips waited in the undelivered queue (said with
    the orb off), and then they played over him. Mutation: list `lane_held` alone again and this goes red."""
    _call(server.handle_say, state, {"text": "Kepler, said off-lane.", "lane": "kepler"})   # he is on magnus
    state.channel_open = False                                                                 # the orb goes off
    _call(server.handle_say, state, {"text": "Magnus, said with the orb off.", "lane": "magnus"})
    assert len(state.undelivered) == 1, "the precondition: an undelivered clip"

    code, r = _call(server.handle_held, state, query={"lane": "magnus"})
    assert code == 200
    assert [(c["text"], c["where"]) for c in r["held"]] == [("Magnus, said with the orb off.", "undelivered")]
    assert r["held"][0]["age_s"] is not None and r["held"][0]["age_s"] >= 0
    assert "retract --lane magnus all" in r["remedy"]

    code, r = _call(server.handle_held, state, query={"lane": "kepler"})
    assert [(c["text"], c["where"]) for c in r["held"]] == [("Kepler, said off-lane.", "held")]


def test_held_lists_a_sent_clip_without_a_receipt_as_sent(state):
    """A clip on its way to his speaker, no receipt yet: he has not heard it either, so it is listed, marked `sent`
    and, as the oldest out, `playing`."""
    _call(server.handle_say, state, {"text": "Magnus, live.", "lane": "magnus"})
    assert state.lane_inflight.get("magnus"), "the precondition: sent, no receipt"
    code, r = _call(server.handle_held, state, query={"lane": "magnus"})
    assert [(c["text"], c["where"], c.get("playing")) for c in r["held"]] == [("Magnus, live.", "sent", True)]


def test_held_needs_a_known_lane(state):
    code, r = _call(server.handle_held, state, query={"lane": "nobody"})
    assert code == 400 and r["code"] == "unknown_lane"


def test_demoting_a_lead_reports_its_held_clips(state):
    _call(server.handle_liaison, state, {"on": True, "liaisons": {"magnus": [], "kepler": []}})
    _call(server.handle_say, state, {"text": "The dashboard is ready to demo.", "lane": "kepler"})
    code, r = _call(server.handle_liaison, state, {"on": True, "liaisons": {"magnus": ["kepler"]}})
    assert code == 200
    assert [c["text"] for c in r["demoted_held"]["kepler"]] == ["The dashboard is ready to demo."]
    assert "retract --lane kepler all" in r["demoted_remedy"]


def test_a_lane_that_left_can_still_have_its_held_clips_dropped(state):
    """nova left the room with a clip held, and `retract --lane nova` answered unknown_lane (2026-10-29)."""
    state.lanes.add("nova")
    _call(server.handle_say, state, {"text": "Want me to do that pass now?", "lane": "nova"})
    state.lanes.remove("nova")
    code, r = _call(server.handle_retract, state, {"clips": ["all"], "lane": "nova"})
    assert code == 200 and len(r["retracted"]) == 1 and not state.lane_held.get("nova")
    code, r = _call(server.handle_retract, state, {"clips": ["all"], "lane": "ghost"})
    assert code == 400 and r["code"] == "unknown_lane"


def test_a_demotion_with_nothing_held_says_nothing(state):
    _call(server.handle_liaison, state, {"on": True, "liaisons": {"magnus": [], "kepler": []}})
    code, r = _call(server.handle_liaison, state, {"on": True, "liaisons": {"magnus": ["kepler"]}})
    assert code == 200 and "demoted_held" not in r
