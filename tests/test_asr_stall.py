"""A decode that hangs is caught, said, and recovered, and his turn still lands once (the ASR stall watchdog).

one decode (turn .221) hung 554.8 s while another program's upscale held his GPU, the five turns
after it queued behind it, and nothing told him or the lead (the read, scratch/asr-stall-1126).
Over two weeks (1,288 turns) a decode took p99 1.41 s and at most 9.63 s (a cold first turn), so N = 30 s (vela:
"N = 30 s is right"). the ruling: recover on the CPU int8 model; a way back to the GPU recognizer once its call
returns; and never two decodes of one turn delivered.

NO MODEL AND NO GPU: the recognizers are stubs; the real `_emit` runs.
"""
import asyncio
import threading
import types

import numpy as np
import pytest

from command_bridge import config, server, store, timing

SR = config.TARGET_SR


class Hung:
    """A GPU recognizer whose decode blocks until `release()` (an upscale holding the GPU), then answers `text`."""
    provider_effective, model_name = "cuda", "parakeet-tdt-0.6b-v2"

    def __init__(self, text="late gpu words"):
        self.go, self.text, self.calls = threading.Event(), text, 0
        self._lock: threading.Lock | None = None            # (a real Recognizer's model lock, when a test needs one)

    def transcribe(self, samples, piece=False):
        self.calls += 1
        self.go.wait(10)
        return self.text

    def try_transcribe(self, samples):
        return None

    def release(self):
        self.go.set()


class Quick:
    """A recognizer that answers at once (the CPU int8 recovery, or any healthy one)."""
    provider_effective, model_name = "cpu", "parakeet-tdt-0.6b-v2"

    def __init__(self, text="carry on with the merge"):
        self.text, self.calls = text, 0

    def transcribe(self, samples, piece=False):
        self.calls += 1
        return self.text

    def try_transcribe(self, samples):
        return None


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_STALL_S", "0.3")
    monkeypatch.delenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", raising=False)
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    st.liaisons = {"vela": ["procyon"]}
    alerts = []
    monkeypatch.setattr(server, "queue_alerts", lambda s, new: alerts.extend(new))
    st._test_alerts = alerts
    return st


def _stamps(stage):
    return [e for e in timing.read("t") if e.get("stage") == stage]


def _turn(state, loop, utt="u.1", seconds=4.0):
    samples = (0.05 * np.sin(np.arange(int(SR * seconds)) / 9)).astype(np.float32)
    opened = server._closed_turn(state)
    opened["utt"] = utt
    return server._emit(state, (samples, 10.0, 10.0 + seconds), loop, None, opened)


def test_a_hung_decode_is_stamped_told_and_recovered_on_the_cpu_and_his_turn_lands(state, monkeypatch):
    hung, cpu = Hung(), Quick()
    state.recognizer = hung
    built = []
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: built.append(1) or cpu)

    seen = {}

    async def go():
        try:
            await _turn(state, asyncio.get_running_loop())
            seen["recognizer"] = state.recognizer                        # before the GPU call returns
        finally:
            hung.release()                                               # (so the loop can close: its thread ends)
            await asyncio.sleep(0.1)
    asyncio.run(go())
    (s,) = _stamps("asr_stalled")
    assert s["utt"] == "u.1" and s["waited_s"] >= 0.3 and s["provider"] == "cuda"
    assert built == [1] and seen["recognizer"] is cpu                    # the CPU int8 recognizer took over
    assert [t["text"] for t in store.read_turns("t")] == ["carry on with the merge"]
    (a,) = [x for x in state._test_alerts if x["kind"] == "asr_stalled"]
    assert a["lead"] == "vela" and "hung" in a["text"] and "u.1" in a["text"] and "CPU" in a["next"]


def test_the_late_gpu_text_is_dropped_by_its_turn_and_the_gpu_recognizer_comes_back(state, monkeypatch):
    hung, cpu = Hung(), Quick()
    state.recognizer = hung
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: cpu)

    async def go():
        loop = asyncio.get_running_loop()
        await _turn(state, loop, utt="u.7")
        hung.release()                                                   # the upscale ends: the GPU call returns
        for _ in range(100):
            if _stamps("asr_recovered"):
                break
            await asyncio.sleep(0.02)
    asyncio.run(go())
    (late,) = _stamps("asr_late_dropped")
    assert late["utt"] == "u.7" and late["chars"] == len("late gpu words")
    assert _stamps("asr_recovered") and state.recognizer is hung          # back on the GPU recognizer
    assert [t["text"] for t in store.read_turns("t")] == ["carry on with the merge"], "one turn, the recovery's text"


def test_the_gpu_call_returning_while_the_cpu_one_loads_keeps_the_gpu_and_still_one_delivery(state, monkeypatch):
    hung, cpu = Hung(), Quick()
    state.recognizer = hung

    def build(st):                                                       # the GPU frees up during the CPU load
        hung.release()
        threading.Event().wait(0.3)
        return cpu
    monkeypatch.setattr(server, "_recovery_recognizer", build)

    async def go():
        await _turn(state, asyncio.get_running_loop(), utt="u.9")
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert state.recognizer is hung and len(_stamps("asr_recovered")) == 1
    assert [s["utt"] for s in _stamps("asr_late_dropped")] == ["u.9"]
    assert [t["text"] for t in store.read_turns("t")] == ["carry on with the merge"]


def test_turns_queued_behind_one_hung_call_share_one_recovery_and_never_wait_their_own_30s(state, monkeypatch):
    # (the pre-read, vela: five turns queued behind .221; each carried pieces decoding on the hung
    # recognizer's lock, so each would wait its own stall and load another CPU model)
    hung, cpu = Hung(), Quick()
    state.recognizer = hung
    built = []
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: built.append(1) or cpu)
    times = []

    async def go():
        loop = asyncio.get_running_loop()
        try:
            await _turn(state, loop, utt="u.1")
            for n in (2, 3, 4):
                p = server._Pieces(base=state.buffer.utterance_id)
                p.texts, p.upto = ["part one"], int(SR * 1)
                p.task = asyncio.ensure_future(loop.run_in_executor(None, hung.transcribe, None, True))
                samples = (0.05 * np.sin(np.arange(int(SR * 3)) / 9)).astype(np.float32)
                opened = server._closed_turn(state)
                opened["utt"] = f"u.{n}"
                t0 = loop.time()
                await server._emit(state, (samples, 10.0, 13.0), loop, p, opened)
                times.append(loop.time() - t0)
        finally:
            hung.release()
            await asyncio.sleep(0.1)
    asyncio.run(go())
    assert len(_stamps("asr_stalled")) == 1 and built == [1]
    assert max(times) < 0.25, times                                       # none waited for the stall again
    assert [t["text"] for t in store.read_turns("t")] == ["carry on with the merge"] * 4


def test_a_turn_already_waiting_when_the_stall_trips_joins_the_recovery_at_once(state, monkeypatch):
    # (found on 40476d8, vela: "turns already waiting when the stall trips each still wait their own 30 s")
    # THE PROMISE IS A PATH, NOT A TIME (vela: "measure work done, keep time only where the promise
    # itself is time"). This used to assert u.2 finished under 0.75 s, and it failed under load on main (0.781 s). Now
    # u.2 starts first with a 60 s watchdog of its own, so the only way it can finish is by joining the recovery u.1
    # trips; u.1 starts only once u.2's decode is running on the hung recognizer (`hung.calls`), with a short watchdog.
    # The check: only u.1 ever entered `_recover_stalled`, and both turns landed from the recovery recognizer.
    hung, cpu = Hung(), Quick()
    state.recognizer = hung
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: cpu)
    recovered_by: list = []
    real_recover = server._recover_stalled

    async def recover(*a, **k):
        recovered_by.append(timing.CURRENT_UTT.get())
        return await real_recover(*a, **k)
    monkeypatch.setattr(server, "_recover_stalled", recover)

    async def go():
        loop = asyncio.get_running_loop()
        monkeypatch.setenv("COMMAND_BRIDGE_ASR_STALL_S", "60")     # u.2's own watchdog: out of reach
        waiting = asyncio.ensure_future(_turn(state, loop, utt="u.2"))
        while hung.calls < 1:                                        # u.2's decode is on the hung recognizer
            await asyncio.sleep(0.01)
        monkeypatch.setenv("COMMAND_BRIDGE_ASR_STALL_S", "0.05")   # u.1's: trips soon
        try:
            # (the 30 s is a guard against a hang if the join is broken, not the promise: u.2 would wait 60 s)
            await asyncio.wait_for(asyncio.gather(_turn(state, loop, utt="u.1"), waiting), 30)
        finally:
            hung.release()
            await asyncio.sleep(0.1)
    asyncio.run(go())
    assert len(_stamps("asr_stalled")) == 1
    assert recovered_by == ["u.1"], "u.2 joined the recovery u.1 tripped; it never ran a watchdog's recovery of its own"
    assert cpu.calls >= 2, "both turns were decoded on the recovery recognizer"
    assert sorted(t["text"] for t in store.read_turns("t")) == ["carry on with the merge"] * 2
    assert sorted(s["utt"] for s in _stamps("asr_late_dropped")) == ["u.1", "u.2"]


def test_a_failed_recovery_build_is_told_once_retried_next_turn_and_loses_no_turn(state, monkeypatch):
    # (found on 40476d8: "a failed recovery build sticks and re-raises on every turn")
    hung, cpu = Hung(), Quick()
    state.recognizer = hung
    builds = []

    def build(st):
        builds.append(1)
        if len(builds) == 1:
            raise RuntimeError("no int8 model on disk")
        return cpu
    monkeypatch.setattr(server, "_recovery_recognizer", build)

    async def go():
        loop = asyncio.get_running_loop()
        first = asyncio.ensure_future(_turn(state, loop, utt="u.1"))   # stalls; its build fails; waits on its own decode
        await asyncio.sleep(0.6)
        await _turn(state, loop, utt="u.2")                          # the stall is on: retries the build, gets it
        hung.release()                                                # the GPU frees: u.1's own text lands, late
        await first
        await asyncio.sleep(0.1)
    asyncio.run(go())
    assert len(builds) == 2 and len(_stamps("asr_recovery_failed")) == 1
    texts = {t["text"] for t in store.read_turns("t")}
    assert texts == {"carry on with the merge", "late gpu words"}, texts   # u.2 from the CPU, u.1 late from the GPU
    assert [s["utt"] for s in _stamps("asr_late_delivered")] == ["u.1"]


def test_after_the_gpu_comes_back_a_normal_turn_is_no_stall(state, monkeypatch):
    # (found on c3c6531: the stall event left set would wake every later turn as tripped: a false stall)
    hung, cpu = Hung(), Quick()
    state.recognizer = hung
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: cpu)

    async def go():
        loop = asyncio.get_running_loop()
        await _turn(state, loop, utt="u.1")
        hung.release()
        await asyncio.sleep(0.2)                       # the GPU one is back
        # (cleared on the return itself: the next turn's own guard would also cope, so a plant on this half alone
        # passed every turn-level check; this holds it directly)
        assert not server._stall_event(state).is_set()
        hung.go.set()
        hung.text = "next words"
        await _turn(state, loop, utt="u.2")
    asyncio.run(go())
    assert len(_stamps("asr_stalled")) == 1 and state.recognizer is hung
    assert [t["text"] for t in store.read_turns("t")] == ["carry on with the merge", "next words"]


def test_a_stall_event_left_set_with_no_stall_on_never_makes_a_false_stall(state, monkeypatch):
    # (found on c3c6531: woken by the event with no stall actually on, the turn goes back to waiting on its decode)
    slow = Quick("slow but fine")
    real = slow.transcribe

    def take_a_while(samples, piece=False):
        threading.Event().wait(0.15)
        return real(samples, piece)
    slow.transcribe = take_a_while
    state.recognizer = slow
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: pytest.fail("no recovery for a turn that isn't stalled"))

    async def go():
        server._stall_event(state).set()               # left set: a stall that already ended
        await _turn(state, asyncio.get_running_loop(), utt="u.3")
    asyncio.run(go())
    assert _stamps("asr_stalled") == [] and [t["text"] for t in store.read_turns("t")] == ["slow but fine"]


def test_a_failed_recovery_is_told_once_per_stall_and_again_at_the_next_stall(state, monkeypatch):
    hung = Hung()
    state.recognizer = hung
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: (_ for _ in ()).throw(RuntimeError("no model")))

    async def stall_once(utt):
        loop = asyncio.get_running_loop()
        hung.go.clear()
        t = asyncio.ensure_future(_turn(state, loop, utt=utt))
        await asyncio.sleep(0.5)
        await _turn(state, loop, utt=utt + "b")      # the stall still on: retries, fails again, not told again
        hung.release()
        await t
        await asyncio.sleep(0.6)                       # back

    async def both():                                  # (one loop, as the server has: its stall event is that loop's)
        await stall_once("u.4")
        seen.append(len(_stamps("asr_recovery_failed")))
        await stall_once("u.5")
    seen: list[int] = []
    asyncio.run(both())
    assert seen == [1] and len(_stamps("asr_recovery_failed")) == 2   # once in a stall; a new stall told again


def test_no_piece_is_committed_while_a_stall_is_on(state, monkeypatch):
    calls = []
    state.recognizer = types.SimpleNamespace(transcribe=lambda s, piece=False: calls.append(piece) or "x")
    state.asr_stalled_from = object()
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_COMMIT_PAUSE_MS", "600")
    monkeypatch.setattr(state.buffer, "commit_point", lambda *a: int(SR * 2))
    monkeypatch.setattr(state.buffer, "onset_index", lambda: 0)

    async def go():
        server._maybe_commit(state, asyncio.get_running_loop())
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert calls == [] and state.pieces.task is None


def test_the_gpu_recognizer_comes_back_only_once_its_lock_is_free(state, monkeypatch):
    hung, cpu, lock = Hung(), Quick(), threading.Lock()
    hung._lock = lock
    state.recognizer = hung
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: cpu)

    async def go():
        loop = asyncio.get_running_loop()
        await _turn(state, loop, utt="u.5")
        lock.acquire()                           # a piece queued before the stall now holds it
        hung.release()                           # the hung call returns
        await asyncio.sleep(0.3)
        held = state.recognizer
        lock.release()
        await asyncio.sleep(0.8)
        return held
    held = asyncio.run(go())
    assert held is cpu, "no swap back while its lock is held"
    assert state.recognizer is hung and len(_stamps("asr_recovered")) == 1
    assert state.asr_recovery is None and state.asr_stall is None        # the CPU one let go, status clear


def test_status_shows_a_stall_until_the_gpu_is_back(state, monkeypatch):
    hung, cpu = Hung(), Quick()
    state.recognizer = hung
    monkeypatch.setattr(server, "_recovery_recognizer", lambda st: cpu)
    seen = {}

    async def go():
        await _turn(state, asyncio.get_running_loop(), utt="u.6")
        seen["stall"] = state.snapshot().get("asr_stall")
        hung.release()
        await asyncio.sleep(0.2)
    asyncio.run(go())
    assert seen["stall"]["utt"] == "u.6" and seen["stall"]["on"] == "cpu" and seen["stall"]["provider"] == "cuda"
    assert state.snapshot().get("asr_stall") is None


def test_a_normal_decode_never_trips_the_watchdog(state):
    state.recognizer = Quick("hey claude")

    async def go():
        await _turn(state, asyncio.get_running_loop())
    asyncio.run(go())
    assert _stamps("asr_stalled") == [] and [t["text"] for t in store.read_turns("t")] == ["hey claude"]


def test_the_threshold_is_thirty_seconds():
    # (the literal ruled, from the two-week spread: never read back from the constant it checks)
    assert config.asr_stall_s() == 30.0
