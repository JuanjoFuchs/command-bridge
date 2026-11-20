"""Muting and unmuting by voice (spec 064), with muted still meaning nothing he says is kept.

JJ, 2026-10-28 16:53: "I would like to be able to mute you and unmute you by talking. I would like to
say 'hey Magnus, mute' or 'hey Magnus, unmute'." 16:55: "the only thing you have to listen for while
muted is hey Magnus unmute."

The tension with 7eb12c1 (a muted server drops every frame) is resolved like this. While muted, audio
goes to a SEPARATE segmenter and nowhere else: not the WAV failsafe, not the turn segmenter, not
partials, not the kept empty-transcript audio, not the log. A finished muted utterance longer than
MUTE_CMD_MAX_S, longer than the phrase can take to say, is dropped without the recogniser ever
running. A short one is recognised in memory and matched against the whole phrase "hey <lane>
unmute". A match unmutes and is recorded as a command event; anything else is discarded on the spot.

These run the real `_on_audio` with a counting recogniser, so "not recognised" is a count, not a hope.
"""
import asyncio
import os

import numpy as np
import pytest

from command_bridge import config, server, store, voice_mute

# --------------------------------------------------------------------------------- the matcher
NAMES = ["magnus", "vela", "dexter"]


@pytest.mark.parametrize("text, lane", [
    ("Hey Magnus, unmute.", "magnus"), ("hey magnus unmute", "magnus"), ("Hey, Magnus. Un-mute!", "magnus"),
    ("hey magnus un mute", "magnus"), ("Hey Magnus on mute", "magnus"), ("ok vela unmute", "vela"),
    ("Hey Magnes, unmute.", "magnus"),                     # dictation near-miss on the name
    ("Hey Magnus, listen.", "magnus"), ("hey vela listen", "vela"),   # his second phrase (16:55)
])
def test_unmute_phrase_matches(text, lane):
    assert voice_mute.unmute_target(text, NAMES) == lane


@pytest.mark.parametrize("text", [
    "so I said hey magnus unmute and it didn't work", "unmute", "hey magnus", "hey magnus, unmute the tv please",
    "hey bob unmute", "hey magnus mute", "",
])
def test_anything_else_is_not_an_unmute(text):
    assert voice_mute.unmute_target(text, NAMES) is None


# "a" as the greeting is the recogniser mishearing "hey" (turn 16986). It is also an ordinary word, so a
# near-miss after it is a sentence: mizar, 2026-11-09, "a vegan listen" hit vega on his voiceprint only.
A_NAMES = NAMES + ["vega"]


@pytest.mark.parametrize("text, lane", [
    ("A Magnus unmute.", "magnus"), ("a vega listen", "vega"), ("A vela, un-mute.", "vela"),
])
def test_a_as_the_greeting_takes_an_exact_lane_name(text, lane):
    assert voice_mute.unmute_target(text, A_NAMES) == lane


@pytest.mark.parametrize("text", ["A vegan, listen.", "a vegan unmute", "a magnes unmute", "a velar listen"])
def test_a_as_the_greeting_never_takes_a_near_miss_unmute(text):
    assert voice_mute.unmute_target(text, A_NAMES) is None


def test_a_as_the_greeting_takes_an_exact_name_to_mute_and_no_near_miss():
    assert voice_mute.mute_target("a vega mute", A_NAMES) == "vega"
    assert voice_mute.mute_target("a vegan mute", A_NAMES) is None


@pytest.mark.parametrize("text, lane", [("Hey vegan, listen.", "vega"), ("hey magnes unmute", "magnus"),
                                        ("ok velar listen", "vela")])
def test_every_real_greeting_keeps_its_near_miss(text, lane):
    assert voice_mute.unmute_target(text, A_NAMES) == lane


def test_the_miss_stamp_does_not_count_a_near_miss_after_a_as_the_name():
    # The stamp is how we learn why an unmute missed; "name: true" here would point at the wrong part.
    assert voice_mute.unmute_miss("a vegan listen", A_NAMES)["name"] is False
    assert voice_mute.unmute_miss("a vega please listen", A_NAMES)["name"] is True
    assert voice_mute.unmute_miss("hey vegan please listen", A_NAMES)["name"] is True


@pytest.mark.parametrize("text, lane", [("Hey Magnus, mute.", "magnus"), ("hey vela mute", "vela")])
def test_mute_phrase_matches(text, lane):
    assert voice_mute.mute_target(text, NAMES) == lane


@pytest.mark.parametrize("text", ["Hey Magnus and Mute.", "hey magnus end mute", "Hey Magnus, an mute.", "hey vela and mute"])
def test_unmute_as_the_recogniser_writes_it(text):
    """JJ, 2026-11-18 12:37:24-52 (via magnus): 'I said Hey Magnus unmute four times. The first three while the microphone
    was muted and nothing happened ... it reached you as end mute.' Turn 23689 is 'Hey Magnus and Mute.'; the three muted
    tries were stamped voice_unmute_missed, greeting and name heard, no verb, four words each. Each is unmute, not mute."""
    names = NAMES
    assert voice_mute.unmute_target(text, names) is not None
    assert voice_mute.mute_target(text, names) is None
    assert voice_mute.unmute_miss(text, names)["verb"] is True


@pytest.mark.parametrize("text", ["hey magnus unmute", "can you mute the tv", "hey magnus mute it later", "hey magnus and"])
def test_mute_is_not_unmute_or_a_sentence(text):
    assert voice_mute.mute_target(text, NAMES) is None


# ----------------------------------------------------------------------------- the real path
@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    monkeypatch.setattr(config, "wake_name", lambda: "magnus")   # his wake name (the hermetic default is "assistant")
    st = server.TunnelState("m", token=None)
    st.embedder.model_path = str(tmp_path / "none.onnx")
    st.heard = []
    st.say_back = "pass the salt"

    def transcribe(samples):
        st.heard.append(len(samples))
        return st.say_back
    st.recognizer.transcribe = transcribe
    st.recognizer.try_transcribe = transcribe
    st.clients.add(object())
    st.capturing = True
    st.channel_open = True
    st.broadcasts = []

    async def fake_broadcast(_s, msg, **_kw):      # (`to=`: which sockets, the server's since the clip-receipts merge)
        st.broadcasts.append(msg)
    monkeypatch.setattr(server, "_broadcast_json", fake_broadcast)
    return st


def _speak_into(state, seconds):
    """A quiet room, then speech-like noise, then silence, in 20 ms frames as the page sends them."""
    rnd = np.random.RandomState(0)
    def pcm16(x):
        return (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
    room = pcm16(rnd.randn(int(config.TARGET_SR * 2.0)) * 0.001)
    speech = pcm16(rnd.randn(int(config.TARGET_SR * seconds)) * 0.2)
    silence = bytes(int(config.TARGET_SR * 2.0) * 2)
    step = int(config.TARGET_SR * 0.02) * 2

    async def go():
        loop = asyncio.get_running_loop()
        for chunk in (room, speech, silence):
            for i in range(0, len(chunk), step):
                await server._on_audio(state, chunk[i:i + step], loop)
        await asyncio.sleep(0.1)
    asyncio.run(go())


def _turn_texts(state):
    return [t["text"] for t in store.read_turns("m") if t.get("text")]


def _nothing_kept(tmp_path):
    wav = tmp_path / "m.wav"
    kept = tmp_path / "m.empty"
    return (not wav.exists() or wav.stat().st_size <= 44) and (not kept.exists() or not os.listdir(kept))


def test_a_muted_side_conversation_is_never_recognised_or_kept(state, tmp_path):
    state.muted = True
    _speak_into(state, seconds=6.0)                    # longer than any command phrase
    assert state.heard == [], "a long muted utterance must be dropped without running the recogniser"
    assert state.muted is True and _turn_texts(state) == []
    assert _nothing_kept(tmp_path), "muted audio must not reach the WAV failsafe or the kept-audio folder"
    assert not [b for b in state.broadcasts if b.get("type") in ("partial", "turn")]


def test_a_short_muted_remark_is_discarded(state, tmp_path):
    state.muted = True
    state.say_back = "pass the salt"
    _speak_into(state, seconds=1.4)
    assert len(state.heard) == 1                       # recognised in memory, once
    assert state.muted is True and _turn_texts(state) == [] and _nothing_kept(tmp_path)
    assert not [b for b in state.broadcasts if b.get("type") in ("partial", "turn")]


def test_a_near_name_after_a_stays_muted_and_keeps_nothing(state, tmp_path):
    state.lanes.add("vega")
    state.muted = True
    state.say_back = "A vegan, listen."
    _speak_into(state, seconds=1.4)
    assert len(state.heard) == 1
    assert state.muted is True and _turn_texts(state) == [] and _nothing_kept(tmp_path)


def test_a_exact_name_after_a_still_unmutes(state):
    state.lanes.add("vega")
    state.muted = True
    state.say_back = "A vega, listen."
    _speak_into(state, seconds=1.4)
    assert state.muted is False


def test_hey_magnus_unmute_while_muted_unmutes(state, tmp_path):
    state.muted = True
    state.say_back = "Hey Magnus, unmute."
    _speak_into(state, seconds=1.4)
    assert state.muted is False
    assert {"type": "muted", "value": False} in state.broadcasts
    assert _turn_texts(state) == [], "the command is not a turn"
    # After the unmute the room is ordinary unmuted audio, so the failsafe WAV may start. The phrase
    # itself, said while muted, must not be in it: nothing at speech level.
    import wave
    wav = tmp_path / "m.wav"
    if wav.exists():
        with wave.open(str(wav)) as w:
            x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
        assert x.size == 0 or np.abs(x).max() < 0.05, "the muted phrase reached the WAV failsafe"
    kept = tmp_path / "m.empty"
    assert not kept.exists() or not os.listdir(kept)


@pytest.mark.parametrize("speaker, sim, unmuted", [("JJ", 0.9, True), ("someone", 0.9, False), ("JJ", 0.1, False)])
def test_only_his_voice_unmutes_when_his_voiceprint_is_there(state, monkeypatch, speaker, sim, unmuted):
    """A stranger saying the exact phrase near his mic does not unmute him (magnus, 17:10)."""
    monkeypatch.setattr(config, "owner_name", lambda: "JJ")
    monkeypatch.setattr(type(state.embedder), "available", property(lambda self: True))
    monkeypatch.setattr(state.embedder, "embed", lambda _s, *a, **k: np.ones(4, dtype=np.float32))
    monkeypatch.setattr(server.voiceprint, "match", lambda _e, *a, **k: (speaker, sim))
    state.muted = True
    state.say_back = "Hey Magnus, unmute."
    _speak_into(state, seconds=1.4)
    assert state.muted is (not unmuted), (speaker, sim)


def test_hey_magnus_mute_while_unmuted_mutes_and_is_not_a_turn(state):
    state.say_back = "Hey Magnus, mute."
    _speak_into(state, seconds=1.4)
    assert state.muted is True
    assert {"type": "muted", "value": True} in state.broadcasts
    assert _turn_texts(state) == []


def test_the_cli_mutes_and_unmutes_and_says_so(tmp_path):
    """`command-bridge mute` / `unmute` against a real `serve` on a free port (this test's own
    COMMAND_BRIDGE_DIR, per conftest): each prints the state, and /status agrees."""
    import json
    import socket
    import subprocess
    import sys
    import time
    import urllib.request
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "command_bridge", "serve", "--port", str(port),
                             "--token", "probe", "--no-wake-gate"], cwd=repo,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        end = time.monotonic() + 60
        while time.monotonic() < end:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5)
                break
            except Exception:
                time.sleep(0.1)

        def run(*a):
            return json.loads(subprocess.run([sys.executable, "-m", "command_bridge", *a], cwd=repo,
                                             capture_output=True, text=True, timeout=60).stdout)

        def status():
            return json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/status?token=probe", timeout=5))
        r = run("mute", "--lane", "magnus")
        assert r["muted"] is True and r["previous"] is False and status()["muted"] is True, r
        r = run("unmute", "--lane", "magnus")
        assert r["muted"] is False and r["previous"] is True and status()["muted"] is False, r
        # AND THE PAGE SHOWS IT: a mute from outside (voice or CLI) is adopted by an open page, which
        # does not tell it back (that would loop, or undo it).
        pw = pytest.importorskip("playwright.sync_api")
        with pw.sync_playwright() as p:
            try:
                b = p.chromium.launch()
            except Exception as exc:  # noqa: BLE001 — playwright without its browser (a CI runner): skip, as elsewhere
                pytest.skip(f"no chromium: {exc}")
            pg = b.new_page()
            pg.goto(f"http://127.0.0.1:{port}/?token=probe")
            pg.wait_for_function("window.__voiceTunnel && window.__voiceTunnel.connected", timeout=20000)
            pg.wait_for_timeout(800)
            run("mute", "--lane", "magnus")
            pg.wait_for_function("cbShell.state.muted === true", timeout=10000)
            assert pg.frame_locator("#ui").locator("#mute").get_attribute("aria-checked") == "true"
            run("unmute", "--lane", "magnus")
            pg.wait_for_function("cbShell.state.muted === false", timeout=10000)
            pg.wait_for_timeout(800)
            assert status()["muted"] is False, "the page echoed a stale mute back"
            b.close()
    finally:
        subprocess.run([sys.executable, "-m", "command_bridge", "stop"], cwd=repo, capture_output=True, timeout=60)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_a_mute_from_the_page_or_app_is_stamped_with_its_time(state, monkeypatch):
    """magnus, 18:38, on a suspected leak: "Find the exact time of that mute event in the log." There was
    none: only voice and CLI mutes were stamped, so a mute from the page's switch or the app had to be
    dated from the segmenter's audio clock. Every mute change is stamped now, with where it came from."""
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: stamps.append((stage, kw)))

    class WS:  # the socket the page or app sent it on
        pass
    import json
    async def go():
        await server._on_control(state, json.dumps({"type": "muted", "value": True}), WS())
        await server._on_control(state, json.dumps({"type": "muted", "value": False}), WS())
    asyncio.run(go())
    muted = [kw for stage, kw in stamps if stage == "mute_changed"]
    assert [m["muted"] for m in muted] == [True, False], stamps


def test_unmuted_speech_is_still_a_turn(state):
    state.say_back = "pass the salt"
    _speak_into(state, seconds=1.4)
    assert _turn_texts(state) == ["pass the salt"]


# ------------------------------------------------------- JJ, 2026-11-09 09:54: "I was testing the unmute
# thing and it didn't work. I said it multiple times." The log couldn't say why.
def _stamps(monkeypatch):
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: stamps.append((stage, kw)))
    return stamps


def _misses(stamps):
    return [kw for stage, kw in stamps if stage == "voice_unmute_missed"]


@pytest.mark.parametrize("seconds", [2.2, 3.2])
def test_the_limit_measures_his_speech_not_the_silence_after_it(state, seconds):
    """The 1.5 s of silence that ends the utterance used to count, so anything over about 1.8 s of
    speech, "hey Magnus" and a pause and "unmute", was dropped without being recognised."""
    state.muted = True
    state.say_back = "Hey Magnus, unmute."
    _speak_into(state, seconds=seconds)
    assert state.muted is False


def test_over_the_limit_of_speech_is_still_never_recognised(state):
    state.muted = True
    _speak_into(state, seconds=5.4)
    assert state.heard == [] and state.muted is True


# JJ, 2026-11-14 11:39:14 (via magnus), on raising the cap from 3.5 s to 5 s: "I agree."
@pytest.mark.parametrize("seconds", [3.9, 4.8])
def test_a_slower_phrase_up_to_five_seconds_still_unmutes(state, seconds):
    state.muted = True
    state.say_back = "Hey Magnus, unmute."
    _speak_into(state, seconds=seconds)
    assert state.muted is False


def test_the_cap_is_the_five_seconds_he_agreed():
    assert config.MUTE_CMD_MAX_S == 5.0


@pytest.mark.parametrize("text, lane", [("A Magnus unmute.", "magnus"), ("a vela, listen", "vela")])
def test_the_recogniser_writing_hey_as_a_still_unmutes(text, lane):
    """Turn 16986 is how the recogniser wrote it: 'A Magnus unmute.'"""
    assert voice_mute.unmute_target(text, NAMES) == lane


@pytest.mark.parametrize("text", ["a magnus", "a magnus unmute the tv", "a dog unmute"])
def test_a_as_the_greeting_still_needs_the_whole_phrase(text):
    assert voice_mute.unmute_target(text, NAMES) is None


def test_a_muted_utterance_too_long_to_be_the_phrase_is_logged_as_a_miss(state, monkeypatch):
    stamps = _stamps(monkeypatch)
    state.muted = True
    _speak_into(state, seconds=6.0)
    [miss] = _misses(stamps)
    assert miss["reason"] == "too_long" and miss["speech_s"] > config.MUTE_CMD_MAX_S
    assert state.heard == []


def test_a_miss_says_which_part_failed_and_keeps_none_of_his_words(state, monkeypatch):
    stamps = _stamps(monkeypatch)
    state.muted = True
    state.say_back = "Hey Magnus, pass the salt."
    _speak_into(state, seconds=1.4)
    [miss] = _misses(stamps)
    assert miss["reason"] == "no_match"
    assert (miss["greeting"], miss["name"], miss["verb"], miss["words"]) == (True, True, False, 5)
    assert not {"pass", "salt"} & set(repr(stamps).lower().replace("'", " ").split()), stamps


def test_a_clean_unmute_is_not_a_miss(state, monkeypatch):
    stamps = _stamps(monkeypatch)
    state.muted = True
    state.say_back = "Hey Magnus, unmute."
    _speak_into(state, seconds=1.4)
    assert state.muted is False and _misses(stamps) == []
