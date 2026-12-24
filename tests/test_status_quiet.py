"""Only news wakes a watch: the status pump's signature must not move with the clock or with a counter (spec 057).

the live server pushed every watch a snapshot about once a second with nothing new, measured as two `status`
reads 3 s apart: `herdr_calls` up by ~20 and `pages[].age_s` by 3. The code showed three more fields that move on
their own (`seconds_since_audio`, the vision and camera grants' `left_s`, the turn model's call counters), after
`gpu_memory.age_s` had done the same (553030c, fixed 36f8e65). No stream reader uses any of them: the only one is the
CLI watch, and `status`, `doctor` and `vision` read /status itself. The clock test moves time for every field at once,
so a field added later that is derived from the clock fails it too.
"""
import time
import types

import pytest

from command_bridge import fleet, server


class _Turn:
    """Stands in for the turn model: its describe() carries counters that move on every call, as the real one's do."""

    def __init__(self):
        self.calls = 0

    def describe(self):
        return {"installed": True, "available": True, "reason": None, "threshold": 0.5, "calls": self.calls,
                "last_ms": 12.5 + self.calls}


def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    now, mono = time.time(), time.monotonic()
    st.hub.page_seen["p"] = {"from": "127.0.0.1", "ui_sig": "x", "at": now, "agent": "test"}   # his page, open
    st.last_audio_at = mono - 2.0                                                    # audio stopped 2 s ago
    st.vision_grants["procyon"] = {"at": now, "text": "hey procyon, look at my screen"}
    st.camera_grants["procyon"] = {"at": now, "text": "hey procyon, look at this"}
    st.turn = _Turn()
    return st


def _later(seconds):
    """The `time` module with the clock moved on: what the server reads `time.time()` / `time.monotonic()` through."""
    fake = types.SimpleNamespace(**{n: getattr(time, n) for n in dir(time) if not n.startswith("_")})
    fake.time = lambda: time.time() + seconds
    fake.monotonic = lambda: time.monotonic() + seconds
    return fake


def _moved(a, b):
    return sorted(k for k in set(a) | set(b) if k not in server._STATUS_VOLATILE and a.get(k) != b.get(k))


def test_the_clock_moving_on_is_no_news(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    first = st.snapshot()
    monkeypatch.setattr(server, "time", _later(30.0))   # inside the page's 10 min and the grants' 30 min
    then = st.snapshot()
    assert server._status_sig(first) == server._status_sig(then), f"moved with the clock alone: {_moved(first, then)}"


def test_a_counter_moving_is_no_news(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    monkeypatch.setattr(fleet, "HERDR_CALLS", {"since": 1.0, "counts": {"pane read": 1122}})
    first = st.snapshot()
    fleet.HERDR_CALLS["counts"]["pane read"] += 20        # (the live server: 20 in 3 s)
    st.turn.calls += 3
    then = st.snapshot()
    assert server._status_sig(first) == server._status_sig(then), f"moved with a counter alone: {_moved(first, then)}"


def test_news_still_moves_it(monkeypatch, tmp_path):
    """The guard above can't pass by calling everything volatile: a brief waiting for a lane is news."""
    st = _state(monkeypatch, tmp_path)
    first = st.snapshot()
    st.lane_briefs["procyon"] = [{"text": "[from vela] next job"}]
    assert server._status_sig(first) != server._status_sig(st.snapshot())


# EVERY SNAPSHOT FIELD THE CLI ACTS ON, as a literal: read off cli.py (every `live`/`st`/`status`/`snap`
# key it reads that the snapshot has), less the three it reads that move on their own by design (lane_unanswered,
# uptime_s, vision). A literal, not computed from _STATUS_VOLATILE, so making one of these volatile goes red here
# (mizar's Z-Q9 on 1be19ca: `channel_open` called volatile stayed green with only lane_briefs_pending pinned). The
# speech keys and the cursor are the pump's own reasons to push.
NEWS = ("active_session", "ambiguous", "capturing", "channel_open", "clients", "code", "consumed_cursor",
        "default_lane", "guest_lanes", "lane", "lane_alerts_pending", "lane_alerts_urgent", "lane_briefs_pending",
        "lane_holds_turns", "lane_idle_fired", "lane_last_played", "lane_say_failed", "lane_states", "lane_waiting",
        "lane_watch_ids", "lanes", "last_ambiguous", "liaison", "liaisons", "mic_held_by", "muted", "noise_only",
        "reply_held",
        "session_active", "speech_pending", "teams", "voice_engine", "wake", "wake_phrases",
        "user_speaking", "speech_active", "utterance_open", "last_turn_id",
        # (found on 5f5a5bb: seven more the CLI reads were missed by hand. heard_via rides the watch result; the six
        # others are the watch's own registry and the session it is on. front_check, also read, is volatile: its
        # `at` moves every FRONT_CHECK_EVERY_S, and `status` reads it from /status, not the stream.)
        "heard_via", "watching_lanes", "agent_holds_turns", "watch_open", "session", "purpose",
        # NOT READ BY THE CLI, AND NEWS ALL THE SAME: each changes only when something happens (a turn, a clip, a
        # setting, an engine, an error), so a change is worth one push; none moves on its own (the clock test above).
        "agent_state", "asr_final", "asr_model", "asr_stall", "barges", "client_mic", "engines_degraded", "errors", "gpu",
        "gpu_lent_until", "lane_consumed", "lane_held_ids", "lane_read_through", "lane_waiting_split",
        "last_barge_score", "last_end_reason", "last_error", "last_played", "native_clients", "native_route_pick",
        "paths", "pending_turns", "sentence_pause", "server_id", "session_switch", "speech_speed", "tts_backend",
        "turns_logged", "undelivered", "undelivered_ids", "voice_enrolled_samples", "voice_profile",
        "voiceprint_available", "wake_enabled")


def test_every_snapshot_field_is_classified_exactly_once(monkeypatch, tmp_path):
    """News or volatile, never both, never neither: a field added to the snapshot fails here until someone decides
    which it is, rather than defaulting to news and pushing on its own clock (gpu_memory, 553030c)."""
    snap = _state(monkeypatch, tmp_path).snapshot()
    news, volatile = set(NEWS), set(server._STATUS_VOLATILE)
    assert len(news) == len(NEWS), "a field listed twice in NEWS"
    assert not news & volatile, f"both news and volatile: {sorted(news & volatile)}"
    assert sorted(set(snap) - news - volatile) == [], "new snapshot fields: add each to NEWS or _STATUS_VOLATILE"
    assert sorted((news | volatile) - set(snap)) == [], "classified fields the snapshot no longer has"


@pytest.mark.parametrize("key", NEWS)
def test_each_field_a_watch_acts_on_is_news(key, monkeypatch, tmp_path):
    snap = _state(monkeypatch, tmp_path).snapshot()
    assert key in snap, f"the snapshot no longer has {key}: update NEWS"
    changed = {**snap, key: {"changed": key, "was": snap[key]}}
    assert server._status_sig(snap) != server._status_sig(changed), f"{key} changing must wake a watch"
