"""JJ's clip-queue rules ("These rules make sense"), searched over random histories of the REAL server.

Step 2 of the TLA+ and deterministic-simulation trial: the timing-log
monitor (`clip_monitor`) checks the rules the log can see; this machine checks them where only the server's own
state can tell, and explores the orderings the log only ever shows once.

Hypothesis drives the actual coroutines (`_speak`, the `played` receipt, barge-in's `_return_inflight`, the receipt
sweep) on one event loop. A `say` starts a task and leaves it running, and `tick` lets every task run to its next
`await`, so Hypothesis chooses how a reply in flight interleaves with his receipts and his barge-ins. Time doesn't
pass for real: `asyncio.sleep` yields once and returns, and the sweep is called with a `now` past every deadline.

The fake page plays what it is sent in order, and for each clip it either confirms it, cuts it with a barge (and
confirms the cut), or drops it with no receipt at all, as the Android WebView does with audio it isn't playing.

Rules checked after every step:
  1/7  conservation: every clip said is on the hold, in the undelivered queue, in flight, dropped with a reason, or
       retired by a receipt from the page. Gone with none of those is a clip counted heard without a receipt.
  3    no clip is sent again after he heard it in full.
  5    a lane's clips are first sent in the order they were said.
  6    no clip is sent while he is talking.

FOUR GAPS IT FOUND on the first runs, each first pinned below by a strict xfail with its repro and a test
of what the code did then. A, C, D and F are fixed on main (808edd8): each repro is now a plain test of the rule, and
its twin a regression test of how the fix keeps it (where the clip waits, and what it waits for). The machine still
steps around them (`known_gap`, `known_replay`, `known_overtaken`, and no hold flush while he talks):
  A (rule 7)  a barge-in, or the page's socket dying, counts the clip the server thinks is playing as heard, though
              no receipt ever came for it (both go through `_return_inflight` with keep_playing). The live log shows
              the barge shape twice. The ruling: a barged clip with no
              receipt ends cut and its agent told; a disconnected one waits for him.
  B (rule 3)  a clip he heard whose receipt is late goes back on the hold, unheard; released before the receipt
              lands, the server sends it again. Fixed on the page (it refuses an id it already finished), so the
              server-side test pins the second send rather than xfailing it.
  C (rule 6)  the lane-switch and reconnect flushes don't check whether he is talking; the receipt-driven and
              end-of-turn releases do.
  D (rule 5)  a clip that came back unheard waits on the hold for his turn to end, and the agent's next live reply
              goes out ahead of it.
And one found by reading the restart path, pinned the same way:
  F (rule 2)  a graceful restart saves the hold and the undelivered queue, not the clips in flight.
"""
import asyncio
import json
import os
import time
from typing import Any

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st_
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from command_bridge import config, server

RATE = 24000
_REAL_SLEEP = asyncio.sleep


async def _instant_sleep(delay=0, *a, **k):
    """Every `asyncio.sleep` in the server yields once and returns: the hold loops count their tenths, no clock runs."""
    return await _REAL_SLEEP(0, *a, **k)


def _said(cid: str) -> tuple[int, int]:
    """A clip id is clip-<epoch ms>-<counter>: the order it was said in."""
    _, ms, n = cid.split("-")
    return int(ms), int(n)


class _Page:
    """A page socket: it records what the server sends, so the machine can see each clip go out."""

    def __init__(self):
        self.sent: list = []

    async def send_json(self, obj):
        self.sent.append(("json", obj))

    async def send_bytes(self, b):
        self.sent.append(("bytes", len(b)))

    def clip_sends(self) -> list[str]:
        return [o["id"] for k, o in self.sent
                if k == "json" and o.get("type") == "audio_header" and not o.get("cue") and o.get("id")]


class ClipQueue(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.state = server.TunnelState("props", token=None)
        self.page: Any = _Page()          # stands in for the page's WebSocketResponse
        self.state.clients.add(self.page)
        self.state.channel_open = True
        self.lane = self.state.lanes.current
        self.talking = False
        self.state.reply_held = lambda: self.talking          # he is talking exactly when the machine says so
        self.tasks: list[asyncio.Task] = []
        self.said: list[str] = []                             # ids, in the order their `say` finished composing
        self.results: dict[str, dict] = {}
        self.receipted: set[str] = set()                       # any receipt, full or cut
        self.heard_full: dict[str, int] = {}                   # id -> number of sends seen when its full receipt came
        self.played_upto = 0                                   # how far down the page's sends it has played
        self.sends_while_talking: list[str] = []
        self.known_gap: set[str] = set()
        self.late: list[str] = []                              # clips played through whose receipt is still on its way
        self.sent_when_heard: dict[str, int] = {}
        self.known_replay: set[str] = set()
        self.held_before: set[str] = set()
        self.out_of_order: list = []
        self.known_overtaken: set[str] = set()
        self.swept: set[str] = set()                           # put back on a hold by the receipt sweep
        self.n = 0

    def teardown(self):
        for t in self.tasks:
            t.cancel()
        self.loop.run_until_complete(_REAL_SLEEP(0))
        self.loop.close()

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    def _sent_now(self) -> list[str]:
        return self.page.clip_sends()

    def _collect(self):
        for t in list(self.tasks):
            if t.done():
                self.tasks.remove(t)
                if t.cancelled() or t.exception() is not None:
                    raise (t.exception() or RuntimeError("cancelled"))
                res = t.result()
                if res.get("id"):
                    self.said.append(res["id"])
                    self.results[res["id"]] = res

    # ---- actions --------------------------------------------------------------------------------------------------

    @rule()
    def say(self):
        self.n += 1
        before = len(self._sent_now())
        self.tasks.append(self.loop.create_task(server._speak(self.state, f"reply {self.n}", None, lane=self.lane)))
        self.run(_REAL_SLEEP(0))
        self._note_sends(before)

    @rule(steps=st_.integers(min_value=1, max_value=6))
    def tick(self, steps):
        before = len(self._sent_now())
        for _ in range(steps):
            self.run(_REAL_SLEEP(0))
        self._collect()
        self._note_sends(before)

    @rule(on=st_.booleans())
    def he_talks(self, on):
        self.talking = on

    @precondition(lambda self: self.played_upto < len(self._sent_now()))
    @rule(how=st_.sampled_from(["full", "late", "cut", "dropped"]))
    def page_plays_next(self, how):
        """The page reaches its next queued clip: it plays it through, plays it through with the receipt held up on the
        way (it lands later, `late_receipt_lands`), he cuts it off, or the page drops it silently."""
        cid = self._sent_now()[self.played_upto]
        self.played_upto += 1
        before = len(self._sent_now())
        if how == "late":
            self.late.append(cid)
            self.sent_when_heard[cid] = self._sent_now().count(cid)   # he heard it now; only the receipt lags
            return
        if how == "cut":
            async def barge():                                # what a barge-in does on the server
                playing = self.state.playing_clip
                if playing and playing != cid:                # the server's "playing" is one the page never played
                    self.known_gap.add(playing)
                await server._return_inflight(self.state)
            self.run(barge())
            msg = {"type": "played", "id": cid, "cut": "barge_in", "heard_s": 0.3}
        elif how == "full":
            msg = {"type": "played", "id": cid}
        else:
            msg = None
        if how == "cut":
            self.played_upto = len(self._sent_now())          # a barge empties the page's queue behind the clip
        if msg is not None:
            self.receipted.add(cid)
            played_at = self._sent_now().count(cid)

            async def receipt():
                # COUNTED WHEN THE SERVER READS THE RECEIPT, not before this step: a task already waiting (a say that
                # flushes the hold the moment he stops talking) runs first in the same turn of the loop, and can re-send
                # a copy the receipt sweep put back, while this receipt is still on its way. That is gap B (a receipt
                # landing after a re-send, as late_receipt_lands models), which no server can avoid; a re-send AFTER
                # the server has read a full receipt is still rule 3's failure.
                if how == "full":
                    now = self._sent_now().count(cid)
                    if now > played_at and cid in self.swept:     # only a copy the sweep put back
                        self.known_replay.add(cid)
                        self.heard_full.setdefault(cid, now)
                    else:                                         # any other re-send in this turn is rule 3's
                        self.heard_full.setdefault(cid, played_at)
                await server._on_control(self.state, json.dumps(msg), self.page)
            self.run(receipt())
        self._collect()
        self._note_sends(before)

    @rule()
    def barge_with_no_receipt(self):
        """He talks over the page and the page sends no receipt: it had not started the clip, or had dropped it (the
        shape seen twice in the live log). The server counts the clip it thinks is playing
        as heard; that is the known rule-7 gap, kept out of the invariant and pinned by its own test below."""
        before = len(self._sent_now())

        async def barge():
            playing = self.state.playing_clip                 # read where the server reads it, inside the barge
            if playing:
                self.known_gap.add(playing)
            await server._return_inflight(self.state)
        self.run(barge())
        self.played_upto = len(self._sent_now())              # the page's queue is emptied with it
        self._collect()
        self._note_sends(before)

    @precondition(lambda self: bool(self.late))
    @rule()
    def late_receipt_lands(self):
        """The full receipt of a clip he heard through arrives after all: past its deadline, if the sweep ran first."""
        cid = self.late.pop(0)
        before = len(self._sent_now())
        self.receipted.add(cid)

        async def receipt():
            # (counted when the server reads it, as in `page_plays_next`: a task already waiting runs first in this turn
            # of the loop and can send the clip again while this receipt is still on its way)
            now = self._sent_now().count(cid)
            if now > self.sent_when_heard[cid]:
                self.known_replay.add(cid)                     # gap B: re-sent before this receipt landed
            self.heard_full.setdefault(cid, now)
            await server._on_control(self.state, json.dumps({"type": "played", "id": cid}), self.page)
        self.run(receipt())
        self._collect()
        self._note_sends(before)

    @precondition(lambda self: not self.talking)              # gap C: this flush doesn't check; pinned below
    @rule()
    def hold_released(self):
        """His lane's raised hand is answered (he switches back, or taps it): the hold flushes, one clip at a time."""
        before = len(self._sent_now())
        self.run(server._flush_lane_held(self.state, self.lane))
        self._collect()
        self._note_sends(before)

    @rule()
    def receipt_sweep(self):
        before = len(self._sent_now())
        self.swept.update(self.run(server._return_overdue(self.state, now=time.time() + 3600)) or [])
        self._collect()
        self._note_sends(before)

    def _note_sends(self, before: int):
        new = self._sent_now()[before:]
        if self.talking:
            self.sends_while_talking += new
        # Rule 5 on every send, replays too: nothing goes out while a clip said before it waits unheard on the hold
        # (it was there before this step and is still there after it).
        held_now = self._held_ids()
        sends = self._sent_now()
        for i, cid in enumerate(new):
            older = [h for h in self.held_before if h in held_now and _said(h) < _said(cid)]
            if older and cid not in sends[:before + i]:
                self.known_overtaken |= set(older)            # gap D: a fresh live reply ahead of an unheard one
            elif [h for h in older if h not in self.known_overtaken]:
                # A replay jumped the queue. Once gap D has let a newer clip out ahead of an older one, a barge puts
                # the newer one back in front of it, so a clip gap D overtook is not judged again here.
                self.out_of_order.append((cid, older))
        self.held_before = held_now

    def _held_ids(self) -> set[str]:
        return {str((c.get("header") or {}).get("id")) for c in self.state.lane_held.get(self.lane, [])}

    # ---- the rules --------------------------------------------------------------------------------------------------

    def _stored(self) -> set[str]:
        ids = set()
        for clips in list(self.state.lane_held.values()) + list(self.state.lane_inflight.values()) + [self.state.undelivered]:
            ids |= {str((c.get("header") or {}).get("id")) for c in clips}
        return ids

    def _told_no_receipt(self) -> set[str]:
        return {r["clip"] for told in self.state.lane_played.values() for r in told if r.get("cut") == "no_receipt"}

    @invariant()
    def rule_7_heard_only_on_a_receipt(self):
        if self.tasks:
            return                       # a reply still composing may be anywhere; judge it once its say returns
        stored = self._stored()
        for cid in self.said:
            res = self.results[cid]
            if res.get("queued") is False or cid in self.known_gap:      # dropped with its reason reported
                continue
            if cid in self._told_no_receipt():
                continue                 # he heard a newer one first: not played late, and its agent told (_no_receipt)
            assert cid in stored or cid in self.receipted, (
                f"rule 7: {cid} left every store with no receipt from the page: counted heard without being heard")

    @invariant()
    def rule_3_never_sent_again_after_a_full_receipt(self):
        sends = self._sent_now()
        for cid, count_then in self.heard_full.items():
            assert sends.count(cid) <= count_then, f"rule 3: {cid} was sent again after he heard it in full"

    @invariant()
    def rule_5_first_sends_in_the_order_said(self):
        first = []
        for cid in self._sent_now():
            if cid not in first:
                first.append(cid)
        said_order = sorted(first, key=_said)
        assert first == said_order, f"rule 5: sent {first}, said {said_order}"
        assert not self.out_of_order, f"rule 5: sent while an older clip waited on the hold: {self.out_of_order}"

    @invariant()
    def rule_6_nothing_starts_while_he_talks(self):
        assert not self.sends_while_talking, f"rule 6: sent while he was talking: {self.sends_while_talking}"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(server.timing, "stamp", lambda *a, **k: None)
    monkeypatch.setattr(server.tts, "synthesize", lambda text, **k: (b"\x00\x01" * 2400, RATE))
    monkeypatch.setattr(config, "tts_stream", lambda: False)
    monkeypatch.setattr(config, "SPEAK_GRACE_S", 0.0)
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)

    class _Gate:                         # synthesis inline on the loop: no executor thread, so every run replays
        async def run(self, priority, fn):
            return fn()
    monkeypatch.setattr(server, "_SYNTH_GATE", _Gate())


EXAMPLES = int(os.environ.get("CLIP_QUEUE_EXAMPLES", "60"))
"""60 histories keep this in the fast tier. That depth misses rarer shapes: a release that ignored his talking (rule 6)
was caught at 400 and not at 60. Before a change to the clip queue, run it deep, at low priority:
`CLIP_QUEUE_EXAMPLES=400 python -m pytest tests/test_props_clip_queue.py` (about 2.5 minutes)."""

ClipQueue.TestCase.settings = settings(max_examples=EXAMPLES, stateful_step_count=30, deadline=None,
                                       suppress_health_check=[HealthCheck.function_scoped_fixture])
test_clip_queue_rules = ClipQueue.TestCase


# ---- the gaps, each as the machine shrank it, and each fix's own path -----------------------------------------------

class _Rig:
    """One server, one page, his lane live: the machine's world without the search."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.state = server.TunnelState("gap", token=None)
        self.page: Any = _Page()          # stands in for the page's WebSocketResponse
        self.state.clients.add(self.page)
        self.state.channel_open = True
        self.talking = False
        self.state.reply_held = lambda: self.talking

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    def say(self) -> str:
        return self.run(server._speak(self.state, "a reply", None, lane=self.state.lanes.current))["id"]

    def stored(self, cid: str) -> bool:
        clips = [c for cs in list(self.state.lane_held.values()) + list(self.state.lane_inflight.values())
                 for c in cs] + self.state.undelivered
        return any((c.get("header") or {}).get("id") == cid for c in clips)

    def sweep(self):
        self.run(server._return_overdue(self.state, now=time.time() + 3600))

    def receipt(self, cid: str):
        self.run(server._on_control(self.state, json.dumps({"type": "played", "id": cid}), self.page))

    def close(self):
        self.loop.close()


def _tracked_or_told(state, cid: str) -> bool:
    """The clip is still somewhere the server can deliver it, or its lane has a record of what became of it."""
    places = (state.lane_held, state.lane_inflight, state.undelivered, getattr(state, "barged_inflight", None),
              getattr(state, "lane_played", None), getattr(state, "lane_expired", None))
    return any(cid in repr(p) for p in places if p)


# Gap A has two shapes, split apart: the first repro here called `_return_inflight` with
# its defaults, which is the page-disconnect path, not the barge.

def _gap_a_disconnect():
    """say; it goes out; the page's socket dies before any receipt (`_drop_client`)."""
    rig = _Rig()
    cid = rig.say()
    assert rig.page.clip_sends() == [cid]
    rig.run(server._drop_client(rig.state, rig.page))
    return rig, cid


def test_gap_a_a_clip_unconfirmed_when_the_page_drops_waits_for_him():
    rig, cid = _gap_a_disconnect()
    # It waits in barged_inflight for a receipt from another device until its deadline, and only then goes back on its
    # hold (procyon: "needs a sweep before stored()").
    rig.sweep()
    assert rig.stored(cid), "rule 7: no receipt came, so it waits, unheard, until he is back"


def test_gap_a_fixed_a_disconnect_tracks_the_clip_then_holds_it_once():
    """The fix's own path: kept as a disconnect's clip, off the air, until its deadline; then on its hold, once."""
    rig, cid = _gap_a_disconnect()
    assert rig.state.barged_inflight[cid]["why"] == "disconnect"
    assert not any(cid == (c.get("header") or {}).get("id") for cs in rig.state.lane_inflight.values() for c in cs), (
        "tracked apart from what is on the air")
    rig.sweep()
    assert cid not in rig.state.barged_inflight
    held = [(c.get("header") or {}).get("id") for cs in rig.state.lane_held.values() for c in cs]
    assert held.count(cid) == 1


def _gap_a_barge(monkeypatch):
    """say; it goes out; he barges in on it (`_maybe_barge`, his voice confirmed) and the page sends no receipt."""
    import numpy as np
    rig = _Rig()
    cid = rig.say()

    class _Embedder:
        available = True

        def embed(self, samples):
            return [1.0]

    monkeypatch.setattr(config, "barge_in_enabled", lambda: True)
    monkeypatch.setattr(config, "barge_in_threshold", lambda: 0.1)
    monkeypatch.setattr(server.voiceprint, "match", lambda emb, path=None: ("jj", 1.0))
    rig.state.embedder = _Embedder()
    rig.state.user_speaking = True
    need = int(config.TARGET_SR * config.BARGE_IN_MIN_MS / 1000)
    rig.run(server._maybe_barge(rig.state, np.zeros(need, dtype=np.float32)))
    assert rig.state.barges == 1, "the barge fired"
    return rig, cid


def test_gap_a_a_barged_clip_with_no_receipt_is_tracked_or_its_agent_told(monkeypatch):
    rig, cid = _gap_a_barge(monkeypatch)
    rig.sweep()
    assert _tracked_or_told(rig.state, cid), "rule 7: not counted heard without a receipt; its agent hears its fate"


def test_gap_a_fixed_a_barged_clip_with_no_receipt_ends_cut_and_its_agent_is_told(monkeypatch):
    """The fix's own path (the ruling: a barged clip with no receipt ends cut, heard nothing, its agent told): tracked
    as a barge's clip until its deadline, then a cut record in its lane's played news, never back on a hold."""
    monkeypatch.setattr(config, "BARGE_UNHEARD_FATE", "cut")
    rig, cid = _gap_a_barge(monkeypatch)
    assert rig.state.barged_inflight[cid]["why"] == "barge"
    rig.sweep()
    assert cid not in rig.state.barged_inflight and not rig.stored(cid), "cut, so not replayed"
    told = [r for rs in rig.state.lane_played.values() for r in rs if r.get("clip") == cid]
    assert len(told) == 1 and told[0]["cut"] == "barge_in" and told[0]["heard_s"] == 0.0


def _gap_b():
    """say; he hears it through but its receipt is late; the sweep returns it; the hold is released; the receipt lands."""
    rig = _Rig()
    cid = rig.say()
    rig.sweep()
    rig.run(server._flush_lane_held(rig.state, rig.state.lanes.current))
    rig.receipt(cid)
    return rig, cid


def test_gap_b_a_late_receipt_means_the_server_sends_it_twice():
    """Gap B (rule 3) is fixed on the page, not here: the server can't know at the second
    send that he heard the first, so the page refuses an id it already finished and answers `played` already. This
    pins the server's half, the second send, which rule 3 now relies on the page to absorb; the model checks the
    whole with FixB (tla/ClipQueue.tla)."""
    rig, cid = _gap_b()
    assert rig.page.clip_sends().count(cid) == 2
    assert not rig.stored(cid), "the late receipt then retires the replay"


def test_a_full_receipt_racing_the_flush_after_a_sweep_is_gap_b_not_a_resend():
    """The suite's falsifying history: say; the sweep puts it back unheard; he talks and a second clip waits; he stops,
    and the page plays the first copy through. The waiting say flushes the hold (the returned copy, then its own) in
    the same turn of the loop, just before the server reads the receipt: a re-send before the receipt landed, gap B,
    which the page absorbs. The model counted the receipt from before the step and read it as rule 3."""
    m = ClipQueue()
    try:
        m.say()
        m.receipt_sweep()
        m.he_talks(on=True)
        m.say()
        m.he_talks(on=False)
        cid = m._sent_now()[0]
        m.page_plays_next(how="full")
        m.rule_3_never_sent_again_after_a_full_receipt()
        if m._sent_now().count(cid) > 1:
            assert cid in m.known_replay, "a re-send before the receipt was read is the known gap B"
    finally:
        m.teardown()


def test_a_resend_in_the_same_turn_that_the_sweep_did_not_cause_is_still_rule_3():
    """The gap is narrow: only a copy the receipt sweep put back may race the receipt. A clip sent again in that same
    turn of the loop for any other reason (a stand-in for a server fault here) is still a send after a full receipt."""
    m = ClipQueue()
    try:
        m.say()
        m.tick(steps=3)
        cid = m._sent_now()[0]

        async def wrong_resend():
            m.page.sent.append(("json", {"type": "audio_header", "id": cid}))
        m.loop.create_task(wrong_resend())             # ready before the receipt's step runs
        m.page_plays_next(how="full")
        with pytest.raises(AssertionError, match="rule 3"):
            m.rule_3_never_sent_again_after_a_full_receipt()
        assert cid not in m.known_replay
    finally:
        m.teardown()


@pytest.mark.parametrize("told", [True, False])
def test_a_clip_overtaken_with_its_receipt_late_is_let_go_only_if_its_agent_is_told(monkeypatch, told):
    """A history the search found: two replies; the sweep runs; the first plays, its receipt late; the second's lands.
    The first is not played after the second, and its agent is told `no_receipt`. Untold, it is still rule 7's failure."""
    if not told:
        monkeypatch.setattr(server, "_no_receipt", lambda *a: None)
    m = ClipQueue()
    try:
        m.say()
        m.say()
        m.receipt_sweep()
        m.page_plays_next(how="late")
        m.page_plays_next(how="full")
        assert m._sent_now()[0] not in m._stored(), "precondition: the server let the first go"
        if told:
            m.rule_7_heard_only_on_a_receipt()
        else:
            with pytest.raises(AssertionError, match="rule 7"):
                m.rule_7_heard_only_on_a_receipt()
    finally:
        m.teardown()


def _gap_c():
    """say; it goes out unreceipted; he starts talking; the sweep returns it; he switches back to the lane."""
    rig = _Rig()
    cid = rig.say()
    rig.talking = True
    rig.sweep()
    sent_before = len(rig.page.clip_sends())
    rig.run(server._flush_lane_held(rig.state, rig.state.lanes.current))
    return rig, cid, rig.page.clip_sends()[sent_before:]


def test_gap_c_a_lane_switch_flush_waits_while_he_talks():
    _, _, sent = _gap_c()
    assert sent == [], "rule 6: nothing starts while he is talking"


def test_gap_c_fixed_the_flushed_clip_waits_marked_on_its_hold():
    """The fix's own path: the switch marks the hold to play (`chain`) and sends nothing while he talks, so the clip is
    still on its hold, marked, for his turn's end to release."""
    rig, cid, _ = _gap_c()
    held = rig.state.lane_held.get(rig.state.lanes.current, [])
    assert [(c.get("header") or {}).get("id") for c in held] == [cid]
    assert held[0].get("chain") is True


def _gap_d():
    """say; the page never confirms it; the sweep returns it unheard; the agent says the next thing."""
    rig = _Rig()
    first = rig.say()
    rig.sweep()
    second = rig.say()
    return rig, first, second


def test_gap_d_an_unheard_clip_plays_before_the_agents_next_reply():
    rig, first, second = _gap_d()
    held = {str((c.get("header") or {}).get("id")) for c in rig.state.lane_held.get(rig.state.lanes.current, [])}
    assert not (second in rig.page.clip_sends() and first in held), (
        "rule 5: the newer reply went out while the older one still waited, unheard, on the hold")


def test_gap_d_fixed_the_next_reply_waits_behind_the_older_one():
    """The fix's own path: the agent's next reply goes on the hold behind the unheard one, and the say releases that
    hold by the live-hold rules, so the older clip is sent again first and the newer one waits for its receipt."""
    rig, first, second = _gap_d()
    held = [str((c.get("header") or {}).get("id")) for c in rig.state.lane_held.get(rig.state.lanes.current, [])]
    assert rig.page.clip_sends() == [first, first], "the older clip again, never the newer one ahead of it"
    assert held == [second], "the newer reply waits on the hold"


def _gap_f(tmp_path):
    """say; it goes out; before its receipt is due, a graceful restart persists and the next server restores."""
    rig = _Rig()
    cid = rig.say()
    server._persist_held(rig.state)                  # what handle_shutdown's restart does just before the kill
    fresh = server.TunnelState("gap", token=None)
    server._restore_held(fresh)                      # the next server's startup
    clips = [c for cs in list(fresh.lane_held.values()) for c in cs] + fresh.undelivered
    return cid, {str((c.get("header") or {}).get("id")) for c in clips}


def test_gap_f_a_clip_in_flight_survives_a_graceful_restart(tmp_path):
    cid, restored = _gap_f(tmp_path)
    assert cid in restored, "rule 2: a restart loses no unheard clip"


def test_gap_f_fixed_the_clip_in_flight_comes_back_on_its_hold_once(tmp_path):
    """The fix's own path: the restart saves a copy of the clip in flight on its lane's hold, so the next server has it
    there once, unheard, and not on the air."""
    rig = _Rig()
    cid = rig.say()
    server._persist_held(rig.state)
    fresh = server.TunnelState("gap", token=None)
    server._restore_held(fresh)
    on_holds = [(c.get("header") or {}).get("id") for cs in fresh.lane_held.values() for c in cs]
    assert on_holds.count(cid) == 1
    assert not any(cid == (c.get("header") or {}).get("id") for cs in fresh.lane_inflight.values() for c in cs)
