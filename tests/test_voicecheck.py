"""A real voice check decides whether an open utterance can refuse a `say` or hold a clip.

JJ, soldering at the desk: *"So I am not speaking, but there's noise around it. I don't know
why Command Bridge keeps refusing your speak. This is just noise."* The refusal read the energy count, and
sharp sounds in a row add up to it.

🔴 DRIVES THE REAL `_on_audio`, `reply_held`, `handle_say` and the CLI's `_still_talking`. The only thing
stood in for is the ONNX model at the boundary: a tone is a voice and hiss isn't, by zero crossings. What
the real model calls real audio is `tests/test_voicecheck_replay.py`.
"""
import asyncio
import json
import os
import time
from typing import Any

import numpy as np
import pytest

from command_bridge import cli, config, live, server, store, timing, voicecheck

SR = config.TARGET_SR


def tone(seconds: float, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(SR * seconds), dtype=np.float32) / SR
    return (amp * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)


def hiss(seconds: float, amp: float = 0.3, seed: int = 1) -> np.ndarray:
    return (amp * np.random.default_rng(seed).standard_normal(int(SR * seconds))).astype(np.float32)


def room(seconds: float) -> np.ndarray:
    return hiss(seconds, amp=0.001, seed=0)


class StubModel:
    """Stands in for Silero: a tone is a voice, hiss and a quiet room are not."""

    ready = True
    unavailable_reason = None

    def __init__(self) -> None:
        self.windows = 0
        self.inputs: list[tuple[np.ndarray, np.ndarray]] = []
        self.raise_after: int | None = None

    def score(self, window, h, c):
        self.windows += 1
        self.inputs.append((window.copy(), h.copy()))
        if self.raise_after is not None and self.windows > self.raise_after:
            raise RuntimeError("the model broke")
        body = window[voicecheck.CONTEXT_SAMPLES:]
        crossings = int(np.sum(np.signbit(body[1:]) != np.signbit(body[:-1])))
        loud = float(np.sqrt(np.mean(body * body))) > 0.005
        return (0.95 if loud and crossings < 40 else 0.05), h + 1, c

    def fail(self, reason):
        self.ready = False
        self.unavailable_reason = reason

    def describe(self):
        return {"available": self.ready, "reason": self.unavailable_reason, "windows": self.windows}


class _Page:
    def __init__(self):
        self.json = []

    async def send_json(self, payload):
        self.json.append(payload)

    async def send_bytes(self, data):
        pass


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    # These are about noise holding his turn open; closing it on his voice is `test_close_on_his_voice`.
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CLOSE", "0")
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    st = server.TunnelState("vc", token=None, gate_enabled=True)
    st.consumed_cursor = -1
    st.clients.add(_Page())
    st.channel_open = True
    st.capturing = True
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    st.recognizer.transcribe = lambda *_a, **_k: ""
    st.recognizer.try_transcribe = lambda *_a, **_k: ""
    st.voice_model = StubModel()
    st.voice_check.model = st.voice_model
    monkeypatch.setattr(server.tts, "synthesize", lambda *a, **k: (b"\x00\x00" * 1000, 22050))
    return st


def hear(state, samples: np.ndarray, each=None) -> None:
    async def go():
        loop = asyncio.get_running_loop()
        for i in range(0, samples.size, 640):
            raw = (np.clip(samples[i:i + 640], -1, 1) * 32767).astype("<i2").tobytes()
            await server._on_audio(state, raw, loop)
            if each:
                each()
        await server._turns_settled(state)            # a closed turn is logged by the session's worker

    asyncio.run(go())


def say(state):
    req: Any = _Req(state, {"text": "answer", "async": True})
    resp = asyncio.run(server.handle_say(req))
    return resp.status, json.loads(resp.text or "{}")


def assert_refused(state):
    status, payload = say(state)
    assert status == 428 and payload["code"] == config.SPEAKING_REFUSAL_CODE, payload


def assert_allowed(state):
    status, payload = say(state)
    assert status == 200, payload


def tool_noise(state) -> None:
    """Sharp sounds in a row, as a soldering desk makes them. Asserts the energy rule called it speech,
    so the test can't pass on audio the old code would also have let through."""
    hear(state, room(2.0))
    for _ in range(6):
        hear(state, hiss(0.1))
        hear(state, room(0.1))
    assert state.buffer.speech_confirmed and state.buffer.utterance_open, "fixture: energy must call this speech"


def test_noise_the_energy_rule_calls_speech_does_not_refuse_say(state):
    tool_noise(state)
    assert state.reply_held() is False
    assert_allowed(state)


def test_a_clip_over_noise_is_not_held_and_not_dropped(state):
    """The other half of his ask, past the refusal: the audio itself goes out, with no hold in the log."""
    tool_noise(state)
    req: Any = _Req(state, {"text": "answer"})
    resp = asyncio.run(server.handle_say(req))
    assert resp.status == 200, resp.text
    stages = [e["stage"] for e in timing.read("vc")]
    assert "speech_hold" not in stages
    assert "clip_dropped" not in stages
    assert "spoken" in stages


def test_his_voice_refuses_say(state):
    hear(state, room(2.0))
    hear(state, tone(0.3))
    assert_refused(state)


def test_a_short_soft_word_refuses_inside_a_tenth_of_a_second_of_voice(state):
    """Before the energy count's 300 ms: "Yes." is caught, and the lag is the model's, not the count's."""
    hear(state, room(2.0))
    hear(state, tone(0.16, amp=0.02))
    assert not state.buffer.speech_confirmed, "fixture: this must be shorter than the energy count"
    assert state.buffer.utterance_open
    assert_refused(state)


def test_a_pause_inside_an_open_utterance_still_refuses(state):
    """Nothing is heard in a pause, so it can't count against him."""
    hear(state, room(2.0))
    hear(state, tone(0.5))
    hear(state, room(1.0))
    assert state.buffer.utterance_open
    assert_refused(state)


def test_noise_then_speech_in_one_utterance(state):
    tool_noise(state)
    assert_allowed(state)
    state.lane_held.clear()
    hear(state, tone(0.2))
    assert_refused(state)


def test_speech_then_noise_in_one_utterance_lets_the_agent_speak_once_noise_outlasts_him(state):
    hear(state, room(2.0))
    hear(state, tone(0.5))
    hear(state, room(0.1))
    assert_refused(state)
    for _ in range(12):                     # 2.4 s of clanks in his pause: he may be about to go on
        hear(state, hiss(0.1))
        hear(state, room(0.1))
    assert_refused(state)
    for _ in range(8):                      # past the hold, and the noise is still what holds it open
        hear(state, hiss(0.1))
        hear(state, room(0.1))
    assert state.buffer.utterance_open, "fixture: the noise must be what holds it open"
    assert_allowed(state)
    hear(state, tone(0.2))                  # and he starts again
    assert_refused(state)


def test_his_speech_over_continuous_noise_refuses(state):
    hear(state, room(2.0))
    hear(state, tone(0.5, amp=0.4) + hiss(0.5, amp=0.02))
    assert_refused(state)


def signals(state) -> tuple:
    """Every reader of "is he speaking": the server's `talking`, `status`, and what a watch does with it."""
    snap = state.snapshot()
    return (state.reply_held(), snap["reply_held"], cli._still_talking(snap, amplitude=False))


def test_status_and_watch_agree_with_the_refusal_on_noise(state):
    tool_noise(state)
    assert signals(state) == (False, False, False)
    assert_allowed(state)


def test_status_and_watch_agree_with_the_refusal_on_his_voice(state):
    hear(state, room(2.0))
    hear(state, tone(0.3))
    assert signals(state) == (True, True, True)
    assert_refused(state)


def test_the_turn_models_pause_holds_for_him_and_not_for_noise(state):
    """The turn model holds an utterance open past the silence timer. Nothing is heard there, and every
    reader has to answer the same question whichever signal it reads."""
    state.buffer.turn_detector = lambda _s: False
    hear(state, room(2.0))
    hear(state, tone(0.5))
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.5))
    assert state.buffer.utterance_open, "fixture: held by the turn model"
    assert signals(state) == (True, True, True)
    assert_refused(state)

    state.buffer.discard()
    state.voice_check.reset()
    state.buffer.turn_detector = lambda _s: False
    for _ in range(6):
        hear(state, hiss(0.1))
        hear(state, room(0.1))
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.5))
    assert state.buffer.utterance_open, "fixture: held by the turn model"
    assert signals(state) == (False, False, False)
    assert_allowed(state)


def test_a_noise_utterance_is_still_transcribed_and_logged(state):
    """The whole point of the scope: this gates the refusal, never the turn."""
    heard = []

    def transcribe(*_a, **_k):
        heard.append(state.reply_held())
        return "Oh shit."

    state.recognizer.transcribe = transcribe
    tool_noise(state)
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3))
    assert [t["text"] for t in store.read_turns("vc") if t.get("text")] == ["Oh shit."]
    assert heard == [False], "and while it decodes, noise doesn't read as him"


def test_a_noise_utterance_in_transcription_holds_a_restart_drain_and_not_a_reply(state):
    """A turn in flight can't die with the process, noise or not; a reply has nothing to wait for."""
    seen = []

    def transcribe(*_a, **_k):
        seen.append((state.speech_pending, state.snapshot()["speech_pending"], state.reply_held()))
        return ""

    state.recognizer.transcribe = transcribe
    tool_noise(state)
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3))
    assert seen == [(1, 1, False)]
    assert state.speech_pending == 0 and state.noise_pending == 0


def test_a_shutdown_waits_for_a_noise_utterance_to_be_transcribed(state, monkeypatch):
    """The drain counts every utterance in flight. The check can only be wrong about a voice, and a stop that
    believed it could kill his words in the recognizer, so the check doesn't get a say here."""
    import threading

    monkeypatch.setattr(config, "SHUTDOWN_QUIET_S", 0.01)
    killed = []
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    transcribing, release = threading.Event(), threading.Event()

    def transcribe(*_a, **_k):
        transcribing.set()
        release.wait(30)
        return ""

    state.recognizer.transcribe = transcribe
    tool_noise(state)

    async def go():
        closing = asyncio.create_task(asyncio.to_thread(
            hear, state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3)))
        while not transcribing.is_set():
            await asyncio.sleep(0.01)
        state.clients.clear()                 # nobody to hear the going-down notice, so it isn't waited for
        req: Any = _Req(state, {})
        await server.handle_shutdown(req)
        await asyncio.sleep(1.0)
        seen = list(killed)
        release.set()
        await closing
        for _ in range(100):
            if killed:
                break
            await asyncio.sleep(0.05)
        return seen

    assert asyncio.run(go()) == [], "went down with a turn in the recognizer"
    assert killed, "and it must go down once that's done"


def test_nothing_that_keeps_his_words_reads_the_check(state):
    """By construction: over noise a reply may speak, and `talking` still says what the energy says."""
    tool_noise(state)
    assert state.reply_held() is False
    assert state.talking(amplitude=False) is True
    snap = state.snapshot()
    assert snap["speech_active"] is True and snap["utterance_open"] is True


def test_words_the_noise_outlasted_are_still_pending_while_they_transcribe(state):
    seen = []

    def transcribe(*_a, **_k):
        seen.append(state.reply_held())
        return "words"

    state.recognizer.transcribe = transcribe
    hear(state, room(2.0))
    hear(state, tone(0.5))
    for _ in range(20):
        hear(state, hiss(0.1))
        hear(state, room(0.1))
    assert state.reply_held() is False, "fixture: the noise has outlasted him"
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3))
    assert seen and all(seen)


def _while_transcribing(state, first, then, on_busy=None):
    """Feed `first` until the recognizer is busy with what it closed, then feed `then` while it stays busy, and
    report `reply_held` from there. The recognizer is what's held still: live, this lasts up to 13 s."""
    import threading

    busy, release = threading.Event(), threading.Event()

    def transcribe(*_a, **_k):
        busy.set()
        release.wait(30)
        return "words"

    state.recognizer.transcribe = transcribe

    async def go():
        loop = asyncio.get_running_loop()

        async def feed(samples):
            for i in range(0, samples.size, 640):
                raw = (np.clip(samples[i:i + 640], -1, 1) * 32767).astype("<i2").tobytes()
                await server._on_audio(state, raw, loop)

        closing = asyncio.create_task(feed(first))
        while not busy.is_set():
            await asyncio.sleep(0.01)
        if on_busy:
            on_busy()
        await feed(then)
        held = state.reply_held()
        open_now = state.buffer.utterance_open
        verdict = state.voice_check.verdict(state.buffer)
        release.set()
        await closing
        await server._turns_settled(state)            # the turn the recognizer held is logged by the worker
        return held, open_now, verdict

    return asyncio.run(go())


def test_his_older_words_still_transcribing_hold_a_reply_over_a_new_noise_utterance(state):
    """The words came first; a clank opened a new utterance while they decode. The new one reads as noise,
    and a reply must still wait: an answer that hasn't heard him is the failure this count exists for."""
    words = np.concatenate([room(2.0), tone(0.6), room(config.END_OF_UTTERANCE_MS / 1000 + 0.3)])
    clanks = np.concatenate([np.concatenate([hiss(0.1), room(0.1)]) for _ in range(6)])
    held, open_now, verdict = _while_transcribing(state, words, clanks)
    assert open_now and verdict is False, "fixture: a noise utterance is open and the check says so"
    assert held is True


def test_with_no_model_his_words_in_the_recognizer_are_still_pending(state):
    """No opinion is not "no voice". Reading it as that would hide his pending words from every reply."""
    state.voice_model.ready = False
    seen = []

    def transcribe(*_a, **_k):
        seen.append(state.reply_held())
        return "words"

    state.recognizer.transcribe = transcribe
    hear(state, room(2.0))
    hear(state, tone(0.6))
    assert state.voice_check.never_voiced(state.buffer) is False, "an utterance it never read"
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3))
    assert seen and all(seen)
    assert state.noise_pending == 0


def test_a_model_that_breaks_with_a_noise_close_in_the_recognizer_still_hears_him_on_energy(state):
    """A noise close is in the recognizer, the model breaks, he starts speaking: no opinion, and the energy
    rule must answer for what's open now, not wave it through because the one pending was noise."""
    noise = np.concatenate([np.concatenate([hiss(0.1), room(0.1)]) for _ in range(6)])
    first = np.concatenate([room(2.0), noise, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3)])

    def break_it():
        state.voice_model.raise_after = 0

    held, open_now, verdict = _while_transcribing(state, first, tone(0.6), break_it)
    assert open_now and verdict is None, "fixture: the model has failed and has no opinion"
    assert state.noise_pending == 0 and state.voice_model.unavailable_reason
    assert held is True


def test_the_hold_after_his_last_voice_is_exactly_the_setting(state):
    """Sound the model calls noise, right after his voice, with a window's precision either way."""
    hear(state, room(2.0))
    hear(state, tone(0.3))
    hold = config.VOICE_CHECK_HOLD_MS / 1000
    assert hold == pytest.approx(3.6)
    hear(state, hiss(hold - 0.12))
    assert state.reply_held() is True
    hear(state, hiss(0.2))
    assert state.reply_held() is False


def test_one_tap_a_second_cannot_hold_a_reply(state):
    """The case a count of loud windows got wrong: 50 s at a tap a second."""
    hear(state, room(2.0))
    hear(state, tone(0.3))
    for _ in range(5):
        hear(state, hiss(0.02))
        hear(state, room(0.98))
    assert state.buffer.utterance_open, "fixture: the taps must be what holds it open"
    assert state.reply_held() is False


def test_a_quiet_pause_is_never_released_before_the_turn_closes(state):
    """A turn model that keeps saying "unfinished" gets all its extensions, and nothing lets a clip in."""
    state.buffer.turn_detector = lambda _s: False
    hear(state, room(2.0))
    hear(state, tone(0.5))
    released = []

    def look():
        if state.buffer.utterance_open and not state.reply_held():
            released.append(state.buffer.buffered_samples)

    hear(state, room(5.0), look)
    assert not state.buffer.utterance_open, "fixture: the turn must have closed"
    assert released == []


def test_noise_after_his_utterance_was_discarded_does_not_inherit_his_voice(state):
    """A new utterance starts from nothing, however the last one ended."""
    hear(state, room(2.0))
    hear(state, tone(0.5))
    assert_refused(state)
    state.buffer.discard()
    hear(state, hiss(0.2))
    hear(state, room(0.1))
    assert state.buffer.utterance_open and state.voice_check.verdict(state.buffer) is False


def test_his_utterance_in_transcription_is_still_pending(state):
    seen = []

    def transcribe(*_a, **_k):
        seen.append(state.reply_held())
        return "Yes."

    state.recognizer.transcribe = transcribe
    hear(state, room(2.0))
    hear(state, tone(0.6))
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3))
    assert seen == [True]


def test_no_preview_of_noise_and_a_preview_of_him(state, monkeypatch):
    monkeypatch.setattr(config, "PARTIAL_INTERVAL_S", 0.001)
    previews = []
    state.recognizer.try_transcribe = lambda *_a, **_k: previews.append(1) or "words"
    page = next(iter(state.clients))
    tool_noise(state)
    assert previews == []
    time.sleep(0.01)
    hear(state, tone(0.2))
    asyncio.run(asyncio.sleep(0.05))
    assert previews
    assert not [m for m in page.json if m.get("type") == "partial" and m.get("text") != "words"]


def test_an_empty_close_leaves_no_preview_for_a_later_refusal_to_quote(state):
    state.partial_text = "garbled noise"
    tool_noise(state)
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3))
    hear(state, tone(0.3))
    _, payload = say(state)
    assert payload["code"] == config.SPEAKING_REFUSAL_CODE and payload["partial"] == ""


def test_noise_does_not_restart_the_clip_holds_grace(state):
    hear(state, room(2.0))
    state.last_speech_at = 0.0
    tool_noise(state)
    assert state.last_speech_at == 0.0
    hear(state, tone(0.3))
    assert state.last_speech_at > 0.0


# ============================================================ a failure lands on the energy rule


def test_the_model_breaking_mid_utterance_falls_back_to_energy_without_a_crash(state):
    state.voice_model.raise_after = 3
    tool_noise(state)                                     # would raise out of `_on_audio` if unguarded
    assert state.voice_check.verdict(state.buffer) is None
    assert state.reply_held() is True, "the energy rule again: noise refuses, as it did"
    assert_refused(state)
    assert "broke" in state.voice_model.unavailable_reason


def test_nan_from_the_model_is_a_failure_and_not_noise(state):
    """NaN compares false against any threshold, so it read as "no voice", reporting itself available."""
    real_score = state.voice_model.score
    state.voice_model.score = lambda w, h, c: (float("nan"), real_score(w, h, c)[1], c)
    tool_noise(state)
    assert state.voice_check.verdict(state.buffer) is None
    assert state.voice_model.ready is False and "nan" in state.voice_model.unavailable_reason
    assert_refused(state)


def test_a_model_that_loads_and_answers_nan_never_comes_up(monkeypatch):
    import onnxruntime as ort

    class Broken:
        def __init__(self, *_a, **_k):
            pass

        def run(self, *_a, **_k):
            return np.array([[float("nan")]]), np.zeros((1, 1, 128)), np.zeros((1, 1, 128))

    monkeypatch.setattr(ort, "InferenceSession", Broken)
    described = voicecheck.VoiceModel().warm()
    assert described["available"] is False and "nan" in described["reason"]


def test_a_model_that_never_loaded_means_the_energy_rule(state):
    state.voice_model.ready = False
    tool_noise(state)
    assert state.voice_check.verdict(state.buffer) is None
    assert_refused(state)
    assert state.voice_model.windows == 0


def test_the_real_model_with_its_file_missing_reports_and_stays_out(state, monkeypatch):
    monkeypatch.setattr(voicecheck, "model_path", lambda: None)
    model = voicecheck.VoiceModel()
    described = model.warm()
    assert described["available"] is False and "energy rule" in described["reason"]
    state.voice_check.model = model
    tool_noise(state)
    assert_refused(state)


@pytest.mark.voice_check   # the real setting builds an unwarmed model: light, no load
def test_a_state_that_never_served_is_on_the_energy_rule(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("cold", token=None)
    assert st.voice_model is not None and st.voice_model.ready is False
    assert st.voice_check.verdict(st.buffer) is None


def test_the_setting_turns_it_off(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CHECK", "0")
    st = server.TunnelState("off", token=None)
    assert st.voice_model is None
    assert st.voice_check.verdict(st.buffer) is None
    assert st.snapshot()["voice_check"] == {"enabled": False}


# ============================================================ privacy: repo rule, spec 064


class Scripted(StubModel):
    """A probability per window, then silence."""

    def __init__(self, probs):
        super().__init__()
        self.probs = list(probs)

    def score(self, window, h, c):
        self.windows += 1
        self.inputs.append((window.copy(), h.copy()))
        return (self.probs.pop(0) if self.probs else 0.0), h, c


def scripted_state(state, probs):
    model = Scripted(probs)
    state.voice_model = model
    state.voice_check.model = model
    hear(state, room(2.0))
    hear(state, tone(0.5))                     # loud enough to open it; the script says what the model heard
    return model


@pytest.mark.parametrize("probs, confirmed", [
    ([0.95, 0.95], False),            # one spike, or two, in a whole utterance isn't him
    ([0.95, 0.0, 0.95, 0.0, 0.95], True),
    ([0.49] * 16, False),             # under the threshold however many
    ([0.5] * 3, True),                # at it
])
def test_what_confirms_a_voice(state, probs, confirmed):
    scripted_state(state, probs)
    assert state.voice_check.verdict(state.buffer) is confirmed


def test_each_window_carries_the_end_of_the_last_one(state):
    """The model's own input contract. Without it the model still answers, just worse, and nothing throws."""
    model = scripted_state(state, [])
    first, second = model.inputs[0][0], model.inputs[1][0]
    assert first.size == voicecheck.CONTEXT_SAMPLES + voicecheck.WINDOW_SAMPLES
    assert np.array_equal(second[:voicecheck.CONTEXT_SAMPLES], first[-voicecheck.CONTEXT_SAMPLES:])


def test_a_reply_is_not_held_by_a_microphone_that_stopped(state):
    """Frames stopping is speech stopping: a dropped page can't wedge a reply."""
    hear(state, room(2.0))
    hear(state, tone(0.5))
    assert state.reply_held() is True
    state.last_audio_at = time.monotonic() - config.END_OF_UTTERANCE_MS / 1000 - 1
    assert state.reply_held() is False


def test_a_verdict_is_only_about_the_utterance_it_read(state):
    hear(state, room(2.0))
    hear(state, tone(0.5))
    assert state.voice_check.verdict(state.buffer) is True
    state.buffer.discard()
    assert state.voice_check.verdict(state.buffer) is None


def test_the_counters_do_not_wake_every_watch(state):
    """`voice_check.windows` moves on every window. A push per window would be a push per 32 ms."""
    async def go():
        state.status_dirty = asyncio.Event()
        sub: asyncio.Queue = asyncio.Queue(maxsize=1000)
        state.status_subs.add(sub)
        app: Any = {"state": state}
        pump = asyncio.create_task(server._status_pump(app))
        state.status_dirty.set()
        await asyncio.sleep(0.05)
        first = sub.qsize()
        assert first == 1, "fixture: the pump must be pushing"
        for _ in range(20):
            state.voice_model.windows += 1
            state.status_dirty.set()
            await asyncio.sleep(0.005)
        pump.cancel()
        return first, sub.qsize()

    first, last = asyncio.run(go())
    assert last == first, "only the counter moved, and that isn't news"


def assert_nothing_held(state):
    """Internals on purpose: what is kept in memory has no interface to be read through, and it's the
    question. The last 4 ms of his audio and the model's state, derived from his voice, gone at the mute."""
    check = state.voice_check
    assert not check._context.any() and not check._h.any() and check._voiced_windows == 0


def test_nothing_of_his_survives_a_mute_mid_utterance(state):
    hear(state, room(2.0))
    hear(state, tone(0.5))
    assert_refused(state)
    server._apply_mute(state, True)
    assert_nothing_held(state)
    assert state.reply_held() is False
    assert_allowed(state)
    before = state.voice_model.windows
    hear(state, tone(0.5))                                  # he goes on talking, muted
    assert state.voice_model.windows == before, "a muted frame must not reach the model"
    server._apply_mute(state, False)
    hear(state, room(0.1))
    for _ in range(6):
        hear(state, hiss(0.1))
        hear(state, room(0.1))
    assert state.reply_held() is False, "noise after the mute can't inherit his voice"
    window, h = state.voice_model.inputs[before]
    assert not window[:voicecheck.CONTEXT_SAMPLES].any(), "the first window after a mute carries none of his audio"
    assert not h.any(), "nor any model state from before it"


def test_nothing_of_his_survives_the_close_of_his_turn(state):
    hear(state, room(2.0))
    hear(state, tone(0.5))
    hear(state, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3))
    assert not state.buffer.utterance_open, "fixture: the turn must have closed"
    assert_nothing_held(state)


def test_the_orb_off_reaches_nothing_and_closes_the_utterance(state):
    hear(state, room(2.0))
    hear(state, tone(0.5))
    state.channel_open = False
    before = state.voice_model.windows
    hear(state, tone(0.5))
    assert state.voice_model.windows == before, "a frame on a closed channel must not reach the model"
    asyncio.run(_flush(state))
    assert_nothing_held(state)
    assert state.voice_check.verdict(state.buffer) is None
    assert state.reply_held() is False


async def _flush(state):
    await server._flush(state, asyncio.get_running_loop())


def test_a_restart_mid_utterance_starts_from_nothing_on_the_energy_rule(state, monkeypatch, tmp_path):
    """A new process has a new hub. The page goes on sending his sentence: energy decides until the
    model lands, then the check reads from the buffer, bounded, and nothing is lost or thrown."""
    hear(state, room(2.0))
    hear(state, tone(0.3))
    restarted = server.TunnelState("vc2", token=None, gate_enabled=True)
    restarted.clients.add(_Page())
    restarted.channel_open = True
    restarted.capturing = True
    restarted.recognizer.transcribe = lambda *_a, **_k: "the rest of it"
    restarted.recognizer.try_transcribe = lambda *_a, **_k: ""
    restarted.embedder.model_path = str(tmp_path / "none.onnx")
    assert restarted.voice_check.verdict(restarted.buffer) is None
    hear(restarted, room(2.0))
    for _ in range(8):                                     # a sentence, not a held note: the floor adapts to one
        hear(restarted, tone(0.4))
        hear(restarted, room(0.1))
    assert restarted.reply_held() is True, "the energy rule, while the model is still loading"
    late = StubModel()
    restarted.voice_model = late
    restarted.voice_check.model = late
    hear(restarted, tone(0.1))
    assert restarted.reply_held() is True, "the model landed mid-sentence: still him"
    span = int(config.VOICE_CHECK_CATCHUP_S * SR) // voicecheck.WINDOW_SAMPLES
    assert late.windows <= span + 2, "and the audio path read only the bounded catch-up"
    hear(restarted, room(config.END_OF_UTTERANCE_MS / 1000 + 0.3))
    logged = [t["text"] for t in store.read_turns("vc2") if t.get("text")]
    assert len(logged) == 1 and "the rest of it" in logged[0]


# ============================================================ the real model, no audio of his


@pytest.mark.voice_check   # a real model load: heavy
@pytest.mark.skipif(voicecheck.model_path() is None, reason="this faster-whisper doesn't ship the model")
def test_the_real_model_runs_on_the_cpu_and_loads_only_when_warmed(monkeypatch):
    """The GPU holds the live voice. onnxruntime-gpu is installed here, so this has to be asked for."""
    import onnxruntime as ort

    asked = []
    real = ort.InferenceSession

    def spy(path, **kw):
        asked.append((kw["providers"], kw["sess_options"].intra_op_num_threads))
        return real(path, **kw)

    monkeypatch.setattr(ort, "InferenceSession", spy)
    model = voicecheck.VoiceModel()
    assert model.ready is False
    assert model.warm()["available"] is True
    # What's asked for: a broken GPU install falls back to the CPU anyway. One thread: it's on the audio path.
    assert asked == [(["CPUExecutionProvider"], 1)]


def test_the_floor_in_pyproject_is_a_release_that_ships_the_model():
    with open(os.path.join(os.path.dirname(__file__), "..", "pyproject.toml"), encoding="utf-8") as fh:
        assert '"faster-whisper>=1.2.1"' in fh.read(), "1.2.0 ships only the v5 pair (wheel listings, 2026-11-06)"


def _doctor_row() -> dict:
    return next(c for c in cli.cmd_doctor(None)["checks"] if c["name"] == "voice_check")


@pytest.mark.voice_check   # the real setting: doctor warms the real model, heavy
@pytest.mark.skipif(voicecheck.model_path() is None, reason="this faster-whisper doesn't ship the model")
def test_doctor_reports_the_check_ready():
    row = _doctor_row()
    assert row["status"] == "ok" and "ready" in row["detail"]


@pytest.mark.voice_check   # the real setting, with no model file: light, no load
def test_doctor_says_when_the_tool_has_fallen_back_to_energy(monkeypatch):
    monkeypatch.setattr(voicecheck, "model_path", lambda: None)
    row = _doctor_row()
    assert row["status"] == "degraded" and "energy rule" in row["detail"]
    assert "faster-whisper>=1.2.1" in row["remedy"]


def test_doctor_says_when_it_was_turned_off(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CHECK", "0")
    assert "disabled" in _doctor_row()["detail"]


@pytest.mark.voice_check   # a real serve with the real setting: it loads the model, heavy
def test_serve_loads_the_model_and_says_so(tmp_path):
    """The model never loading in production would look like nothing at all: every test here installs its own."""
    import socket
    import subprocess
    import sys
    import urllib.request

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    root = os.path.join(os.path.dirname(__file__), "..")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=str(tmp_path), COMMAND_BRIDGE_TTS="sapi", CUDA_VISIBLE_DEVICES="",
               COMMAND_BRIDGE_ENV_FILE=str(tmp_path / "no-such.env"))
    proc = subprocess.Popen([sys.executable, os.path.join(root, "bin", "command-bridge-run.py"), "serve",
                             "--port", str(port), "--token", "probe"],
                            cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                            start_new_session=os.name != "nt")   # its own group, so _kill_tree's killpg reaches all of it
    try:
        described = None
        for _ in range(240):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/status?token=probe", timeout=2) as r:
                    described = json.loads(r.read()).get("voice_check")
                if described and described.get("available"):
                    break
            except OSError:
                pass
            time.sleep(0.25)
        assert described and described["available"] is True, described
    finally:
        # live's tree kill: taskkill on Windows, its process group elsewhere. A bare taskkill raised on Linux
        # (no such program) and left the server running (cloud run).
        live._kill_tree(proc)


# ============================================================ the contract


@pytest.mark.voice_check   # the real default, "1": light, no load
def test_the_setting_is_registered_with_its_reason():
    row = next(s for s in config.SETTINGS if s["key"] == "COMMAND_BRIDGE_VOICE_CHECK")
    assert "energy" in row["what"]
    assert row["resolve"]() == "1"


def test_describe_says_which_field_a_reply_acts_on():
    """`user_speaking: true` beside `finished: true` on a `--reply` return reads like a contradiction."""
    field = cli.DESCRIBE["commands"]["watch"]["returns"]["user_speaking"]
    assert "--reply" in field and "ACT ON `finished`" in field


def test_describe_tells_an_agent_what_refuses_and_where_it_is_stamped():
    described = json.dumps(cli.DESCRIBE)
    assert "voice_check" in described
    assert "reply_held" in described
    assert "say_refused" in described
