"""Three clip-queue gaps against his approved clip-queue rules, found by a property search.

Gap C, rule 6 (nothing starts while he is talking): the lane-switch and reconnect flush sent the oldest held clip over
him, where the receipt-driven and turn-end releases already waited. Gap D, rule 5 (an agent's clips reach him in the
order it said them): a clip of the live lane waiting on its hold, unheard, was jumped by the agent's next live reply.
Gap B, rule 3 (no clip plays twice): a receipt that landed after its deadline let the sweep put the clip back, and the
hold sent it again; the page now refuses a clip it played through and answers `already`, which retires the copy.
In process with fake sockets (the server half) and node (the page half); no server, no browser.
"""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from command_bridge import server

SHELL = (Path(__file__).resolve().parents[1] / "command_bridge" / "web" / "shell.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


class _Sock:
    def __init__(self):
        self.headers = []

    async def send_json(self, payload):
        self.headers.append(payload)

    async def send_bytes(self, data):
        pass

    def clips(self):
        return [h["id"] for h in self.headers if h.get("type") == "audio_header"]


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: stamps.append((stage, kw)))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("atlas")
    st.channel_open = True
    st.cues_enabled = False
    st.stamps = stamps
    st.talking_now = False
    monkeypatch.setattr(st, "reply_held", lambda: st.talking_now)
    return st


@pytest.fixture
def sock(state):
    s = _Sock()
    state.clients.add(s)
    return s


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode("utf-8") * 800, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


def _say(state, text, lane="magnus"):
    return asyncio.run(server._speak(state, text, None, lane=lane))


def _receipt(state, sock, cid, **extra):
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": cid, **extra}), sock))


def _unheard_on_hold(state, sock):
    """magnus says one; no receipt; the sweep puts it back on magnus's hold, unheard."""
    _say(state, "the first")
    first = sock.clips()[-1]
    asyncio.run(server._return_overdue(state, now=state.lane_inflight["magnus"][0]["due"] + 1))
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == [first]
    return first


# ---- gap C, rule 6 -------------------------------------------------------------------------------------------------

def test_the_lane_switch_flush_sends_nothing_while_he_talks_and_the_clip_goes_when_his_turn_ends(state, sock):
    first = _unheard_on_hold(state, sock)
    sent = len(sock.clips())
    state.talking_now = True
    assert asyncio.run(server._flush_lane_held(state, "magnus")) == 0
    assert len(sock.clips()) == sent, "rule 6: nothing starts while he is talking"
    assert state.lane_held["magnus"][0].get("chain"), "marked, so it goes when he stops"
    state.talking_now = False
    asyncio.run(server._release_live_hold(state, "turn_end"))
    assert sock.clips()[sent:] == [first]


def test_the_reconnect_flush_sends_nothing_while_he_talks_either(state, sock):
    """Gap C's test drove only the lane-switch flush (`start=True`); the reconnect flush
    (`_flush_undelivered`, `start=False`) had no case while he talks. A fresh clip waits marked, and goes at his
    turn's end."""
    import time
    state.undelivered.append({"header": {"type": "audio_header", "id": "F", "lane": "magnus", "text": "fresh",
                                         "sample_rate": 22050, "bytes": 2},
                              "pcm": b"\x00\x00", "at": time.time(), "lane": "magnus", "session": state.session})
    state.talking_now = True
    asyncio.run(server._flush_undelivered(state))
    assert sock.clips() == [], "rule 6: nothing starts while he is talking"
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == ["F"] and state.lane_held["magnus"][0]["chain"]
    state.talking_now = False
    asyncio.run(server._release_live_hold(state, "turn_end"))
    assert sock.clips() == ["F"]


def test_the_flush_still_sends_when_he_is_quiet(state, sock):
    first = _unheard_on_hold(state, sock)
    assert asyncio.run(server._flush_lane_held(state, "magnus")) == 1
    assert sock.clips()[-1] == first


# ---- gap D, rule 5 -------------------------------------------------------------------------------------------------

def test_the_agents_next_reply_waits_behind_its_unheard_clip(state, sock):
    first = _unheard_on_hold(state, sock)
    sent = len(sock.clips())
    # His turn to magnus is unread, so no live hold may play yet: the ORDER is what is under test. (Talking would not
    # do: a say made while he talks is dropped before it is ever ordered.)
    state.lane_awaiting_read["magnus"] = 5
    out = _say(state, "the second")
    assert out["delivered"] is False and out["reason"] == "behind_unheard"
    held = [c["header"]["text"] for c in state.lane_held["magnus"]]
    assert held == ["the first", "the second"], "rule 5: the newer reply waits behind the older one"
    assert len(sock.clips()) == sent, "and nothing jumped the queue meanwhile"
    state.lane_consumed["magnus"] = 5
    asyncio.run(server._release_live_hold(state, "read"))
    assert sock.clips()[-1] == first, "the older one goes first"
    _receipt(state, sock, first)
    assert state.lane_held.get("magnus") is None or state.lane_held["magnus"] == []
    assert [h["text"] for h in sock.headers if h.get("type") == "audio_header"][-1] == "the second"


def test_a_laneless_reply_waits_behind_its_unheard_clip_too(state, sock):
    """A clip said with no lane is tracked under its owner (the live lane), so the
    sweep puts it back on that lane's hold; `behind` read only the named lane, so the next laneless reply jumped it."""
    first = _unheard_on_hold(state, sock)
    sent = len(sock.clips())
    state.lane_awaiting_read["magnus"] = 5
    out = asyncio.run(server._speak(state, "the second", None, lane=None))
    assert out["delivered"] is False and out["reason"] == "behind_unheard", "rule 5: it must not jump the first"
    assert [c["header"]["text"] for c in state.lane_held["magnus"]] == ["the first", "the second"]
    assert len(sock.clips()) == sent
    state.lane_consumed["magnus"] = 5
    asyncio.run(server._release_live_hold(state, "read"))
    assert sock.clips()[-1] == first, "the older one goes first"


def test_a_new_reply_waits_behind_clips_however_old_that_are_about_to_play(state, sock):
    """He is back and hours-old clips are playing to him: the agent's next reply comes after them, not between."""
    import time
    for n in (1, 2):
        state.undelivered.append({"header": {"type": "audio_header", "id": f"S{n}", "lane": "magnus", "text": f"old {n}",
                                             "sample_rate": 22050, "bytes": 2},
                                  "pcm": b"\x00\x00", "at": time.time() - 10_000 + n, "lane": "magnus",
                                  "session": state.session})
    asyncio.run(server._flush_undelivered(state, orb_on=True))
    out = _say(state, "the news")
    assert out["reason"] == "behind_unheard"
    _receipt(state, sock, "S1")
    _receipt(state, sock, "S2")
    assert sock.clips() == ["S1", "S2", out["id"]]


def test_a_reply_waits_behind_clips_restored_from_an_old_file(state, sock, monkeypatch):
    state.lane_held["magnus"] = [_clip("A", 100.0)]
    server._persist_held(state)
    monkeypatch.setattr(server, "_held_stale_s", lambda: -1.0)
    fresh = _restored_state(state)
    fresh.lanes = state.lanes
    fresh.channel_open = True
    fresh.cues_enabled = False
    fresh.clients.add(sock)
    monkeypatch.setattr(fresh, "reply_held", lambda: False)
    out = asyncio.run(server._speak(fresh, "the news", None, lane="magnus"))
    assert out["reason"] == "behind_unheard"
    assert sock.clips() == ["A"] and [c["header"]["id"] for c in fresh.lane_held["magnus"]] == [out["id"]]


def test_when_nothing_blocks_both_go_now_in_order(state, sock):
    first = _unheard_on_hold(state, sock)
    out = _say(state, "the second")
    assert out["reason"] == "behind_unheard"
    assert sock.clips()[-1] == first, "released at once, oldest first, one at a time"
    _receipt(state, sock, first)
    assert [h["text"] for h in sock.headers if h.get("type") == "audio_header"][-1] == "the second"


def test_a_held_intent_does_not_hold_back_the_reply(state, sock):
    state.lane_held["magnus"] = [{"header": {"type": "audio_header", "id": "i1", "intent": True, "lane": "magnus",
                                             "text": "about to", "sample_rate": 22050, "bytes": 2},
                                  "pcm": b"\x00\x00", "at": 0}]
    out = _say(state, "the result")
    assert out["delivered"] is True and out.get("reason") is None


# ---- gap E, rule 5 (lyra's TLA+ model, f6893f4) --------------------------------------------------------------------

def _clip(cid, at):
    return {"header": {"type": "audio_header", "id": cid, "lane": "magnus", "text": cid, "sample_rate": 22050,
                       "bytes": 2}, "pcm": b"\x00\x00", "at": at}


def test_a_swept_clip_goes_back_in_said_order_not_behind_a_newer_held_one(state, sock):
    """A went out; B, said later, was held (gap D, or he was on another lane); A's receipt never came. The sweep put A
    at the END of the hold, so B played first."""
    a, b = _clip("A", 100.0), _clip("B", 200.0)
    a["sent"], a["due"] = True, 1.0
    state.lane_inflight["magnus"] = [a]
    state.lane_held["magnus"] = [b]
    asyncio.run(server._return_overdue(state, now=2.0))
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == ["A", "B"]


def test_a_disconnected_clip_comes_back_in_said_order_too(state, sock):
    a, b = _clip("A", 100.0), _clip("B", 200.0)
    a["due"] = 1.0
    state.barged_inflight["A"] = {"lane": "magnus", "clip": a, "why": "disconnect"}
    state.lane_held["magnus"] = [b]
    asyncio.run(server._return_overdue(state, now=2.0))
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == ["A", "B"]


# ---- rule 5, a clip its page skipped ---------------------------------------------------------------------------------

def _skipped(state, sock):
    """magnus says two while he is quiet, so both are with the page; it drops the first with no receipt and plays the
    second through. Returns their ids and the first one's deadline."""
    first, second = _say(state, "the first")["id"], _say(state, "the second")["id"]
    assert sock.clips() == [first, second], "the precondition: the second goes out while the first is on the air"
    _receipt(state, sock, second)
    return first, second, state.lane_inflight["magnus"][0]["due"]


def test_a_clip_the_page_skipped_never_plays_after_a_newer_one_he_heard(state, sock):
    first, second, due = _skipped(state, sock)
    asyncio.run(server._return_overdue(state, now=due + 1))
    asyncio.run(server._release_live_hold(state, "turn_end"))
    assert sock.clips() == [first, second], "rule 5: the older clip must not follow the newer one he already heard"
    asyncio.run(server._return_overdue(state, now=due + 9))
    told = [p for p in state.lane_played["magnus"] if p["clip"] == first]
    assert [(p["cut"], p["text"]) for p in told] == [("no_receipt", "the first")], "its agent is told, once, with its text"
    assert "heard_s" not in told[0], "nobody knows how much he heard: a lost receipt looks the same"


def test_a_long_newer_clip_still_playing_when_the_older_ones_deadline_passes_keeps_the_order_too(state, sock):
    """The older one is back on its hold before the newer one's receipt says he heard that."""
    first, second = _say(state, "the first")["id"], _say(state, "the second")["id"]
    asyncio.run(server._return_overdue(state, now=state.lane_inflight["magnus"][0]["due"] + 0.01))
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == [first], "the newer one may never play either"
    _receipt(state, sock, second)
    asyncio.run(server._release_live_hold(state, "turn_end"))
    assert sock.clips() == [first, second]
    assert [p["cut"] for p in state.lane_played["magnus"] if p["clip"] == first] == ["no_receipt"]


def test_a_skipped_clip_whose_page_then_dropped_keeps_the_order_too(state, sock):
    first, second, _due = _skipped(state, sock)
    asyncio.run(server._drop_client(state, sock))
    page = _Sock()
    state.clients.add(page)
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 16000}), page))
    _sweep_past(state, first)
    asyncio.run(server._release_live_hold(state, "turn_end"))
    assert page.clips() == []
    assert [p["cut"] for p in state.lane_played["magnus"] if p["clip"] == first] == ["no_receipt"]


def test_the_queue_goes_on_past_a_skipped_clip(state, sock):
    first, second, due = _skipped(state, sock)
    state.lane_held["magnus"] = [{**_clip("C", 9e12), "chain": True}]
    asyncio.run(server._return_overdue(state, now=due + 1))
    assert sock.clips() == [first, second, "C"]


def test_a_skipped_clip_whose_receipt_was_only_late_is_heard_and_nothing_else(state, sock):
    first, _second, due = _skipped(state, sock)
    asyncio.run(server._return_overdue(state, now=due - 1))
    _receipt(state, sock, first)
    asyncio.run(server._return_overdue(state, now=due + 1))
    assert [p.get("cut") for p in state.lane_played["magnus"]] == [None, None]


def test_a_receipt_that_lands_after_its_agent_was_told_says_he_heard_it(state, sock):
    first, _second, due = _skipped(state, sock)
    asyncio.run(server._return_overdue(state, now=due + 1))
    _receipt(state, sock, first)
    last = state.lane_played["magnus"][-1]
    assert (last["clip"], last["text"], last.get("cut")) == (first, "the first", None)


def test_another_agents_clip_is_no_newer_clip_of_this_one(state, sock):
    """Rule 5 is per agent: he hears AN AGENT'S clips in the order it said them."""
    first = _say(state, "the first")["id"]
    state.lane_inflight["atlas"] = [{**_clip("X", 9e12), "sent": True}]
    _receipt(state, sock, "X")
    asyncio.run(server._return_overdue(state, now=state.lane_inflight["magnus"][0]["due"] + 1))
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == [first]


def test_an_unheard_clip_with_nothing_newer_heard_still_comes_back(state, sock):
    """The second was cut, not heard: the first is still the oldest thing he has not heard, so it waits for him."""
    first, second = _say(state, "the first")["id"], _say(state, "the second")["id"]
    _receipt(state, sock, second, cut="barge_in", heard_s=0.4)
    asyncio.run(server._return_overdue(state, now=state.lane_inflight["magnus"][0]["due"] + 1))
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == [first]


# ---- gap F, rule 2 (a restart loses no unheard clip; lyra 990d8d7) ---------------------------------------------------

def _restored(state):
    fresh = server.TunnelState("t", token=None)
    server._restore_held(fresh)
    return [(lane, c["header"]["id"]) for lane, cs in fresh.lane_held.items() for c in cs]


def test_a_clip_in_flight_survives_a_graceful_restart_in_said_order(state, sock):
    a = _clip("A", 100.0)
    a.update(sent=True, due=1e12)
    a["header"]["streamed"] = True
    state.lane_inflight["magnus"] = [a]
    state.lane_held["magnus"] = [_clip("B", 200.0)]
    server._persist_held(state)
    assert _restored(state) == [("magnus", "A"), ("magnus", "B")]
    assert state.lane_inflight["magnus"] == [a] and [c["header"]["id"] for c in state.lane_held["magnus"]] == ["B"], \
        "copied into the snapshot, not moved: the live state is untouched"


def test_a_restored_in_flight_clip_is_a_whole_one_shot_clip(state, sock):
    a = _clip("A", 100.0)
    a.update(sent=True, pcm=b"\x00" * 10)
    a["header"].update(streamed=True, bytes=None)
    state.lane_inflight["magnus"] = [a]
    server._persist_held(state)
    fresh = server.TunnelState("t", token=None)
    server._restore_held(fresh)
    (c,) = fresh.lane_held["magnus"]
    assert "streamed" not in c["header"] and c["header"]["bytes"] == 10


def _restored_state(state):
    fresh = server.TunnelState("t", token=None)
    server._restore_held(fresh)
    return fresh


def test_a_barged_clip_awaiting_its_receipt_takes_its_cut_fate_at_a_restart(state, sock):
    """Ruling 7: a restart inside the receipt wait must not turn the ruled fate
    "cut, tell the agent" (BARGE_UNHEARD_FATE) into a full replay. Cut with nothing heard, and its agent
    told after the restart."""
    a = _clip("A", 100.0)
    state.barged_inflight["A"] = {"lane": "magnus", "clip": a, "why": "barge"}
    server._persist_held(state)
    fresh = _restored_state(state)
    assert not fresh.lane_held.get("magnus"), "not saved for replay"
    told = [p for p in fresh.lane_played.get("magnus", []) if p["clip"] == "A"]
    assert len(told) == 1 and told[0]["cut"] == "barge_in" and told[0]["heard_s"] == 0.0 and told[0]["text"] == "A"


def test_a_skipped_clip_does_not_come_back_through_a_restart(state, sock):
    first, _second, _due = _skipped(state, sock)
    server._persist_held(state)
    fresh = _restored_state(state)
    assert not fresh.lane_held.get("magnus"), "rule 5: he already heard a newer one"
    told = [p for p in fresh.lane_played["magnus"] if p["clip"] == first]
    assert [(p["cut"], p["text"]) for p in told] == [("no_receipt", "the first")]


def test_a_released_clip_taken_back_before_it_was_sent_survives_a_restart(state, sock):
    """Released from its hold, it waits for the clip lock behind another clip; a barge takes it back, and the server
    restarts before its sender has put it on the hold. On no list meanwhile, and its `say` returned long ago."""
    async def run():
        state.lane_held["magnus"] = [_clip("A", 100.0)]
        async with state._clip_lock:
            flush = asyncio.create_task(server._flush_lane_held(state, "magnus"))
            while not state.lane_inflight.get("magnus"):
                await asyncio.sleep(0)
            await server._return_inflight(state, track="barge")
            assert not state.lane_inflight and not state.lane_held.get("magnus"), "the precondition: on no list"
            server._persist_held(state)
            restored = _restored(state)
        await flush
        return restored
    assert asyncio.run(run()) == [("magnus", "A")]
    assert sock.clips() == ["A"], "and with no restart it plays, once"


def test_a_reply_taken_back_before_it_was_sent_is_not_saved_as_its_say_fails(state, sock):
    """Its agent is still waiting on that `say`, which fails with the restart: saved too, he would hear it twice."""
    async def run():
        async with state._clip_lock:
            say = asyncio.create_task(server._speak(state, "the first", None, lane="magnus"))
            while not state.lane_inflight.get("magnus"):
                await asyncio.sleep(0.001)
            await server._return_inflight(state, track="barge")
            server._persist_held(state)
            restored = _restored(state)
        await say
        return restored
    assert asyncio.run(run()) == []


@pytest.mark.parametrize("why", ["disconnect", "in flight"])
def test_a_clip_never_sent_is_not_told_as_no_receipt(state, why):
    """He heard a newer one, but this one never left: there was no receipt to wait for, so it goes back on its hold."""
    a = {**_clip("A", 100.0), "sent": False, "due": 1.0}
    state.lane_heard_at["magnus"] = 200.0
    if why == "disconnect":
        state.barged_inflight["A"] = {"lane": "magnus", "clip": a, "why": why}
    else:
        state.lane_inflight["magnus"] = [a]
    state.talking_now = True                             # so nothing is released meanwhile
    asyncio.run(server._return_overdue(state, now=2.0))
    assert [c["header"]["id"] for c in state.lane_held["magnus"]] == ["A"]
    assert not state.lane_played.get("magnus")


def test_with_the_return_fate_a_barged_clip_is_saved_for_its_hold(state, sock, monkeypatch):
    monkeypatch.setattr(server.config, "BARGE_UNHEARD_FATE", "return")
    state.barged_inflight["A"] = {"lane": "magnus", "clip": _clip("A", 100.0), "why": "barge"}
    server._persist_held(state)
    assert _restored(state) == [("magnus", "A")]


def test_a_disconnected_clip_awaiting_its_receipt_survives_a_restart(state, sock):
    state.barged_inflight["A"] = {"lane": "magnus", "clip": _clip("A", 100.0), "why": "disconnect"}
    server._persist_held(state)
    assert _restored(state) == [("magnus", "A")]


def test_played_news_its_agent_has_not_taken_survives_a_restart(state, sock):
    state.lane_played["magnus"] = [{"clip": "X", "text": "x", "played_at": 1.0}]
    server._persist_held(state)
    assert [p["clip"] for p in _restored_state(state).lane_played.get("magnus", [])] == ["X"]


def test_a_clip_both_held_and_in_flight_is_saved_once(state, sock):
    a = _clip("A", 100.0)
    state.lane_inflight["magnus"] = [a]
    state.lane_held["magnus"] = [_clip("A", 100.0)]
    server._persist_held(state)
    assert _restored(state) == [("magnus", "A")]


# ---- gap B, rule 3: the server half --------------------------------------------------------------------------------

def test_an_already_receipt_retires_the_copy_sent_again_as_heard_and_tells_the_agent_once(state, sock):
    first = _unheard_on_hold(state, sock)
    _receipt(state, sock, first)                   # the late receipt of the first play retires the held copy
    told = [p for p in state.lane_played.get("magnus", []) if p["clip"] == first]
    assert len(told) == 1
    state.lane_held["magnus"] = [{"header": {"type": "audio_header", "id": first, "lane": "magnus", "text": "the first",
                                             "sample_rate": 22050, "bytes": 2}, "pcm": b"\x00\x00", "at": 0}]
    asyncio.run(server._flush_lane_held(state, "magnus"))       # it went out again before that receipt landed
    assert state.lane_inflight.get("magnus")
    _receipt(state, sock, first, already=True)
    assert not state.lane_inflight.get("magnus") and not state.lane_held.get("magnus"), "heard: retired everywhere"
    assert [p for p in state.lane_played.get("magnus", []) if p["clip"] == first] == told, "told once, not twice"
    played = [kw for stage, kw in state.stamps if stage == "played" and kw.get("clip") == first]
    assert played[-1].get("already") is True and "cut" not in played[-1]


# ---- gap G, rule 5 (lyra's simulation, 36435fe: sim_clip_queue.py --seed 17 and 18) ---------------------------------
# A page that went away mid-clip leaves that clip tracked (`barged_inflight`, why "disconnect") until a receipt or the
# sweep, outside the in-flight list. On reconnect nothing read as on the air, so the chain's next clip, or the agent's
# next live say, played ahead of it. The rule: it counts as on the air until its receipt or the sweep.

def _page_drops_mid_clip(state, sock, *clips):
    """The hold's clips go out one at a time; the page drops on the first, before any receipt, and a new page says hello."""
    state.lane_held["magnus"] = list(clips)
    asyncio.run(server._flush_lane_held(state, "magnus"))
    assert sock.clips() == ["A"]
    asyncio.run(server._drop_client(state, sock))
    page = _Sock()
    state.clients.add(page)
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 16000}), page))
    return page


def test_a_receipt_does_not_send_the_chain_head_past_his_unread_turn(state, sock):
    """He switched lanes while talking, so the flush marked the hold and sent
    nothing (gap C); his turn to that lane is unread. A receipt for any clip, or an overdue return, ran `_release_next`,
    which read only the chain mark and sent a clip older than his unread words (against the rule that a held clip
    waits until the lane has read his turn)."""
    state.lane_held["magnus"] = [_clip("A", 100.0)]
    state.talking_now = True
    assert asyncio.run(server._flush_lane_held(state, "magnus")) == 0
    state.talking_now = False
    state.lane_awaiting_read["magnus"] = 5
    asyncio.run(server._release_next(state, "played"))
    assert sock.clips() == [], "his turn to magnus is unread: A cannot answer it"
    state.lane_consumed["magnus"] = 5
    asyncio.run(server._release_live_hold(state, "read"))
    assert sock.clips() == ["A"], "read: it goes"


def _sweep_past(state, cid):
    asyncio.run(server._return_overdue(state, now=state.barged_inflight[cid]["clip"]["due"] + 1))


def test_the_chain_waits_behind_a_clip_its_page_dropped_and_it_goes_first(state, sock):
    page = _page_drops_mid_clip(state, sock, _clip("A", 100.0), _clip("B", 200.0))
    # Every way the chain is released while A is still tracked: a receipt for any clip, his turn ending, a park.
    asyncio.run(server._release_next(state, "played"))
    asyncio.run(server._release_live_hold(state, "turn_end"))
    assert page.clips() == [], "rule 5: B must not play ahead of A, which nobody heard through"
    _sweep_past(state, "A")
    assert page.clips() == ["A"], "no receipt by its deadline: A back on the hold, and sent first"
    _receipt(state, page, "A")
    assert page.clips() == ["A", "B"]


def test_the_agents_next_say_waits_behind_a_clip_its_page_dropped(state, sock):
    page = _page_drops_mid_clip(state, sock, _clip("A", 100.0))
    out = _say(state, "the next")
    assert out["delivered"] is False and out["reason"] == "behind_unheard", "rule 5: it must not jump A"
    assert page.clips() == []
    _sweep_past(state, "A")
    # Whether the say's own release marked the hold a chain (so A goes at the sweep) or his turn's end releases it,
    # the order is the rule: A first.
    asyncio.run(server._release_live_hold(state, "turn_end"))
    assert page.clips() == ["A"], "the older one goes first"
    _receipt(state, page, "A")
    assert page.clips() == ["A", out["id"]]


def test_a_receipt_for_the_dropped_clip_lets_the_chain_go_on(state, sock):
    """Another device did play it: its receipt retires A, and B follows without waiting for the sweep."""
    page = _page_drops_mid_clip(state, sock, _clip("A", 100.0), _clip("B", 200.0))
    _receipt(state, page, "A")
    assert page.clips() == ["B"]


def test_an_already_receipt_tells_the_agent_when_the_first_play_never_reported(state, sock):
    """The page played it through but its socket was closing, so no receipt; the
    sweep put it back, the hold sent it again, the page refused it as `already`. Heard, and its agent must hear so
    once (rules 1 and 8), with its text."""
    first = _unheard_on_hold(state, sock)
    asyncio.run(server._flush_lane_held(state, "magnus"))
    assert sock.clips()[-1] == first
    _receipt(state, sock, first, already=True)
    told = [p for p in state.lane_played.get("magnus", []) if p["clip"] == first]
    assert len(told) == 1 and told[0]["text"] == "the first"
    assert state.lane_last_played["magnus"]["clip"] == first, "the idle anchor moves too"


def test_an_already_receipt_after_the_agent_took_its_news_tells_it_nothing_new(state, sock):
    """Told on the first play, and its watch has since taken the list: the `already` must not tell it twice."""
    first = _unheard_on_hold(state, sock)
    _receipt(state, sock, first)
    state.lane_played.pop("magnus", None)            # a watch took it
    state.lane_held["magnus"] = [{"header": {"type": "audio_header", "id": first, "lane": "magnus", "text": "the first",
                                             "sample_rate": 22050, "bytes": 2}, "pcm": b"\x00\x00", "at": 0}]
    asyncio.run(server._flush_lane_held(state, "magnus"))
    _receipt(state, sock, first, already=True)
    assert not state.lane_played.get("magnus")


# ---- gap B, rule 3: the page half ------------------------------------------------------------------------------------

def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _page(script):
    js = ("let playing = true, ctx = {}, streamingClip = null, pendingClip = null, halfClipId = null; const sent = [];\n"
          "const diag = { played: [] }; const ws = { readyState: 1, send: (s) => sent.push(JSON.parse(s)) };\n"
          "const WebSocket = { OPEN: 1 }; function applyOrb() {} function ui() {}\n"
          "const heardIds = new Set();\n" + _block(SHELL, "function rememberHeard(") + "\n" +
          _block(SHELL, "function refuseHeard(") + "\n" + _block(SHELL, "function finishClip(") + "\n" +
          script + "\nconsole.log(JSON.stringify({ sent, streaming: streamingClip, pending: pendingClip }));\n")
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@needs_node
def test_the_page_refuses_a_clip_it_played_through_and_says_already():
    r = _page("finishClip({ id: 'c1' }, null, 3, 3); sent.length = 0;\n"
              "const refused = refuseHeard({ type: 'audio_header', id: 'c1', streamed: true });\n"
              "if (!refused) throw new Error('not refused');")
    assert r["sent"] == [{"type": "played", "id": "c1", "already": True}]
    assert r["streaming"]["cut"] == "already", "its pieces are consumed, never played"


@needs_node
def test_a_clip_it_cut_is_not_refused_since_it_comes_back_on_purpose():
    r = _page("finishClip({ id: 'c1' }, 'channel_off', 1, 3); sent.length = 0;\n"
              "if (refuseHeard({ type: 'audio_header', id: 'c1' })) throw new Error('refused a cut clip');")
    assert r["sent"] == [] and r["pending"] is None


@needs_node
def test_a_one_shot_clip_already_heard_has_its_bytes_dropped():
    r = _page("finishClip({ id: 'c2' }, null, 2, 2); sent.length = 0;\n"
              "refuseHeard({ type: 'audio_header', id: 'c2' });")
    assert r["pending"] == {"already": True}


# The real playClip and the real message handler, with the audio and the socket stubbed (the
# three tests above call only finishClip and refuseHeard, so a one-shot play and the dropped bytes were never reached).
_PAGE_STUBS = (
    "let NATIVE = false, playing = false, playAnalyser = null, playingSource = null, cueGateUntil = 0;\n"
    "let pendingClip = null, streamingClip = null; const clipQueue = []; const CUE_GATE_TAIL_MS = 350;\n"
    "const sent = []; const diag = { played: [], cues: [], errors: [] };\n"
    "const ws = { readyState: 1, send: (s) => sent.push(JSON.parse(s)) }; const WebSocket = { OPEN: 1 };\n"
    "function applyOrb() {} function ui() {} async function applySink() {} function drainClips() {}\n"
    "function wakeStream() {} function clipElapsed() { return false; } function clipStallAction() { return 'wait'; }\n"
    "const heardIds = new Set();\n"
    "let ctx = { currentTime: 0, state: 'running', destination: {},\n"
    "  createBuffer: () => ({ duration: 0.01, getChannelData: () => ({ set() {} }) }),\n"
    "  createAnalyser: () => ({ connect() {} }),\n"
    "  createBufferSource: () => { const s = { connect() {}, start() { setTimeout(() => s.onended && s.onended(), 0); } };"
    " return s; } };\n")


def _real_page(script):
    js = (_PAGE_STUBS + _block(SHELL, "function rememberHeard(") + "\n" + _block(SHELL, "function refuseHeard(") + "\n"
          + _block(SHELL, "function finishClip(") + "\n" + _block(SHELL, "async function playClip(") + "\n"
          + _block(SHELL, "function onServerMessage(") + "\n" + script + "\n")
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@needs_node
def test_a_one_shot_clip_played_through_is_refused_when_it_comes_again():
    """Every clip a hold sends again is one-shot: its first play must be remembered (playClip's own rememberHeard),
    or the page plays it twice (rule 3)."""
    r = _real_page("playClip({ type: 'audio_header', id: 'c1', sample_rate: 22050 }, new ArrayBuffer(4)).then(() => {\n"
                   "  const first = sent.slice(); sent.length = 0;\n"
                   "  const refused = refuseHeard({ type: 'audio_header', id: 'c1' });\n"
                   "  console.log(JSON.stringify({ first, refused, sent }));\n"
                   "});")
    assert r["first"] == [{"type": "played", "id": "c1"}]
    assert r["refused"] is True and r["sent"] == [{"type": "played", "id": "c1", "already": True}]


@needs_node
def test_the_bytes_of_a_refused_clip_are_dropped_not_queued():
    """The refused clip's bytes still arrive: the handler must consume and drop them, one-shot and streamed alike."""
    r = _real_page("rememberHeard('c1'); rememberHeard('c2');\n"
                   "refuseHeard({ type: 'audio_header', id: 'c1' });\n"
                   "onServerMessage({ data: new ArrayBuffer(4) });\n"
                   "const oneShot = { queued: clipQueue.length, pending: pendingClip };\n"
                   "refuseHeard({ type: 'audio_header', id: 'c2', streamed: true });\n"
                   "onServerMessage({ data: new ArrayBuffer(4) });\n"
                   "console.log(JSON.stringify({ oneShot, streamedParts: streamingClip.parts.length }));")
    assert r["oneShot"] == {"queued": 0, "pending": None}, "consumed and dropped, never played"
    assert r["streamedParts"] == 0
