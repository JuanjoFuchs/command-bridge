"""Spec 026 — every gate knows its lane.

Nine specs fixed one instance each of a single defect: **a fact made per-lane in STORAGE and left
session-wide in RESOLUTION.** He stopped asking for the tenth fix and asked for the sweep:

    "But I didn't barge in. I just switched the lane and was listening. I didn't interrupt you."
    "I need you to run a critical audit of all these gates and all the features to make sure that
     they are lane aware."

The audit found four more. This file guards all of them.

🔴 **DRIVE THE REAL PATH OR DO NOT CLAIM TO.** Two worthless tests shipped on 2026-08-26 by
re-implementing the server's own line in a local helper; both passed against broken code and only a
mutation check found them out. Everything below calls `_speak`, `_maybe_barge`, `_set_lane`,
`_flush_undelivered` or the real control handler. Every assertion here was confirmed by reverting
its fix and watching it go red.
"""
import asyncio
import json

import numpy as np
import pytest

from command_bridge import server


class _Sock:
    def __init__(self):
        self.headers = []
        self.blobs = []

    async def send_json(self, payload):
        self.headers.append(payload)

    async def send_bytes(self, data):
        self.blobs.append(data)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("atlas")
    st.lanes.add("kepler")
    st.channel_open = True
    st.cues_enabled = False
    return st


@pytest.fixture
def sock(state):
    s = _Sock()
    state.clients.add(s)
    return s


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    def synth(text, voice=None, speed=None, pause=None):
        return (text.encode("utf-8") * 8), 22050

    monkeypatch.setattr(server.tts, "synthesize", synth)
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


@pytest.fixture
def his_voice(state, monkeypatch):
    """Make the voiceprint say "that is him, not the agent", so a barge can actually fire."""
    monkeypatch.setattr(type(state.embedder), "available", property(lambda _s: True))
    monkeypatch.setattr(state.embedder, "embed", lambda _s: [0.1] * 192)
    monkeypatch.setattr(server.voiceprint, "match", lambda _e: ("me", 0.99))
    monkeypatch.setattr(server.config, "barge_in_enabled", lambda: True)
    monkeypatch.setattr(server.config, "barge_in_threshold", lambda: 0.15)


def _loud():
    return np.ones(int(16000 * 1.5), dtype=np.float32) * 0.2


def say_on(state, lane, text):
    """Speak as `lane`, with that lane live so the clip actually goes out."""
    state.lanes.switch(lane)
    return asyncio.run(server._speak(state, text, None, lane=lane))


def say_off_lane(state, lane, text):
    """Speak as `lane` while he is looking at somebody else, so the clip is HELD."""
    return asyncio.run(server._speak(state, text, None, lane=lane))


class _Req:
    """The bare surface `handle_say` touches. The blue tick is written by the HTTP handler, not by
    `_speak`, so a test that called `_speak` would be testing the wrong function entirely."""

    def __init__(self, state, body):
        self.app = {"state": state}
        self.headers = {}
        self.query = {}
        self.remote = "127.0.0.1"
        self._body = body

    async def json(self):
        return self._body


def say_http(state, lane, text):
    """Drive the REAL `say` endpoint, which is where `lane_read_through` is written."""
    return asyncio.run(server.handle_say(_Req(state, {"text": text, "lane": lane})))


# ---------------------------------------------------------------- AC-1: FR1


def test_agent_state_follows_the_lane_he_switches_to(state, sock):
    """🔴 **THE ROOT OF THE BUG HE REPORTED.** `agent_state` was a cache written only when the lane
    it was told about was the live one, and no lane switch ever recomputed it — so from the moment
    he switched it described **the lane he had left**.

    Mutation: restore the stored field and this goes red.
    """
    say_on(state, "magnus", "from magnus")
    assert state.agent_state == "speaking", "magnus is live and speaking"

    asyncio.run(server._set_lane(state, "atlas", why="tap"))

    assert state.lane_states.get("magnus") == "speaking", "magnus really is still mid-clip"
    assert state.agent_state != "speaking", (
        "the live lane is atlas now, and atlas is not speaking — a cache that says otherwise is "
        "what opened the barge gate on a conversation he had left"
    )
    assert state.agent_state == "idle"


def test_assigning_agent_state_still_means_the_live_lane(state, sock):
    """TC1. Three test files and one call site assign it; the meaning is unchanged."""
    state.lanes.switch("atlas")
    state.agent_state = "thinking"
    assert state.lane_states["atlas"] == "thinking"
    assert state.lane_states.get("magnus") != "thinking", "and it must not leak to anybody else"


# ------------------------------------------------------------ AC-2: FR2/FR3


def test_interrupting_the_agent_he_is_talking_to_is_still_a_barge(state, sock, his_voice):
    """The behaviour that must NOT change. He is on magnus, magnus is speaking, he cuts in: that is
    a real interruption, and spec 025 says the clip he heard does not come back."""
    say_on(state, "magnus", "from magnus")
    state.user_speaking = True

    asyncio.run(server._maybe_barge(state, _loud()))

    assert state.barges == 1, "the barge must actually have fired, or this proves nothing"
    assert not state.lane_held.get("magnus"), (
        "he heard it and interrupted it — returning it would replay a turn he already got"
    )


def test_the_gate_opens_on_audio_in_the_air_not_on_the_stale_cache(state, sock, his_voice):
    """FR2. The gate's question is physical: is there a clip on the speaker? `speaking_lane` is the
    honest source. Mutation: point the gate back at `agent_state` and this goes red, because after
    the switch that cache reads "idle" for the live lane while magnus is still audibly talking."""
    say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.user_speaking = True

    asyncio.run(server._maybe_barge(state, _loud()))

    assert state.barges == 1, (
        "audio was still playing, so speaking over it must still stop it — he cannot listen to one "
        "agent and talk to another at the same time"
    )


# ---------------------------------------------------------------- AC-3: FR4


def test_speaking_to_another_lane_returns_the_clip_instead_of_eating_it(state, sock, his_voice):
    """🔴 **WHAT HE ACTUALLY REPORTED.** *"I didn't barge in. I just switched the lane and was
    listening. I didn't interrupt you."*

    The audio has to stop — one speaker, one room — but magnus was never answered, so magnus's
    reply belongs back in its hold with the hand up.

    Mutation: pass `keep_playing=True` unconditionally and this goes red.
    """
    say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.user_speaking = True

    asyncio.run(server._maybe_barge(state, _loud()))

    assert state.barges == 1
    held = [c["header"].get("text") for c in state.lane_held.get("magnus", [])]
    assert held == ["from magnus"], (
        f"magnus was talked over, not interrupted — its reply must come back, got {held}"
    )
    hands = [h for h in sock.headers if h.get("type") == "lane_waiting" and h.get("lane") == "magnus"]
    assert hands and hands[-1]["waiting"] == 1, "and the hand goes back up so he can find it"


def _cut_receipt(state, sock, clip_id, cut="barge_in"):
    """The page's `onended` receipt for a clip `stop_playback` stopped (~8 ms behind it): it marks every
    barge stop `barge_in`, cross-lane or not (shell.html), with how far in he got."""
    asyncio.run(server._on_control(state, json.dumps(
        {"type": "played", "id": clip_id, "cut": cut, "heard_s": 1.2, "duration_s": 4.0}), sock))


def test_the_receipt_of_a_cross_lane_barge_keeps_the_clip_on_its_hold(state, sock, his_voice):
    """Spec 014 FR5 / spec 026 FR3, found by the 2026-11-13 spec audit. The barge put magnus's clip back on
    its hold, then the page's receipt for that very stop arrived and `_clip_played` ("heard anywhere is
    heard", spec 032) retired every copy — so the reply that was meant to come back was DELETED, and magnus
    was told he had cut it off. He had not: he was talking to atlas over it.

    Mutation: drop the cross-lane check in the receipt handler and this goes red."""
    clip = say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))
    _cut_receipt(state, sock, clip["id"])

    held = [c["header"].get("text") for c in state.lane_held.get("magnus", [])]
    assert held == ["from magnus"], f"the stop's own receipt must not retire the clip it returned, got {held}"
    cut = [r for r in state.lane_played.get("magnus", []) if r.get("cut")]
    assert not cut, f"FR5: no 'he cut you off' record for a clip he was not answering, got {cut}"


def test_two_devices_stopping_a_cross_lane_clip_still_leave_it_held(state, sock, his_voice):
    """Two pages play every clip (spec 032), so a stop yields two cut receipts; neither may retire it."""
    clip = say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))
    _cut_receipt(state, sock, clip["id"])
    _cut_receipt(state, sock, clip["id"])
    assert [c["header"].get("text") for c in state.lane_held.get("magnus", [])] == ["from magnus"]


def test_the_returned_clip_replayed_and_then_really_interrupted_is_a_real_cut(state, sock, his_voice):
    """Once the returned clip is SENT again (he came back to magnus), a barge on it is a real one: retired,
    and magnus is told. The cross-lane exemption covers only the earlier stop's receipt."""
    clip = say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))
    _cut_receipt(state, sock, clip["id"])
    state.user_speaking = False
    asyncio.run(server._set_lane(state, "magnus", why="tap"))        # the flush sends it again
    assert not state.lane_held.get("magnus"), "the precondition: it went out again"
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))                  # he interrupts magnus itself
    _cut_receipt(state, sock, clip["id"])

    assert not state.lane_held.get("magnus"), "a real barge on its own lane: not returned"
    cut = [r for r in state.lane_played.get("magnus", []) if r.get("cut")]
    assert cut and cut[-1]["clip"] == clip["id"], "and magnus learns he cut it off"


def test_the_cap_on_returned_clips_drops_the_oldest_not_the_last_by_name(state, sock, his_voice):
    """The memory of returned clips is capped at 64. Trimmed by NAME, a full set of older ids that sort
    after this one would push out the clip just returned, and its receipt would then delete it after all.
    Mutation: trim by sorted id again and this goes red."""
    for i in range(64):
        state.cross_lane_returned[f"zzz-older-{i:02d}"] = float(i)      # older, and later by name
    clip = say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))

    assert len(state.cross_lane_returned) == 64
    assert clip["id"] in state.cross_lane_returned, "the newest return must survive the cap"
    assert "zzz-older-00" not in state.cross_lane_returned, "the oldest is the one dropped"


def test_a_real_barge_still_retires_the_clip_and_tells_the_agent(state, sock, his_voice):
    """The other half: interrupting the agent he is talking to is a real barge (spec 025): the clip is
    retired and the agent learns how far he got. Without this the fix could pass by ignoring every cut."""
    clip = say_on(state, "magnus", "from magnus")
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))
    _cut_receipt(state, sock, clip["id"])

    assert not state.lane_held.get("magnus"), "a clip he talked over on its own lane does not come back"
    cut = [r for r in state.lane_played.get("magnus", []) if r.get("cut")]
    assert cut and cut[-1]["cut"] == "barge_in" and cut[-1]["heard_s"] == 1.2


def test_a_returned_clip_played_in_full_later_is_retired_as_usual(state, sock, his_voice):
    """When he comes back to magnus and hears the returned clip through, that receipt retires it."""
    clip = say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))
    _cut_receipt(state, sock, clip["id"])
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip["id"]}), sock))

    assert not state.lane_held.get("magnus"), "heard in full later: retired"
    assert any(r.get("clip") == clip["id"] and not r.get("cut") for r in state.lane_played.get("magnus", []))


# ---------------------------------------------------------------- AC-4: TC2


def test_a_cross_lane_barge_leaves_a_third_lanes_hold_alone(state, sock, his_voice):
    """Spec 012 TC3, which cost nine clips. Discarding the held speech of an agent he cannot even
    hear would be the tool deciding on his behalf that an answer he never received is unwanted."""
    state.lanes.switch("atlas")
    say_off_lane(state, "kepler", "kepler was waiting")
    assert len(state.lane_held.get("kepler", [])) == 1

    say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))

    assert state.barges == 1
    kept = [c["header"].get("text") for c in state.lane_held.get("kepler", [])]
    assert kept == ["kepler was waiting"], (
        f"kepler was not part of this and must not lose anything, got {kept}"
    )


# ---------------------------------------------------------------- AC-5: FR5


def test_a_clip_queued_while_he_was_away_is_parked_not_played_at_the_wrong_lane(state, monkeypatch):
    """FR5. `_speak` tests `off_lane` BEFORE queueing, so this store only ever holds clips for the
    lane that was live THEN. The flush played all of them into whatever lane is live NOW.

    Mutation: drop the lane check in `_flush_undelivered` and this goes red.
    """
    # Nobody connected: the reply is synthesized and queued rather than refused.
    state.lanes.switch("magnus")
    say_off_lane(state, "magnus", "said while the phone slept")
    assert len(state.undelivered) == 1, "it must have been queued, or this proves nothing"
    assert state.undelivered[0]["lane"] == "magnus", "TC3: the lane travels with the clip"

    # His phone comes back — on a different lane.
    sock = _Sock()
    state.clients.add(sock)
    state.lanes.switch("atlas")
    delivered = asyncio.run(server._flush_undelivered(state))

    assert delivered == 0, (
        "nothing was delivered, and reporting otherwise tells the page that replies just arrived"
    )
    assert not sock.blobs, "magnus's reply must NOT be played into his conversation with atlas"
    held = [c["header"].get("text") for c in state.lane_held.get("magnus", [])]
    assert held == ["said while the phone slept"], (
        f"it belongs on magnus's hold, exactly where _speak would have put it, got {held}"
    )


def test_a_clip_for_the_live_lane_still_flushes_normally(state):
    """The other half: the check must not park everything. Without this the fix could pass by
    simply never delivering anything again."""
    state.lanes.switch("magnus")
    say_off_lane(state, "magnus", "said while the phone slept")

    sock = _Sock()
    state.clients.add(sock)
    delivered = asyncio.run(server._flush_undelivered(state))

    assert delivered == 1
    assert sock.blobs, "he is on magnus, so magnus's reply plays"
    assert not state.lane_held.get("magnus")


def test_a_flushed_clip_can_be_talked_over(state, his_voice):
    """JJ: he talked over five clips a reconnect flushed, and the log shows ten
    `floor_taken` and no `barge_in`. `_flush_undelivered` never set `speaking_lane`, the barge gate, so
    `_maybe_barge` returned at once on every one of them.

    Mutation: drop the `speaking_lane` assignment in `_flush_undelivered` and this goes red."""
    state.lanes.switch("magnus")
    say_off_lane(state, "magnus", "first, said while the phone slept")
    say_off_lane(state, "magnus", "second, said while the phone slept")
    assert len(state.undelivered) == 2, "both must have been queued, or this proves nothing"

    sock = _Sock()
    state.clients.add(sock)
    assert asyncio.run(server._flush_undelivered(state)) == 2
    assert state.speaking_lane == "magnus", "the flushed clips are on the speaker, so magnus is speaking"
    assert state.lane_states.get("magnus") == "speaking"

    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))

    assert state.barges == 1, "he talked over a flushed clip, so it must stop"
    assert any(h.get("type") == "stop_playback" and h.get("reason") == "barge_in" for h in sock.headers)
    assert state.speaking_lane is None and state.lane_states.get("magnus") == "idle"


def _played(state, sock, clip_id):
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip_id}), sock))


def test_after_the_first_flushed_clip_ends_the_rest_can_still_be_talked_over(state, his_voice):
    """mizar's M2 on 0697812: flush five on magnus, clip 1's receipt, he talks over clip 2: no barge, because the
    receipt released magnus by LANE while four of its clips were still on the page.

    Mutation: release on every receipt again (drop `still_on_air`) and this goes red."""
    state.lanes.switch("magnus")
    for i in range(5):
        say_off_lane(state, "magnus", f"clip {i}, said while the phone slept")
    sock = _Sock()
    state.clients.add(sock)
    assert asyncio.run(server._flush_undelivered(state)) == 5
    first = state.lane_inflight["magnus"][0]["header"]["id"]

    _played(state, sock, first)
    assert state.speaking_lane == "magnus", "four of magnus's clips are still on the page"
    assert state.lane_states.get("magnus") == "speaking"

    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))
    assert state.barges == 1, "he talked over clip 2, so it must stop"


def test_a_reply_of_two_live_clips_can_be_talked_over_after_the_first(state, sock, his_voice):
    """mizar's M6, the same on main 07f901a for two live clips: any reply longer than one clip was unbargeable
    after its first."""
    first = say_on(state, "magnus", "first half")
    say_on(state, "magnus", "second half")
    _played(state, sock, first["id"])
    assert state.speaking_lane == "magnus"
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))
    assert state.barges == 1


def test_the_last_receipt_still_releases_the_lane(state, sock):
    """The other half: the gate does not stay open forever. Once nothing of magnus is on the air, idle."""
    a = say_on(state, "magnus", "first half")
    b = say_on(state, "magnus", "second half")
    _played(state, sock, a["id"])
    _played(state, sock, b["id"])
    assert state.speaking_lane is None and state.lane_states.get("magnus") == "idle"


def test_a_clip_with_no_receipt_releases_the_lane_when_it_comes_back(state, sock):
    """A receipt that never comes: `_return_overdue` puts the clip back, and with nothing of magnus left on the air the
    lane is released there, or it would read speaking with the barge gate open."""
    say_on(state, "magnus", "never receipted")
    assert state.speaking_lane == "magnus"
    asyncio.run(server._return_overdue(state, now=9e12))
    assert state.speaking_lane is None and state.lane_states.get("magnus") == "idle"


def test_a_flush_pushes_one_speaking_cue_not_one_per_clip(state, monkeypatch):
    """mizar's green plant (a): dropping the flush's cue left every test green. One cue announces the reply."""
    cues = []

    async def cue(_state, kind, **_kw):
        cues.append(kind)
    monkeypatch.setattr(server, "_push_cue", cue)
    state.lanes.switch("magnus")
    say_off_lane(state, "magnus", "one")
    say_off_lane(state, "magnus", "two")
    cues.clear()                                   # only the flush's own cues count
    state.clients.add(_Sock())
    asyncio.run(server._flush_undelivered(state))
    assert cues.count("speaking") == 1, cues


def test_a_gate_cleared_mid_flush_is_set_again_for_the_next_clip(state, monkeypatch):
    """mizar's green plant (b): setting `speaking_lane` once, before the first clip, was green. Something that clears it
    while the flush is still sending (a receipt, a barge) must not leave the clips after it unstoppable."""
    seen = []
    real = server._send_clip

    async def send(st, header, pcm, **kw):
        seen.append(st.speaking_lane)
        out = await real(st, header, pcm, **kw)
        st.speaking_lane = None                    # cleared between two sends
        return out
    monkeypatch.setattr(server, "_send_clip", send)
    state.lanes.switch("magnus")
    say_off_lane(state, "magnus", "one")
    say_off_lane(state, "magnus", "two")
    sock = _Sock()
    state.clients.add(sock)
    asyncio.run(server._flush_undelivered(state))
    # one at a time since the clip queue: the second goes on the first one's receipt
    _played(state, sock, state.lane_inflight["magnus"][0]["header"]["id"])
    assert seen == ["magnus", "magnus"], seen


def test_a_flush_that_parks_everything_does_not_claim_to_be_speaking(state):
    """The other half: a flush with nothing for the live lane sends nothing, so it must not open the
    barge gate or show magnus as speaking."""
    state.lanes.switch("magnus")
    say_off_lane(state, "magnus", "said while the phone slept")
    sock = _Sock()
    state.clients.add(sock)
    state.lanes.switch("atlas")

    assert asyncio.run(server._flush_undelivered(state)) == 0
    assert state.speaking_lane is None
    assert state.lane_states.get("magnus") != "speaking"


# ---------------------------------------------------------------- AC-6: FR6


def test_the_read_through_tick_uses_the_lanes_own_cursor(state, sock):
    """FR6. `consumed_cursor` is whatever cursor ANY lane last reported — assigned unconditionally,
    not even monotonically — so with two agents reading, this tick claimed that THIS lane had
    answered up to a point a DIFFERENT lane reached.

    Mutation: put `state.consumed_cursor` back and both assertions go red.
    """
    state.consumed_cursor = 99          # atlas read last, and read far ahead
    state.lane_consumed = {"magnus": 5, "atlas": 99}

    state.lanes.switch("magnus")
    say_http(state, "magnus", "from magnus")
    assert state.lane_read_through["magnus"] == 5, (
        "magnus answered what MAGNUS had in hand — 99 is atlas's reading, and claiming it would "
        "mark turns read that nobody on this lane has seen"
    )

    state.lanes.switch("atlas")
    say_http(state, "atlas", "from atlas")
    assert state.lane_read_through["atlas"] == 99


# ------------------------------------------------------- F5: the dead page


def test_the_last_page_leaving_returns_what_it_was_holding(state, sock):
    """F5. The clips were sent, never confirmed, and no receipt is coming from a socket that no
    longer exists — so without this they are simply gone, which is the one thing `lane_held` exists
    to prevent. And a stale `speaking_lane` would leave the barge gate permanently open, so the
    first thing he says after reconnecting registers as an interruption of nobody."""
    say_on(state, "magnus", "first")
    say_on(state, "magnus", "second")
    assert len(state.lane_inflight.get("magnus", [])) == 2

    asyncio.run(server._drop_client(state, sock))

    assert state.speaking_lane is None, "no page, nothing playing — the gate must close"
    assert state.playing_clip is None
    held = [c["header"].get("text") for c in state.lane_held.get("magnus", [])]
    assert held == ["second"], (
        f"the queued one comes back; the one on the speaker he part-heard does not (025), got {held}"
    )


def test_two_clips_in_the_same_millisecond_still_get_different_ids(state, sock, monkeypatch):
    """The id used to be the millisecond timestamp alone, so two replies synthesized inside one
    millisecond shared it — and the playing-clip filter above then dropped BOTH. Found by CI on a
    fast Linux runner, where the test above went red intermittently. Freeze the clock to force it."""
    monkeypatch.setattr(server.time, "time", lambda: 1_700_000_000.0)
    a = say_on(state, "magnus", "first")
    b = say_on(state, "magnus", "second")
    assert a["id"] != b["id"], "two clips, one id: every receipt and barge would treat them as one"


def test_the_receipt_after_a_barge_still_names_its_own_lane(state, sock, his_voice):
    """Spec 026 correcting spec 024. `stop_playback` is what MAKES the receipt, so one is always on
    its way; emptying `clip_owner` wholesale sent it through the `or state.lanes.current` fallback
    and marked the lane he had just turned to idle.

    Mutation: clear the map unconditionally and this goes red.
    """
    clip = say_on(state, "magnus", "from magnus")
    asyncio.run(server._set_lane(state, "atlas", why="tap"))
    asyncio.run(server._set_agent_state(state, "thinking", "atlas"))
    state.user_speaking = True
    asyncio.run(server._maybe_barge(state, _loud()))

    # The browser's `onended`, ~8 ms behind the stop.
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip["id"]}), sock))

    assert state.lane_states.get("atlas") == "thinking", (
        "atlas is mid-thought and had nothing to do with that clip — a receipt must never release "
        "whichever lane happens to be live"
    )


# ---------------------------------------------- an --intent ack does not end the batch (2026-09-11)


def say_http_intent(state, lane, text, intent):
    """The real `say` endpoint, carrying the spec-012 `intent` flag."""
    return asyncio.run(server.handle_say(_Req(state, {"text": text, "lane": lane, "intent": intent})))


def test_an_intent_announcement_leaves_the_batch_open(state, sock):
    """🔴 **ROOT CAUSE, live 2026-09-11.** An `--intent` "on it" ack cleared `lane_holds_turns`, so
    the agent's NEXT pre-reply `watch` — run while he was on another lane — saw the flag down, was
    misread as a plain listen, and blocked off-lane until he came back to resolve it. An
    announcement is a supersedable promise, not the answer (spec 012): it must leave the batch OPEN
    so the pre-say fast path still fires.

    Mutation: drop the `if not intent` guard in `handle_say` and this goes red.
    """
    state.lanes.switch("magnus")
    state.lane_holds_turns["magnus"] = True      # magnus consumed turns it has NOT answered
    state.agent_holds_turns = True
    say_http_intent(state, "magnus", "on it, running the tests", intent=True)
    assert state.lane_holds_turns["magnus"] is True, (
        "an --intent announcement has not answered the batch — clearing holds here is exactly what "
        "made the following pre-say watch block off-lane"
    )
    assert state.agent_holds_turns is True


def test_a_real_reply_still_ends_the_batch(state, sock):
    """The other half, and the guard against a HOT-SPIN: a normal (non-intent) say must still clear
    holds, or every subsequent listen would enter the pre-say fast path and re-arm instantly.

    Mutation: always skip the clear (gate it the wrong way) and this goes red.
    """
    state.lanes.switch("magnus")
    state.lane_holds_turns["magnus"] = True
    state.agent_holds_turns = True
    say_http_intent(state, "magnus", "here is the actual answer", intent=False)
    assert state.lane_holds_turns["magnus"] is False, (
        "a real reply answers the batch — the next wait must be a blocking listen, not a fast check"
    )
