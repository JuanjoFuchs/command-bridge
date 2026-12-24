"""After a tailscale drop the phone comes back whole: its clips go to the live socket, an unheard clip never blocks its
lane, and a line he sent again is one turn.

After a tailscale drop his app sat at "disconnected" and no reply reached him. A clip went to the old sockets, 357 s
old, 10 s after the page had reconnected; it was marked unheard and went back on the hold; the next two queued behind
it and, he being muted, nothing released them until the lead retracted all three.

Drives the real `_on_control` and the hold functions with stand-in sockets; no server, no browser, no model.
"""
import asyncio
import json
import time

import pytest

from command_bridge import server, timing


class _Sock:
    def __init__(self):
        self.sent, self.bytes, self.closed = [], [], None

    async def send_json(self, obj):
        self.sent.append(obj)

    async def send_bytes(self, b):
        self.bytes.append(b)

    async def close(self, code=1000, message=b""):
        self.closed = (code, message)

    def of(self, kind):
        return [m for m in self.sent if m.get("type") == kind]


class _Fallback:
    def cancel(self):
        pass


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.muted = False
    st.channel_open = True
    st.liaisons = {}
    st.lanes.current = "magnus"
    return st


@pytest.fixture
def stamps(monkeypatch):
    got = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: got.append({"stage": stage, **f}))
    return got


def _ctl(state, ws, msg):
    asyncio.run(server._on_control(state, json.dumps(msg), ws))  # type: ignore[arg-type]


def _connect(state, instance=None):
    """A socket that connected and said hello, as a page does; `instance` is the page's own id for itself."""
    ws = _Sock()
    state.clients.add(ws)
    state.client_net[ws] = {"path": "front", "front": "tailscale"}
    state.awaiting_hello[ws] = _Fallback()          # the no-hello fallback task handle_ws starts; the hello cancels it
    _ctl(state, ws, {"type": "hello", "sample_rate": 16000, "streams": True, "in_app": True,
                     **({"instance": instance} if instance else {})})
    return ws


# ---- (a) a reconnect replaces its own old socket, and nothing else ---------------------------------------------------

def test_a_reconnecting_page_replaces_its_own_old_socket(state, stamps):
    old = _connect(state, instance="tab-1")
    new = _connect(state, instance="tab-1")
    assert old not in state.clients and old.closed and old.closed[0] == 4000, "the dead one is closed, 'replaced'"
    assert new in state.clients
    assert any(s["stage"] == "client_replaced" for s in stamps)


def test_two_live_tabs_of_one_device_both_stay(state):
    a = _connect(state, instance="tab-1")
    b = _connect(state, instance="tab-2")
    assert a in state.clients and b in state.clients and not a.closed and not b.closed


def test_every_socket_close_is_logged_with_its_code(state, stamps):
    ws = _connect(state, instance="tab-1")
    ws.close_code = 1006
    asyncio.run(server._drop_client(state, ws))
    closed = [s for s in stamps if s["stage"] == "client_closed"]
    assert closed and closed[0]["code"] == 1006 and closed[0]["instance"] == "tab-1"


def test_a_hello_with_no_instance_replaces_nothing(state):
    a = _connect(state)
    b = _connect(state)
    assert a in state.clients and b in state.clients


# ---- (b) an unheard clip never blocks its lane ----------------------------------------------------------------------

def _clip(cid, at, **extra):
    return {"header": {"type": "audio_header", "id": cid, "lane": "magnus", "text": cid}, "pcm": b"\0\0", "at": at,
            **extra}


def test_on_reconnect_a_fresh_unheard_clip_goes_again_even_while_he_is_muted(state, stamps):
    now = time.time()
    state.muted = True
    state.lane_held["magnus"] = [_clip("c5", now - 30, unheard=True), _clip("c6", now - 10)]
    new = _connect(state, instance="tab-1")
    assert list(new.bytes), "clip 5 is sent to the socket that came back"
    sent_ids = [m.get("id") for m in new.of("audio_header") if not m.get("cue")]   # the speaking cue goes first
    assert sent_ids[:1] == ["c5"]
    behind = state.lane_held.get("magnus", [])
    assert [c["header"]["id"] for c in behind] == ["c6"] and behind[0].get("chain"), \
        "the clip held only to stay behind it follows it, not his mute"


def _heard(sock):
    return [m.get("id") for m in sock.of("audio_header") if not m.get("cue")]


@pytest.mark.parametrize("why", ["a barge", "an unread turn"])
def test_a_reconnect_marks_an_unheard_clip_however_old_and_sends_it_only_when_nothing_holds_the_lane(state, why):
    """Mutations: hold an old one back; send it while a barge holds the lane or his words are unread: red."""
    now = time.time()
    state.muted = True                 # the mark is what gets it past his mute
    if why == "a barge":
        state.barge_open, state.barge_open_at = True, time.monotonic()
    else:
        state.lane_awaiting_read["magnus"] = 3
    state.lane_held["magnus"] = [_clip("c5", now - 7200, unheard=True), _clip("c6", now - 10)]
    new = _connect(state, instance="tab-1")
    assert _heard(new) == [] and all(c["chain"] and c["resend"] for c in state.lane_held["magnus"])
    state.barge_open, state.lane_consumed["magnus"] = False, 3
    asyncio.run(server._release_next(state, "test"))
    assert _heard(new) == ["c5"]


@pytest.mark.parametrize("muted", [False, True])
def test_a_clip_sent_before_he_came_back_and_never_receipted_plays_again(state, muted):
    """Alone on the lane, with no chain to join. Mutation: put it back unmarked and it waits for his next turn."""
    ws = _connect(state, instance="tab-1")
    state.lane_inflight["magnus"] = [_clip("c5", time.time() - 60, sent_at=time.time() - 50, due=time.time() + 1)]
    _ctl(state, ws, {"type": "channel", "value": False})
    _ctl(state, ws, {"type": "channel", "value": True})
    state.muted = muted
    asyncio.run(server._return_overdue(state, now=time.time() + 2))
    assert _heard(ws) == ["c5"]


def test_and_one_sent_since_he_came_back_waits_as_any_unheard_clip(state):
    ws = _connect(state, instance="tab-1")
    state.lane_inflight["magnus"] = [_clip("c5", time.time(), sent_at=time.time() + 1, due=time.time() + 1)]
    asyncio.run(server._return_overdue(state, now=time.time() + 2))
    assert _heard(ws) == [] and not state.lane_held["magnus"][0].get("chain")


def test_put_back_ahead_of_a_chain_his_mute_does_not_hold_it_does_not_stop_the_chain(state):
    held = [_clip("c6", 20.0, chain=True, resend=True)]
    server._hold_in_order(held, _clip("c5", 10.0))
    assert [c["header"]["id"] for c in held] == ["c5", "c6"] and held[0]["chain"] and held[0]["resend"]


def test_with_the_orb_off_a_reconnect_plays_nothing_and_turning_it_on_does(state):
    """The orb off is his word that nothing speaks to him. Mutation: drop the orb's check from
    `_connect_flush` and this goes red."""
    state.channel_open = False
    state.lane_held["magnus"] = [_clip("c5", time.time() - 7200, unheard=True)]
    new = _connect(state, instance="tab-1")
    assert _heard(new) == []
    _ctl(state, new, {"type": "channel", "value": True})
    assert _heard(new) == ["c5"]


def test_a_chained_resend_is_not_held_by_mute(state):
    """The receipt chain's next clip: put on the hold after the page is back (its hello's flush would send it first)."""
    state.muted = True
    ws = _connect(state, instance="tab-1")
    state.lane_held["magnus"] = [_clip("c6", time.time() - 5, chain=True, resend=True)]
    ws.sent.clear()
    sent = asyncio.run(server._release_next(state, "played"))
    assert sent == 1


def test_the_receipt_sweep_marks_a_clip_it_puts_back_as_unheard(state):
    now = time.time()
    state.lane_inflight["magnus"] = [{**_clip("c5", now - 40), "due": now - 1, "sent_at": now - 35}]
    asyncio.run(server._return_overdue(state, now))
    assert state.lane_held["magnus"][0].get("unheard") is True


# ---- (d) the page's ping is answered at once and costs nothing ---------------------------------------------------------

def test_a_ping_is_answered_with_a_pong_and_writes_no_log_line(state, stamps):
    ws = _connect(state, instance="tab-1")
    stamps.clear()
    ws.sent.clear()
    _ctl(state, ws, {"type": "ping", "t": 123})
    assert ws.sent == [{"type": "pong", "t": 123}]
    assert stamps == [], "no log line per ping"


# ---- (c) a say that waits says what it waits behind -----------------------------------------------------------------

def test_a_say_held_behind_an_unheard_clip_names_it(state):
    now = time.time()
    state.lane_held["magnus"] = [_clip("c5", now - 200, unheard=True), _clip("c6", now - 100), _clip("c7", now)]
    got = server._held_behind(state, "magnus", "c7", now)
    assert got == {"id": "c5", "unheard": True, "waiting_s": 200.0, "depth": 3}


def test_nothing_ahead_names_nothing(state):
    state.lane_held["magnus"] = [_clip("c7", time.time())]
    assert server._held_behind(state, "magnus", "c7") is None


def test_a_real_say_landing_behind_an_unheard_clip_returns_what_it_waits_behind(state, monkeypatch):
    """The say path itself, TTS stubbed: he is muted on magnus, a clip he never heard sits first on its hold, and the
    agent's next say there comes back naming that clip, that he never heard it, how long it has waited, and how many
    wait. A say that only said "queued" left three replies stuck behind an unheard one with nobody told."""
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None: (b"\0\0" * 64, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    state.cues_enabled = False
    state.lanes.add("magnus")
    state.lanes.current = "magnus"
    state.muted = True
    state.clients.add(_Sock())
    now = time.time()
    state.lane_held["magnus"] = [_clip("c5", now - 200, unheard=True)]
    got = asyncio.run(server._speak(state, "the next reply", None, lane="magnus"))
    assert got["delivered"] is False, got
    hb = got.get("held_behind")
    assert hb is not None, got
    assert (hb["id"], hb["unheard"], hb["depth"]) == ("c5", True, 2), hb
    assert 199 <= hb["waiting_s"] <= 260, hb


# ---- (e) the same send is one turn, whichever socket it comes on ------------------------------------------------------

def _typed(state, ws, text, ref):
    _ctl(state, ws, {"type": "typed", "text": text, "ref": ref, "sent_at": int(time.time() * 1000)})


def _turns(stamps):
    return [s for s in stamps if s["stage"] == "turn_logged"]


def test_a_send_repeated_on_the_new_socket_is_answered_with_the_first_turn(state, stamps, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(server.time, "time", lambda: now[0])
    old = _connect(state, instance="tab-1")
    _typed(state, old, "I am on the phone", "5")
    first = old.of("typed_ack")[0]
    now[0] += 240                                     # four minutes later, after a reconnect
    new = _connect(state, instance="tab-1")
    _typed(state, new, "I am on the phone", "5")
    assert len(_turns(stamps)) == 1
    again = new.of("typed_ack")[0]
    assert again["id"] == first["id"] and again.get("duplicate") is True and again["ref"] == "5"


def test_two_yes_with_their_own_refs_are_two_turns(state, stamps, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(server.time, "time", lambda: now[0])
    ws = _connect(state, instance="tab-1")
    _typed(state, ws, "Yes", "1")
    now[0] += 20
    _typed(state, ws, "Yes", "2")
    assert len(_turns(stamps)) == 2, "two approvals are never folded into one"


def test_the_same_ref_from_another_page_is_its_own_line(state, stamps):
    a = _connect(state, instance="tab-1")
    b = _connect(state, instance="tab-2")
    _typed(state, a, "go", "1")
    _typed(state, b, "go", "1")
    assert len(_turns(stamps)) == 2, "refs count per page: tab 2's first line is not tab 1's"
