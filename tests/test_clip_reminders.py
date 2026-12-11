"""No clip expires; the agent is reminded of what waits for him, and can edit, retract or release it.

JJ: "you get the ability to review them and edit them". Then: "I don't want a
expiration. I want you To you know get a reminder and have the ability to edit the queueed up turns". The design is vela's;
JJ approved it, "Yeah, perfect. Let us do it.": nothing drops by age or count; when he is back, clips under
COMMAND_BRIDGE_CLIP_STALE_S (2 min) play one at a time and older ones go to the lane's hold with a waking
`clips_waiting` alert (edit / retract / release), playing after his next turn if left; a reminder per lane every
COMMAND_BRIDGE_CLIP_REMIND_S (10 min) while any wait.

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


# ------------------------------------------------------------------ the split when he is back


def test_back_after_a_while_fresh_clips_play_and_stale_ones_wait_with_a_waking_alert(state):
    """The 23:00 case. Mutation: send stale clips with the fresh ones (mark them chain) and this goes red."""
    old = _orb_off_say(state, "Said an hour ago.", age_s=3600)
    _orb_off_say(state, "Said just now.", age_s=5)
    assert asyncio.run(server._flush_undelivered(state)) == 1, "only the fresh one is about to play"
    assert _sent(state) == ["Said just now."]
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == [old]
    assert not state.lane_held["magnus"][0].get("chain"), "held for review, not queued to play"
    [a] = _alerts(state, "magnus")
    assert a["state"] == "back" and a["kind"] in alerts_mod.WAKE_KINDS
    assert [c["id"] for c in a["clips"]] == [old] and a["clips"][0]["words"] == "Said an hour ago."
    assert "release --lane magnus" in a["next"] and "edit --lane magnus" in a["next"]


def test_the_back_alert_names_only_the_stale_clips_not_the_fresh_ones_still_to_play(state):
    """mizar: the back alert named 13 clips while 12 went to the hold. Two fresh clips: the first goes
    out, the second waits on the hold to follow it (a chain clip), and it must not be listed as one that "did not play:
    waited too long". Mutation: build the back alert from every waiting clip again and this goes red."""
    old = _orb_off_say(state, "Said an hour ago.", age_s=3600)
    _orb_off_say(state, "Just now, one.", age_s=6)
    _orb_off_say(state, "Just now, two.", age_s=5)
    asyncio.run(server._flush_undelivered(state))
    assert _sent(state) == ["Just now, one."]
    [a] = _alerts(state, "magnus")
    assert [c["id"] for c in a["clips"]] == [old], a["clips"]
    assert a["text"].startswith("1 clip of yours")


def test_a_stale_clip_left_alone_does_not_follow_the_fresh_ones_but_plays_after_his_next_turn(state):
    _orb_off_say(state, "Said an hour ago.", age_s=3600)
    fresh = _orb_off_say(state, "Said just now.", age_s=5)
    asyncio.run(server._flush_undelivered(state))
    server_sock = _sock(state)
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": fresh}), server_sock))
    assert _sent(state) == ["Said just now."], "the receipt must not send the stale one"
    asyncio.run(server._release_live_hold(state, "turn_end"))
    assert _sent(state) == ["Said just now.", "Said an hour ago."], "after his turn it plays, as any live hold"


def test_the_stale_threshold_is_the_setting(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_STALE_S", "10")
    _orb_off_say(state, "Twenty seconds old.", age_s=20)
    assert asyncio.run(server._flush_undelivered(state)) == 0
    assert _alerts(state, "magnus")


# ------------------------------------------------------------------ release


def test_release_plays_the_held_clips_now_one_at_a_time(state):
    """Mutation: make `release` leave the clips unmarked and this goes red."""
    a = _orb_off_say(state, "An hour ago, still right.", age_s=3600)
    _orb_off_say(state, "Two hours ago... no, older.", age_s=7200)
    asyncio.run(server._flush_undelivered(state))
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
    assert a["state"] == "reminder" and a["clips"][0]["words"] == "Kepler's report."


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
    assert [c["words"] for c in a["clips"]] == ["One.", "Two."]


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


def test_a_back_alert_naming_some_clips_still_records_everything_waiting(state, monkeypatch):
    """The "back" alert names only the stale clips (mizar); the fresh ones it leaves out are still part of
    what waits, so the next pass must not read them as a changed set and fire again (plant E2 was green without this)."""
    monkeypatch.setenv("COMMAND_BRIDGE_CLIP_REMIND_S", "600")
    _call(server.handle_say, state, {"text": "Stale one.", "lane": "kepler"})
    _call(server.handle_say, state, {"text": "Fresh one.", "lane": "kepler"})
    stale = state.lane_held["kepler"][0]["header"]["id"]
    assert server._clip_reminder(state, "kepler", "back", only={stale})
    [a] = _alerts(state, "kepler")
    assert [c["words"] for c in a["clips"]] == ["Stale one."]
    assert _loop(state, time.time(), 4) == [], "the same two clips wait: no new episode"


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
    assert _loop(state, now + 1800, 2) == [], "his orb going OFF is no return"
    asyncio.run(server._on_control(state, json.dumps({"type": "channel", "value": True}), ws))
    assert state.channel_open
    assert _loop(state, now + 3000, 3) == [(1, "kepler")], "his orb coming back on is"


def test_a_new_reminder_replaces_the_one_not_taken_yet(state):
    _call(server.handle_say, state, {"text": "One.", "lane": "kepler"})
    server._clip_reminder(state, "kepler", "reminder")
    _call(server.handle_say, state, {"text": "Two.", "lane": "kepler"})
    server._clip_reminder(state, "kepler", "reminder")
    [a] = _alerts(state, "kepler")
    assert [c["words"] for c in a["clips"]] == ["One.", "Two."]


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
