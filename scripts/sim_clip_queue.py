"""Deterministic simulation of the clip queue: the REAL server code, a virtual clock, a seeded world, JJ's rules checked.

    python scripts/sim_clip_queue.py --seeds 50                # a report per rule, with the first seed that broke it
    python scripts/sim_clip_queue.py --seed 17 --trace         # replay one seed and print its timeline
    python scripts/sim_clip_queue.py --seeds 50 --fixed-page   # the page refuses an id it already played (gap B's fix)

Step 4 of the TLA+ and deterministic-simulation trial. Step 2's
state machine froze time and chose interleavings; this one runs real deadlines on a virtual clock (`_mark_due`,
the receipt sweep every RECEIPT_SWEEP_S, RECEIPT_MARGIN_S) and adds what step 2 left out: graceful restarts
(`_persist_held` then `_restore_held` into a new TunnelState), page reconnects with their hello flush, two lanes
and switches between them, late, lost and duplicated receipts, and real barge-ins through `_maybe_barge`.

The world, per seed: the agent on each lane says clips at random; he talks in bursts, and barges in on a clip about
a third of the time he starts talking over one; the page plays its queue in order at each clip's length and then
confirms it, confirms it late, drops it with no receipt, or confirms it twice. Every send, play and receipt is
logged. At the end he goes quiet, visits each lane, and the server gets time to release and sweep everything, so a
clip still unresolved then was lost, not just waiting.

Rules checked (JJ's): 1/2/7 every clip said ends heard through, cut with a receipt, or dropped with
a reason (`queued: false`); 3 no clip plays through twice; 5 each lane's clips play through in the order said;
6 nothing is sent while he talks. Same seed, same timeline: the run checks that by hashing the log twice.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import hashlib
import itertools
import json
import os
import random
import sys
import tempfile
import time as real_time
from typing import Any

# CB_SIM_REPO runs the simulation against another checkout's server code (a fix branch's worktree) with this script.
sys.path.insert(0, os.environ.get("CB_SIM_REPO") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

from command_bridge import config, server  # noqa: E402

RATE = 24000
_REAL_SLEEP = asyncio.sleep


class VClock:
    """Virtual time: wall seconds since a fixed epoch, and a monotonic twin. Only the simulation moves it."""

    def __init__(self):
        self.t = 1_800_000_000.0

    def time(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t - 1_700_000_000.0


class _VTime:
    """Stands in for the `time` module inside the server: virtual time(), monotonic(); everything else real."""

    def __init__(self, clock: VClock):
        self._c = clock

    def time(self):
        return self._c.time()

    def monotonic(self):
        return self._c.monotonic()

    def __getattr__(self, name):
        return getattr(real_time, name)


class Page:
    """A page socket that plays its queue at each clip's length and answers as the seed decides."""

    def __init__(self, sim: Sim, name: str):
        self.sim, self.name = sim, name
        self.queue: list[dict] = []          # headers sent, not yet finished
        self.playing: dict | None = None
        self.ends_at = 0.0
        self.alive = True

    async def send_json(self, obj):
        if not self.alive:
            raise ConnectionResetError("closed")
        t = obj.get("type")
        if t == "audio_header" and not obj.get("cue") and obj.get("id"):
            secs = (obj.get("bytes") or 0) / 2 / (obj.get("sample_rate") or RATE)
            self.sim.log("sent", obj["id"], lane=obj.get("lane"), talking=self.sim.talking)
            if self.sim.talking:
                self.sim.broke("6", obj["id"], "sent while he was talking")
            self.queue.append({"id": obj["id"], "secs": secs, "lane": obj.get("lane")})
            self.sim.maybe_start(self)
        elif t == "stop_playback":
            cut = self.playing
            self.queue.clear()
            self.playing = None
            if cut:
                self.sim.log("cut", cut["id"])
                self.sim.later(0.05, self.sim.receipt, self, cut["id"], True)

    async def send_bytes(self, b):
        if not self.alive:
            raise ConnectionResetError("closed")


class Sim:
    def __init__(self, seed: int, fixed_page: bool = False, minutes: float = 6.0):
        self.rng = random.Random(seed)
        self.seed, self.fixed_page = seed, fixed_page
        self.clock = VClock()
        self.loop = asyncio.new_event_loop()
        self.events: list[tuple[float, int, Any, tuple]] = []
        self.n = 0
        self.talking = False
        self.lines: list[str] = []
        self.violations: list[tuple[str, str, str]] = []
        self.said: dict[str, dict] = {}       # id -> {lane, dropped}
        self.full: collections.Counter = collections.Counter()
        self.cut: set[str] = set()
        self.played_order: dict[str, list[str]] = collections.defaultdict(list)
        self.finished_ids: set[str] = set()
        self.end = self.clock.t + minutes * 60
        self.state = self._new_state()
        self.page = self._connect()

    # ---- plumbing ------------------------------------------------------------------------------------------------

    def log(self, what: str, cid: str = "", **kw):
        extra = " ".join(f"{k}={v}" for k, v in kw.items())
        self.lines.append(f"{self.clock.t - 1_800_000_000.0:8.2f} {what:<10} {cid} {extra}".rstrip())

    def broke(self, rule: str, cid: str, why: str):
        self.violations.append((rule, cid, why))
        self.log("BROKE", cid, rule=rule, why=why.replace(" ", "_"))

    def later(self, dt: float, fn, *args):
        self.n += 1
        self.events.append((self.clock.t + dt, self.n, fn, args))

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    def settle(self):
        for _ in range(8):
            self.run(_REAL_SLEEP(0))

    def _new_state(self):
        st = server.TunnelState("sim", token=None)
        if "other" not in st.lanes.names:
            st.lanes.add("other")
        st.reply_held = lambda: self.talking
        return st

    def _connect(self) -> Page:
        p = Page(self, f"page{self.n}")
        self.state.clients.add(p)
        self.state.channel_open = True
        ws: Any = p                                        # stands in for the page's WebSocketResponse
        self.run(server._on_control(self.state, json.dumps({"type": "hello", "sample_rate": 16000}), ws))
        self.settle()
        return p

    # ---- the world -----------------------------------------------------------------------------------------------

    def maybe_start(self, page: Page):
        if page.playing is None and page.queue and page.alive:
            page.playing = page.queue.pop(0)
            page.ends_at = self.clock.t + page.playing["secs"]
            self.later(page.playing["secs"], self.finish, page, page.playing)

    def finish(self, page: Page, clip: dict):
        if page.playing is not clip or not page.alive:
            return                                         # cut, or the page went away
        page.playing = None
        cid = clip["id"]
        if self.fixed_page and cid in self.finished_ids:
            self.log("refused", cid)                       # gap B's page fix: answers played, plays nothing
            self.later(0.05, self.receipt, page, cid, False)
        else:
            roll = self.rng.random()
            self.full[cid] += 1
            self.played_order[clip.get("lane") or "?"].append(cid)
            self.finished_ids.add(cid)                     # the browser tab's memory: it outlives a socket
            self.log("played", cid)
            if self.full[cid] > 1:
                self.broke("3", cid, "played through twice")
            if roll < 0.80:
                self.later(0.05, self.receipt, page, cid, False)
            elif roll < 0.88:
                self.later(self.rng.uniform(9, 20), self.receipt, page, cid, False)   # past the margin
            elif roll < 0.94:
                self.later(0.05, self.receipt, page, cid, False)
                self.later(0.3, self.receipt, page, cid, False)                         # twice
            else:
                self.log("no-receipt", cid)
        self.maybe_start(page)

    def receipt(self, page: Page, cid: str, cut: bool):
        if not page.alive:
            return
        if cut:
            self.cut.add(cid)
        msg = {"type": "played", "id": cid, **({"cut": "barge_in", "heard_s": 0.3} if cut else {})}
        self.log("receipt", cid, cut=cut)
        ws: Any = page
        self.run(server._on_control(self.state, json.dumps(msg), ws))

    def say(self, lane: str):
        task = self.loop.create_task(server._speak(self.state, f"line {self.n}", None, lane=lane))

        def done(t):
            if t.cancelled() or t.exception():
                return
            res = t.result()
            if res.get("id"):
                self.said[res["id"]] = {"lane": lane, "dropped": res.get("queued") is False}
                self.log("said", res["id"], lane=lane, dropped=res.get("queued") is False)
        task.add_done_callback(done)

    def talk(self, on: bool):
        self.talking = on
        self.state.user_speaking = on
        self.log("talks" if on else "quiet")
        if on and self.page.playing and self.rng.random() < 0.35:
            self.barge()
        if not on:
            self.state.barge_open = False
            self.run(server._release_live_hold(self.state, "turn_end"))

    def barge(self):
        need = int(config.TARGET_SR * config.BARGE_IN_MIN_MS / 1000)
        self.log("barge")
        self.run(server._maybe_barge(self.state, np.zeros(need, dtype=np.float32)))

    def switch(self):
        lane = self.rng.choice(list(self.state.lanes.names))
        self.log("switch", lane=lane)
        self.run(server._set_lane(self.state, lane, why="tap"))

    def reconnect(self):
        self.log("reconnect")
        self.page.alive = False
        self.run(server._drop_client(self.state, self.page))
        self.page = self._connect()

    def restart(self):
        self.log("RESTART")
        server._persist_held(self.state)
        self.page.alive = False
        self.state = self._new_state()
        server._restore_held(self.state)
        self.page = self._connect()

    def sweep(self):
        self.run(server._return_overdue(self.state, now=self.clock.t))

    # ---- the run -------------------------------------------------------------------------------------------------

    def schedule_world(self):
        t = 0.0
        while t < self.end - self.clock.t:
            t += self.rng.expovariate(1 / 9)
            lane = self.rng.choice(list(self.state.lanes.names))
            self.events.append((self.clock.t + t, self._tick(), self.say, (lane,)))
        t = 0.0
        while t < self.end - self.clock.t:
            t += self.rng.expovariate(1 / 15)
            dur = self.rng.uniform(0.8, 6)
            self.events.append((self.clock.t + t, self._tick(), self.talk, (True,)))
            self.events.append((self.clock.t + t + dur, self._tick(), self.talk, (False,)))
            t += dur
        for fn, mean in ((self.switch, 45), (self.reconnect, 120), (self.restart, 150)):
            t = 0.0
            while True:
                t += self.rng.expovariate(1 / mean)
                if t >= self.end - self.clock.t:
                    break
                self.events.append((self.clock.t + t, self._tick(), fn, ()))
        t = 0.0
        while t < self.end - self.clock.t + 120:
            t += config.RECEIPT_SWEEP_S
            self.events.append((self.clock.t + t, self._tick(), self.sweep, ()))

    def _tick(self) -> int:
        self.n += 1
        return self.n

    def go(self) -> Sim:
        self.schedule_world()
        while self.events:
            self.events.sort(key=lambda e: (e[0], e[1]))
            at, _, fn, args = self.events.pop(0)
            if fn in (self.talk,) and at > self.end:
                continue
            self.clock.t = max(self.clock.t, at)
            fn(*args)
            self.settle()
        self.wind_down()
        return self

    def wind_down(self):
        """He is quiet and visits each lane; the server gets two minutes to release and sweep everything."""
        self.talking = False
        self.state.user_speaking = False
        self.state.barge_open = False
        self.log("wind-down")
        for lane in list(self.state.lanes.names) * 3:
            self.run(server._set_lane(self.state, lane, why="tap"))
            self.settle()
            for _ in range(60):
                self.clock.t += 1.0
                if int(self.clock.t) % int(config.RECEIPT_SWEEP_S) == 0:
                    self.sweep()
                for e in sorted(self.events, key=lambda e: (e[0], e[1])):
                    if e[0] <= self.clock.t:
                        self.events.remove(e)
                        e[2](*e[3])
                self.run(server._release_live_hold(self.state, "turn_end"))
                self.settle()
        self.judge()

    def judge(self):
        for cid, info in self.said.items():
            if info["dropped"]:
                continue
            if self.full[cid] == 0 and cid not in self.cut:
                where = "still held" if any(cid in repr(v) for v in (self.state.lane_held, self.state.undelivered)) \
                    else "gone"
                self.broke("1", cid, f"never heard, never cut, never reported dropped ({where})")
        for lane, ids in self.played_order.items():
            firsts = list(dict.fromkeys(ids))
            if firsts != sorted(firsts, key=lambda c: tuple(int(x) for x in c.split("-")[1:])):
                self.broke("5", lane, "played through out of the order said")

    def digest(self) -> str:
        return hashlib.sha256("\n".join(self.lines).encode()).hexdigest()[:16]


def _patch(sim_clock: VClock, rng: random.Random) -> list[tuple[Any, str, Any]]:
    """Point the server at the simulated world. Returns what it replaced, so `one` can put every piece back: the
    simulation runs inside pytest too, and a leaked `asyncio.sleep` or clock would break every test after it."""
    class _Gate:
        async def run(self, priority, fn):
            return fn()

    class _Embedder:
        available = True

        def embed(self, samples):
            return [1.0]

    async def _instant(delay=0, *a, **k):
        return await _REAL_SLEEP(0)                       # the hold loops count tenths; no wall time passes

    orig_init = server.TunnelState.__init__

    def init(self, *a, **k):
        orig_init(self, *a, **k)
        self.embedder = _Embedder()

    swaps = [
        (server, "_CLIP_SEQ", itertools.count(1)),       # clip ids carry it: a run must not inherit the last one's
        (server, "time", _VTime(sim_clock)),
        (server.timing, "stamp", lambda *a, **k: None),
        (server.tts, "synthesize", lambda text, **k: (b"\x00\x01" * int(RATE * rng.uniform(1.0, 5.0)), RATE)),
        (server.voiceprint, "match", lambda emb, path=None: ("jj", 1.0)),
        (server, "_SYNTH_GATE", _Gate()),
        (server.TunnelState, "__init__", init),
        (config, "tts_stream", lambda: False),
        (config, "SPEAK_GRACE_S", 0.0),
        (config, "barge_in_enabled", lambda: True),
        (config, "barge_in_threshold", lambda: 0.1),
        (asyncio, "sleep", _instant),
    ]
    undo = [(obj, name, getattr(obj, name)) for obj, name, _ in swaps]
    for obj, name, new in swaps:
        setattr(obj, name, new)
    return undo


def one(seed: int, fixed_page: bool) -> Sim:
    clock = VClock()
    old_dir = os.environ.get("COMMAND_BRIDGE_DIR")
    os.environ["COMMAND_BRIDGE_DIR"] = tempfile.mkdtemp(prefix="cb-sim-")
    undo = _patch(clock, random.Random(seed * 7919))
    try:
        sim = Sim.__new__(Sim)
        Sim.__init__(sim, seed, fixed_page)
        sim.clock = clock
        sim.end = clock.t + 6 * 60
        return sim.go()
    finally:
        for obj, name, old in reversed(undo):
            setattr(obj, name, old)
        if old_dir is None:
            os.environ.pop("COMMAND_BRIDGE_DIR", None)
        else:
            os.environ["COMMAND_BRIDGE_DIR"] = old_dir


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--seed", type=int)
    ap.add_argument("--trace", action="store_true")
    ap.add_argument("--fixed-page", action="store_true")
    a = ap.parse_args()
    seeds = [a.seed] if a.seed is not None else list(range(a.seeds))
    by_rule: dict[str, list] = collections.defaultdict(list)
    replay_ok = True
    for s in seeds:
        sim = one(s, a.fixed_page)
        if s == seeds[0]:
            replay_ok = one(s, a.fixed_page).digest() == sim.digest()
        for rule, cid, why in sim.violations:
            by_rule[rule].append({"seed": s, "clip": cid, "why": why})
        if a.trace:
            print("\n".join(sim.lines))
    print(json.dumps({"seeds": len(seeds), "same_seed_same_timeline": replay_ok,
                      "rules": {r: {"violations": len(v), "seeds": sorted({x["seed"] for x in v}), "first": v[0]}
                                for r, v in sorted(by_rule.items())}}, indent=1))
    return 1 if by_rule or not replay_ok else 0


if __name__ == "__main__":
    sys.exit(main())
