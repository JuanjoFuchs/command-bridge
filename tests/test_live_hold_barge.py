"""A barge on the first frames of a fresh burst (barge_buf carried over from an earlier burst) while clip B waits
for the clip lock. B must not play over him when it gets the lock, and must play once his turn closes.

Written by the fourth verifier of the live-hold release (2026-11-17), which proved the barge fires before the
server's speech detector opens, so `reply_held()` read False while he was talking and the parked B went out. The
fix: a barge sets `barge_open`, and until his turn closes nothing but that close releases the live hold.
Drives the real `_on_audio` -> `_maybe_barge` path; the voiceprint is stubbed as in test_lane_hold.py."""
import asyncio

import numpy as np
import pytest

from command_bridge import server


class _Sock:
    def __init__(self):
        self.headers, self.blobs = [], []

    async def send_json(self, p):
        self.headers.append(p)

    async def send_bytes(self, d):
        self.blobs.append(d)


@pytest.fixture
def st(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    s = server.TunnelState("t", token=None, gate_enabled=False)
    s.lanes = server.lanes_mod.LaneRegistry("magnus")
    s.lanes.add("codex")
    s.lanes.switch("magnus")
    s.channel_open = True
    s.cues_enabled = False
    s.consumed_cursor = -1
    s.lane_consumed = {}
    sock = _Sock()
    s.clients.add(sock)
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode() * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    monkeypatch.setattr(type(s.embedder), "available", property(lambda _self: True))
    monkeypatch.setattr(s.embedder, "embed", lambda _x: [0.1] * 192)
    monkeypatch.setattr(server.voiceprint, "match", lambda _e: ("me", 0.99))
    monkeypatch.setattr(server.config, "barge_in_enabled", lambda: True)
    monkeypatch.setattr(server.config, "barge_in_threshold", lambda: 0.15)
    return s, sock


def texts(sock):
    return [h.get("text") for h in sock.headers if h.get("type") == "audio_header"]


@pytest.mark.parametrize("more_frames", [0, 15, 50])
def test_parked_clip_after_barge(st, more_frames):
    s, sock = st
    log = {}

    async def drive():
        await server._speak(s, "A", None, lane="magnus")
        s.speaking_lane = "magnus"
        await s._clip_lock.acquire()                     # A's stream still holds the lock
        b = asyncio.create_task(server._speak(s, "B", None, lane="magnus"))
        for _ in range(500):
            if any(c.get("sent") is False for c in s.lane_inflight.get("magnus", [])):
                break
            await asyncio.sleep(0.01)
        log["b_unsent"] = [c.get("sent") for c in s.lane_inflight.get("magnus", [])]
        need = int(server.config.TARGET_SR * server.config.BARGE_IN_MIN_MS / 1000)
        s.user_speaking = True
        s.capturing = True
        s.barge_buf = np.zeros(need - 320, dtype=np.float32)   # carried over from an earlier burst
        t = np.arange(320) / 16000.0
        frame = (np.sin(2 * np.pi * 220 * t) * 0.3 * 32767).astype(np.int16).tobytes()
        loop = asyncio.get_running_loop()
        await server._on_audio(s, frame, loop)
        log["barges"] = s.barges
        for _ in range(more_frames):
            await server._on_audio(s, frame, loop)
        log["speaking_now"] = s.speaking_now()
        log["verdict"] = s.voice_check.verdict(s.buffer)
        log["reply_held"] = s.reply_held()
        log["talking_amp"] = s.talking()
        sock.headers.clear()
        s._clip_lock.release()
        await b
        log["after"] = texts(sock)
        log["held"] = [c["header"].get("text") for c in s.lane_held.get("magnus", [])]

    asyncio.run(drive())
    assert log["barges"] == 1
    assert "B" not in log["after"], f"B played over him: {log}"
    assert log["held"] == ["B"]
    s.user_speaking = False
    asyncio.run(server._release_live_hold(s, "turn_end"))      # his turn closes
    assert texts(sock) == ["B"], "and once it has, B plays"
