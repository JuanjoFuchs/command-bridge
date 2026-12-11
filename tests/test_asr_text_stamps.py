"""What the page showed him while he spoke, and what each piece heard, are stamped with their text.

He reported that the live text was sometimes right and the final turn wrong: the final is a second decode, of audio the
preview never saw. Nothing recorded the preview's text, so a day of turns could not say how often the two differ or
which was right against the kept audio. Now each preview sent to the page is stamped `asr_partial` with its text, and
each piece `asr_piece` with its text; the final's text is already on `turn_logged`. No model and no server.
"""
import asyncio
import types

import numpy as np
import pytest

from command_bridge import asr, config, server
from tests.test_asr_pieces import quiet, speak, tone

SR = config.TARGET_SR


@pytest.fixture
def stamps(monkeypatch):
    seen = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **f: seen.append({"stage": stage, **f}))
    return seen


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_COMMIT_PAUSE_MS", "600")
    monkeypatch.setenv("COMMAND_BRIDGE_ASR_COMMIT_MIN_S", "3.0")
    st = server.TunnelState("t", token=None, gate_enabled=False)
    st.buffer = asr.UtteranceBuffer(end_silence_ms=1500, grace_ms=0)
    st.embedder = types.SimpleNamespace(available=False)
    calls = []

    def transcribe(samples, piece=False):
        calls.append(piece)
        return f"part{len(calls)}."
    st.recognizer = types.SimpleNamespace(transcribe=transcribe, try_transcribe=lambda s: None)
    monkeypatch.setattr(config, "PARTIAL_INTERVAL_S", 0)
    return st


def test_each_piece_is_stamped_with_its_text(state, stamps):
    speak(state, tone(4.0), quiet(0.7), tone(2.0), quiet(1.6))
    pieces = [s for s in stamps if s["stage"] == "asr_piece"]
    assert pieces and pieces[0]["text"] == "part1." and pieces[0]["chars"] == len("part1.")


def test_each_preview_sent_to_the_page_is_stamped_with_its_text(state, stamps, monkeypatch):
    sent = []

    async def broadcast(st, msg):
        sent.append(msg)
    monkeypatch.setattr(server, "_broadcast_json", broadcast)
    monkeypatch.setattr(config, "PARTIAL_INTERVAL_S", 0.01)
    state.buffer = types.SimpleNamespace(speech_active=True, utterance_id=1, snapshot=lambda: np.ones(SR, np.float32),
                                         sr=SR)
    state.recognizer = types.SimpleNamespace(try_transcribe=lambda a: "who leads, who builds")
    monkeypatch.setattr(type(state), "voice_check", types.SimpleNamespace(never_voiced=lambda b: False),
                        raising=False)

    async def run():
        server._maybe_partial(state, asyncio.get_running_loop())
        for _ in range(20):
            await asyncio.sleep(0)
            if not state.partial_busy:
                break
    asyncio.run(run())
    assert sent == [{"type": "partial", "text": "who leads, who builds"}]
    rec = [s for s in stamps if s["stage"] == "asr_partial"]
    assert len(rec) == 1 and rec[0]["text"] == "who leads, who builds" and rec[0]["audio_s"] == 1.0
    assert rec[0]["buf_utt"] == 1, "the utterance it belongs to, since no turn id exists yet"


def _drive(state, monkeypatch, broadcast, prefix_pieces=None):
    """The real _maybe_partial with the buffer and recognizer stood in for (the verifier's probe)."""
    monkeypatch.setattr(server, "_broadcast_json", broadcast)
    monkeypatch.setattr(config, "PARTIAL_INTERVAL_S", 0.01)
    state.buffer = types.SimpleNamespace(speech_active=True, utterance_id=1, snapshot=lambda: np.ones(SR, np.float32),
                                         span=lambda upto: np.ones(SR // 2, np.float32), sr=SR)
    state.recognizer = types.SimpleNamespace(try_transcribe=lambda a: "tail words")
    monkeypatch.setattr(type(state), "voice_check", types.SimpleNamespace(never_voiced=lambda b: False), raising=False)
    if prefix_pieces is not None:
        state.pieces = types.SimpleNamespace(usable=lambda u: True, upto=123, texts=prefix_pieces)

    async def run():
        server._maybe_partial(state, asyncio.get_running_loop())
        for _ in range(20):
            await asyncio.sleep(0)
            if not state.partial_busy:
                break
    asyncio.run(run())


def test_a_preview_whose_send_fails_is_not_stamped(state, stamps, monkeypatch):
    """Stamped only once it reached the page: what he saw, not what was tried."""
    async def boom(st, msg):
        raise ConnectionResetError("page gone")
    _drive(state, monkeypatch, boom)
    assert [s for s in stamps if s["stage"] == "asr_partial"] == []


def test_a_preview_after_committed_pieces_counts_them_and_its_audio_is_the_tail(state, stamps, monkeypatch):
    async def ok(st, msg):
        pass
    _drive(state, monkeypatch, ok, prefix_pieces=["first piece.", "second piece."])
    rec = [s for s in stamps if s["stage"] == "asr_partial"]
    assert len(rec) == 1 and rec[0]["pieces"] == 2 and rec[0]["text"].startswith("first piece")
    assert rec[0]["audio_s"] == 0.5, "the tail decoded since the last piece, not the whole turn"


def test_a_preview_with_no_pieces_counts_zero(state, stamps, monkeypatch):
    async def ok(st, msg):
        pass
    _drive(state, monkeypatch, ok)
    rec = [s for s in stamps if s["stage"] == "asr_partial"]
    assert len(rec) == 1 and rec[0]["pieces"] == 0


def test_each_piece_carries_its_utterance(state, stamps):
    speak(state, tone(4.0), quiet(0.7), tone(2.0), quiet(1.6))
    pieces = [s for s in stamps if s["stage"] == "asr_piece"]
    assert pieces and all(isinstance(s.get("buf_utt"), int) for s in pieces)


# ---- end to end: the real audio path, the real timing log, the read script's pairing --------------------------------

def test_the_preview_and_the_final_join_through_the_real_path(monkeypatch, tmp_path):
    """No hand-made records: speech through _on_audio, the stamps the server writes, then asr_live_final.pair()."""
    import importlib.util
    import os

    from command_bridge import timing
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CHECK", "0")
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "0")
    monkeypatch.setattr(config, "PARTIAL_INTERVAL_S", 0.01)        # 0 would switch the preview off
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.channel_open = True                              # the orb on: a closed channel drops every frame first
    st.embedder = types.SimpleNamespace(available=False)
    st.recognizer = types.SimpleNamespace(transcribe=lambda s, piece=False: "Hey magnus, who leads, who builds?",
                                          try_transcribe=lambda s: "hey magnus who leads")

    async def drive():
        loop = asyncio.get_running_loop()
        for part in (quiet(1.0), tone(2.0), quiet(1.8)):
            pcm = (np.clip(part, -1, 1) * 32767).astype("<i2").tobytes()
            for i in range(0, len(pcm), 640):
                await server._on_audio(st, pcm[i:i + 640], loop)
                await asyncio.sleep(0)
        for _ in range(200):
            await asyncio.sleep(0.01)
            if st.speech_pending == 0 and getattr(st, "turn_queue", None) is not None and st.turn_queue.empty():
                break
    asyncio.run(drive())
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location("asr_live_final", os.path.join(root, "scripts", "asr_live_final.py"))
    assert spec and spec.loader
    lf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lf)
    from pathlib import Path
    rows = lf.pair(lf.read_records(Path(timing.path("t")), None, None))
    assert len(rows) == 1, rows
    assert rows[0]["preview"] == "hey magnus who leads" and rows[0]["final"].startswith("Hey magnus")
    assert rows[0]["kind"] == "final_longer"
