"""No clip expires; the agent is reminded of what waits for him and keeps it true, and it all plays when he is back.

Nothing drops by age or count: a clip he never heard is his agent's to change or drop, not a clock's. Nothing waits
for his next turn: what is queued plays the moment he turns the orb on. And a reminder per lane
COMMAND_BRIDGE_CLIP_REMIND_S (10 min) into a wait carries each clip's whole text and age, so it can be edited or
retracted before he is back.

Drives the real `handle_say`, `_flush_undelivered`, `handle_release`, `handle_edit`, `_reminders_due`, the `played`
handler and the turn-end release.
"""
import argparse
import asyncio
import json
import time

import pytest

from command_bridge import alerts as alerts_mod
from command_bridge import cli, config, server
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
    monkeypatch.setattr(server.tts, "synthesize",
                        lambda text, voice=None, speed=None, pause=None: (text.encode() * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


def _call(handler, state, body=None, query=None):
    req = _Req(state, body or {})
    req.query = query or {}
    resp = asyncio.run(handler(req))
    return resp.status, json.loads(resp.body.decode("utf-8"))


def _sock(state):
    return next(iter(state.clients))


def _sent(state):
    return [h["text"] for h in _sock(state).headers if h.get("type") == "audio_header" and not h.get("cue")]


def _orb_off_say(state, text, lane="magnus", age_s=0.0):
    """Said with the orb off: the undelivered queue. `age_s` back-dates it."""
    state.channel_open = False
    code, r = _call(server.handle_say, state, {"text": text, "lane": lane})
    assert code == 200, r
    state.undelivered[-1]["at"] = time.time() - age_s
    state.channel_open = True
    return state.undelivered[-1]["header"]["id"]


def _alerts(state, lane):
    return [a for a in state.lane_alerts.get(lane, []) if a.get("kind") == "clips_waiting"]


# ------------------------------------------------------------------ nothing expires


def test_nothing_on_the_hold_is_dropped_by_age_or_count(state):
    """Mutation: put the 8 h bound or the 8-clip cap back in `_prune_lane_held` and this goes red."""
    for i in range(12):
        _call(server.handle_say, state, {"text": f"kepler {i}", "lane": "kepler"})   # he is on magnus: held
    for c in state.lane_held["kepler"][:3]:
        c["at"] = time.time() - 3 * 86400                                              # three days old
    server._prune_lane_held(state, "kepler")
    assert len(state.lane_held["kepler"]) == 12
    assert not state.lane_expired.get("kepler")


def test_nothing_undelivered_is_dropped_by_age_or_count(state):
    for i in range(12):
        _orb_off_say(state, f"magnus {i}", age_s=3 * 86400 if i < 3 else 0)
    assert len(state.undelivered) == 12, "queued with the orb off, nothing trimmed"


# ------------------------------------------------------------------ he is back: it all plays


def _orb(state, on):
    asyncio.run(server._on_control(state, json.dumps({"type": "channel", "value": on}), _sock(state)))


def _hear_all(state):
    """Receipt each clip as it plays, until nothing is on the air; what he heard, in order."""
    for _ in range(20):
        playing = [c for cs in state.lane_inflight.values() for c in cs]
        if not playing:
            break
        asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": playing[0]["header"]["id"]}),
                                       _sock(state)))
    return _sent(state)


def _away(state):
    """The orb off, with three clips queued, hours to seconds old, the newest said first."""
    _orb_off_say(state, "Just now.", age_s=5)
    _orb_off_say(state, "Six hours ago.", age_s=6 * 3600)
    _orb_off_say(state, "Ten minutes ago.", age_s=600)
    state.channel_open = False


ALL = ["Six hours ago.", "Ten minutes ago.", "Just now."]


def test_turning_the_orb_on_plays_every_queued_clip_oldest_first(state):
    """Mutation: hold back any of them by its age and this goes red."""
    _away(state)
    _orb(state, True)
    assert _sent(state) == ALL[:1], "one at a time, so the rest can still be changed"
    assert _hear_all(state) == ALL and not state.lane_held.get("magnus")


def test_a_clip_that_has_not_started_can_still_be_retracted(state):
    _away(state)
    _orb(state, True)
    waiting = [c["header"]["id"] for c in state.lane_held["magnus"]]
    asyncio.run(server._retract_held(state, "magnus", [waiting[0]]))
    assert _hear_all(state) == ["Six hours ago.", "Just now."]


def test_what_the_live_lane_already_held_plays_too_in_its_place(state):
    """A clip a barge put back, then the orb off and on with others queued. Mutation: play only the undelivered
    queue and this goes red."""
    _orb_off_say(state, "Put back by a barge.", age_s=900)
    barged = state.undelivered.pop()
    _away(state)
    state.lane_held["magnus"] = [barged]
    _orb(state, True)
    assert _hear_all(state) == ["Six hours ago.", "Put back by a barge.", "Ten minutes ago.", "Just now."]


def test_with_nothing_queued_a_held_clip_alone_still_plays(state):
    _orb_off_say(state, "Put back by a barge.", age_s=900)
    state.lane_held["magnus"] = [state.undelivered.pop()]
    state.channel_open = False
    _orb(state, True)
    assert _hear_all(state) == ["Put back by a barge."]


def test_neither_his_mute_nor_a_turn_the_agent_has_not_read_stops_them(state):
    """Nothing waits for him to do more than turn the orb on. Mutation: leave `resend` off, or the unread turn in
    place, and the second clip never plays."""
    _away(state)
    state.muted = True
    state.lane_awaiting_read["magnus"] = 7
    _orb(state, True)
    assert _hear_all(state) == ALL


def test_an_announcement_whose_result_is_queued_too_is_not_heard(state):
    """"I'm starting X" and then X's result, both said while he was away. Mutation: keep the announcement and this
    goes red."""
    state.channel_open = False
    for text, intent in (("I'm starting it.", True), ("It is done.", False)):
        _call(server.handle_say, state, {"text": text, "lane": "magnus", "intent": intent})
    assert [c["header"]["text"] for c in state.undelivered] == ["It is done."]
    _orb(state, True)
    assert _hear_all(state) == ["It is done."]


def test_an_announcement_with_nothing_after_it_is(state):
    state.channel_open = False
    _call(server.handle_say, state, {"text": "Still working.", "lane": "magnus"})
    _call(server.handle_say, state, {"text": "I'm starting it.", "lane": "magnus", "intent": True})
    _orb(state, True)
    assert _hear_all(state) == ["Still working.", "I'm starting it."]


def test_another_lanes_clips_stay_as_raised_hands(state):
    _call(server.handle_say, state, {"text": "Kepler's report.", "lane": "kepler"})
    _away(state)
    _orb(state, True)
    assert _hear_all(state) == ALL and len(state.lane_held["kepler"]) == 1


def test_an_edit_while_he_is_away_is_synthesized_then_and_nothing_renders_when_he_is_back(state, monkeypatch):
    """What he hears when he is back is fresh and already prepared: an edit's audio is made when it is edited."""
    _away(state)
    cid = next(c["header"]["id"] for c in state.undelivered if c["header"]["text"] == "Six hours ago.")
    code, _ = _call(server.handle_edit, state, {"lane": "magnus", "clip": cid, "text": "Still true, and fresh."})
    assert code == 200
    assert next(c for c in state.undelivered if c["header"]["id"] == cid)["pcm"] == b"Still true, and fresh." * 8
    monkeypatch.setattr(server.tts, "synthesize", lambda *a, **k: pytest.fail("rendered while he waits"))
    _orb(state, True)
    assert _hear_all(state) == ["Still true, and fresh.", *ALL[1:]]


def test_they_play_across_a_restart_however_long_it_took(state, monkeypatch):
    """Mutation: hold a file older than the restart window back and this goes red."""
    monkeypatch.setattr(server, "_held_stale_s", lambda: -1.0)
    _away(state)
    old = state.undelivered.pop(1)                       # one was on the lane's hold already
    state.lane_held["magnus"] = [old]
    server._persist_held(state)
    back = server.TunnelState("t", token=None)
    back.lanes, back.cues_enabled, back.channel_open = state.lanes, False, False
    back.clients.add(_Sock())
    server._restore_held(back)
    _orb(back, True)
    assert _hear_all(back) == ALL


# a socket coming back by itself, in the middle of a conversation


def _reconnect(state):
    asyncio.run(server._flush_undelivered(state))
    server._resolve_unheard(state)


def test_a_socket_back_by_itself_leaves_what_a_barge_holds(state):
    _orb_off_say(state, "He talked over this.", age_s=20)
    state.lane_held["magnus"] = [state.undelivered.pop()]
    state.barge_open, state.barge_open_at = True, time.monotonic()
    _reconnect(state)
    assert _sent(state) == [] and not state.lane_held["magnus"][0].get("chain")


def test_nor_does_it_play_past_his_unread_turn(state):
    _orb_off_say(state, "Older than his question.", age_s=20)
    state.lane_held["magnus"] = [state.undelivered.pop()]
    state.lane_awaiting_read["magnus"] = 7
    _reconnect(state)
    assert _sent(state) == []
    state.lane_consumed["magnus"] = 7
    asyncio.run(server._release_live_hold(state, "read"))
    assert _sent(state) == ["Older than his question."]


def test_with_neither_it_plays_the_lot(state):
    _away(state)
    state.channel_open = True
    _reconnect(state)
    assert _hear_all(state) == ALL


# ------------------------------------------------------------------ release


def test_release_plays_the_held_clips_now_one_at_a_time(state):
    """Mutation: make `release` leave the clips unmarked and this goes red."""
    a = _orb_off_say(state, "An hour ago, still right.", age_s=3600)
    _orb_off_say(state, "Two hours ago... no, older.", age_s=7200)
    state.lane_held["magnus"], state.undelivered = state.undelivered[::-1], []
    assert _sent(state) == []
    code, r = _call(server.handle_release, state, {"lane": "magnus"})
    assert code == 200 and r["playing"] and len(r["released"]) == 2
    assert _sent(state) == ["Two hours ago... no, older."]
    asyncio.run(server._on_control(state, json.dumps(
        {"type": "played", "id": state.lane_inflight["magnus"][0]["header"]["id"]}), _sock(state)))
    assert _sent(state) == ["Two hours ago... no, older.", "An hour ago, still right."]
    assert a not in [c["header"]["id"] for c in state.lane_held.get("magnus", [])]


def test_release_off_his_lane_says_when_it_will_play(state):
    _call(server.handle_say, state, {"text": "Kepler here.", "lane": "kepler"})
    code, r = _call(server.handle_release, state, {"lane": "kepler"})
    assert code == 200 and not r["playing"] and r["plays"] == "when he comes to your lane"


def test_release_needs_a_lane_when_several_share_the_session(state):
    code, r = _call(server.handle_release, state, {})
    assert code == 400 and r["code"] == "no_lane"


# ------------------------------------------------------------------ the reminder cadence


def test_a_lane_is_reminded_once_its_clips_have_waited_and_not_again_too_soon(state, monkeypatch):
    """Mutation: drop the last-reminded check in `_reminders_due` and the second assertion goes red."""
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_S", "600")
    _call(server.handle_say, state, {"text": "Kepler's report.", "lane": "kepler"})
    now = time.time()
    assert server._reminders_due(state, now) == [], "not waited long enough"
    assert server._reminders_due(state, now + 601) == ["kepler"]
    assert server._clip_reminder(state, "kepler", "reminder")
    state.clip_reminded["kepler"] = now + 601
    assert server._reminders_due(state, now + 700) == [], "reminded 99 s ago"
    [a] = _alerts(state, "kepler")
    assert a["state"] == "reminder" and a["clips"][0]["text"] == "Kepler's report."
    assert "edit --lane kepler" in a["next"] and a["kind"] in alerts_mod.WAKE_KINDS


def test_the_reminder_carries_each_clips_whole_text_and_age(state):
    """Mutation: cut the text to its first words again and this goes red."""
    long = "Nineteen words of a report, so that an agent can tell from the reminder alone whether it still holds."
    _call(server.handle_say, state, {"text": long, "lane": "kepler"})
    state.lane_held["kepler"][0]["at"] = time.time() - 700
    server._clip_reminder(state, "kepler", "reminder")
    [c] = _alerts(state, "kepler")[0]["clips"]
    assert c["text"] == long and 699 <= c["age_s"] <= 705


# ---- one reminder per episode (magnus: "the clips_waiting alert re-fires every ~10 min on the same
# unchanged clip (10m, 20m, 31m, 41m, 52m, 1h02m on clip-1795902822154-1, orb off) ... Each fire wakes my background
# watch and costs a full-context turn. Proper fix: one alert per episode, re-fire only when the held set changes or
# he reconnects.")


def _loop(state, start, ticks, every=600):
    """The reminder loop's passes at start+every+1, start+2*every+1, ...: the lanes reminded at each."""
    fired = []
    for k in range(1, ticks + 1):
        t = start + k * every + 1
        for ln in server._reminders_due(state, t):
            server._clip_reminder(state, ln, "reminder")
            state.clip_reminded[ln] = t          # _clip_reminder stamps the wall clock; the loop's clock is `t`
            fired.append((k, ln))
    return fired


def test_an_unchanged_held_clip_is_reminded_exactly_once_over_an_hour(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_S", "600")
    _call(server.handle_say, state, {"text": "Kepler's report.", "lane": "kepler"})
    assert _loop(state, time.time(), 7) == [(1, "kepler")]   # 10m fires; 20m to 1h10m do not


def test_a_new_clip_is_a_new_episode_and_is_reminded(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_S", "600")
    _call(server.handle_say, state, {"text": "One.", "lane": "kepler"})
    now = time.time()
    assert _loop(state, now, 2) == [(1, "kepler")]
    _call(server.handle_say, state, {"text": "Two.", "lane": "kepler"})
    fired = _loop(state, now + 1200, 3)
    assert fired == [(1, "kepler")], fired                   # once for the new set, then quiet again
    [a] = _alerts(state, "kepler")
    assert [c["text"] for c in a["clips"]] == ["One.", "Two."]


def test_a_clip_leaving_the_hold_is_no_new_episode(state, monkeypatch):
    """magnus: "Yes to added-only: a new clip in the held set or his return re-fires; a removal does not."
    One of two held clips plays (or is retracted): what is left was already reminded of."""
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_S", "600")
    _call(server.handle_say, state, {"text": "One.", "lane": "kepler"})
    _call(server.handle_say, state, {"text": "Two.", "lane": "kepler"})
    now = time.time()
    assert _loop(state, now, 2) == [(1, "kepler")]
    state.lane_held["kepler"].pop(0)                         # "One." leaves the hold, as playing or a retract would
    assert _loop(state, now + 1200, 3) == [], "only a removal: no new reminder"
    _call(server.handle_say, state, {"text": "Three.", "lane": "kepler"})
    assert _loop(state, now + 3000, 3) == [(1, "kepler")], "a new clip after it still fires once"


def test_his_coming_back_is_a_new_episode(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_S", "600")
    _call(server.handle_say, state, {"text": "Kepler's report.", "lane": "kepler"})
    now = time.time()
    assert _loop(state, now, 3) == [(1, "kepler")]
    server._forget_reminded(state)                           # the channel reopened: he is back
    assert _loop(state, now + 1800, 3) == [(1, "kepler")]


def test_the_page_reopening_the_channel_starts_a_new_episode(state, monkeypatch):
    """Through the real handler: the page's `channel` message, closed then open, as his orb going off and on. A source
    read of the wiring would stay green with the call wired in but broken (vela, mizar on release-docs)."""
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_S", "600")
    _call(server.handle_say, state, {"text": "Kepler's report.", "lane": "kepler"})
    now = time.time()
    assert _loop(state, now, 3) == [(1, "kepler")]
    ws = _sock(state)
    asyncio.run(server._on_control(state, json.dumps({"type": "channel", "value": False}), ws))
    assert state.clip_reminded_ids["kepler"], "his orb going OFF is no new episode"
    asyncio.run(server._on_control(state, json.dumps({"type": "channel", "value": True}), ws))
    assert state.channel_open
    assert _loop(state, now + 3000, 3) == [(1, "kepler")], "his orb coming back on is"


def _minutes(state, start, until_s, tick=30):
    """The reminder loop's own passes, every 30 s: the minutes into the wait at which kepler was reminded."""
    out = []
    for t in range(tick, int(until_s) + 1, tick):
        if server._reminders_due(state, start + t):
            server._clip_reminder(state, "kepler", "reminder")
            state.clip_reminded["kepler"] = start + t
            out.append(t // 60)
    return out


@pytest.mark.parametrize("how", ["orb off", "no page"])
def test_while_he_is_away_it_repeats_every_ten_minutes_for_an_hour_then_hourly(state, how):
    """Mutation: once per episode again, or never slow down, and this goes red."""
    _call(server.handle_say, state, {"text": "Kepler's report.", "lane": "kepler"})
    state.channel_open = how != "orb off"
    if how == "no page":
        state.clients.clear()
    start = state.lane_held["kepler"][0]["at"]
    assert _minutes(state, start, 4 * 3600) == [10, 20, 30, 40, 50, 60, 120, 180, 240]


def test_a_new_clip_starts_the_ten_minutes_over(state):
    _call(server.handle_say, state, {"text": "One.", "lane": "kepler"})
    state.channel_open = False
    start = state.lane_held["kepler"][0]["at"]
    assert _minutes(state, start, 2 * 3600)[-2:] == [60, 120]
    state.channel_open = True
    _call(server.handle_say, state, {"text": "Two.", "lane": "kepler"})
    state.channel_open = False
    state.lane_held["kepler"][1]["at"] = start = start + 2 * 3600
    assert _minutes(state, start, 2 * 3600) == [10, 20, 30, 40, 50, 60, 120]


def test_the_two_spacings_are_settings(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_S", "1200")
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_LATE_S", "7200")
    _call(server.handle_say, state, {"text": "One.", "lane": "kepler"})
    state.channel_open = False
    assert _minutes(state, state.lane_held["kepler"][0]["at"], 4 * 3600) == [20, 40, 60, 180]


def test_a_new_reminder_replaces_the_one_not_taken_yet(state):
    _call(server.handle_say, state, {"text": "One.", "lane": "kepler"})
    server._clip_reminder(state, "kepler", "reminder")
    _call(server.handle_say, state, {"text": "Two.", "lane": "kepler"})
    server._clip_reminder(state, "kepler", "reminder")
    [a] = _alerts(state, "kepler")
    assert [c["text"] for c in a["clips"]] == ["One.", "Two."]


def test_a_long_queue_is_flagged_not_trimmed(state):
    for i in range(config.UNDELIVERED_MAX + 2):
        _call(server.handle_say, state, {"text": f"report {i}", "lane": "kepler"})
    server._clip_reminder(state, "kepler", "reminder")
    [a] = _alerts(state, "kepler")
    assert f"more than {config.UNDELIVERED_MAX}" in a["text"] and "thin it" in a["next"]
    assert len(state.lane_held["kepler"]) == config.UNDELIVERED_MAX + 2


def test_a_lane_with_nothing_waiting_is_never_reminded(state):
    assert server._clip_reminder(state, "kepler", "reminder") is False
    assert server._reminders_due(state, time.time() + 10_000) == []


def test_the_reminder_is_current_at_take_and_survives_liaison_mode_ending(state):
    _call(server.handle_say, state, {"text": "Kepler's report.", "lane": "kepler"})
    server._clip_reminder(state, "kepler", "reminder")
    assert state.alert_tracker.current(_alerts(state, "kepler")[0])
    kept = alerts_mod.hand_up(state.lane_alerts, "nobody", {}, None, ["magnus", "kepler"], time.time())
    assert [a["kind"] for a in kept.get("kepler", [])] == ["clips_waiting"]


# ------------------------------------------------------------------ edit


def test_edit_changes_the_words_and_keeps_the_place_and_the_id(state):
    _, a = _call(server.handle_say, state, {"text": "First.", "lane": "kepler"})
    _, b = _call(server.handle_say, state, {"text": "Second, now wrong.", "lane": "kepler"})
    code, r = _call(server.handle_edit, state, {"lane": "kepler", "clip": b["id"], "text": "Second, corrected."})
    assert code == 200 and r["edited"] == b["id"]
    held = state.lane_held["kepler"]
    assert [c["header"]["id"] for c in held] == [a["id"], b["id"]]
    assert held[1]["header"]["text"] == "Second, corrected."
    assert held[1]["pcm"] == b"Second, corrected." * 8, "the audio is the new words, not the old"
    assert held[1]["header"]["bytes"] == len(held[1]["pcm"])


def test_edit_reaches_an_undelivered_clip(state):
    cid = _orb_off_say(state, "Old words.")
    code, r = _call(server.handle_edit, state, {"lane": "magnus", "clip": cid, "text": "New words."})
    assert code == 200 and state.undelivered[0]["header"]["text"] == "New words."


def test_edit_cannot_reach_a_clip_already_on_his_speaker_or_unknown(state):
    _, r = _call(server.handle_say, state, {"text": "Live.", "lane": "magnus"})
    code, r2 = _call(server.handle_edit, state, {"lane": "magnus", "clip": r["id"], "text": "Too late."})
    assert code == 409 and r2["code"] == "already_played"
    code, r3 = _call(server.handle_edit, state, {"lane": "magnus", "clip": "clip-nope", "text": "x"})
    assert code == 409 and r3["code"] == "not_found"


def test_edit_cannot_reach_another_lanes_clip(state):
    _, a = _call(server.handle_say, state, {"text": "Kepler's.", "lane": "kepler"})
    code, r = _call(server.handle_edit, state, {"lane": "magnus", "clip": a["id"], "text": "Magnus's now."})
    assert code == 409 and state.lane_held["kepler"][0]["header"]["text"] == "Kepler's."


# ------------------------------------------------------------------ the CLI


def test_the_cli_sends_release_and_edit(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda session, path, payload=None: sent.append((path, payload)) or {})
    cli.cmd_release(argparse.Namespace(session="main", lane="kepler"))
    cli.cmd_edit(argparse.Namespace(session="main", lane="kepler", clip="a", text=["new", "words"]))
    assert sent == [("/release", {"lane": "kepler"}), ("/edit", {"clip": "a", "text": "new words", "lane": "kepler"})]
