"""Muted means no audio reaches ASR, whichever client sends it, and no page can un-mute by connecting.

JJ (it was transcribed, which is the bug): "Hey, I am muted. Um in the UI, the
microphone shows muted. Why are you receiving me when I'm speaking?" Turns 16807-16809 were logged while
his phone showed muted. Two flaws together:
- the server never enforced mute: it trusted each client to stop sending frames;
- every page asserted ITS OWN mute on connect, default unmuted, including a read-only `?spectate` page
  (vela's check at 14:45:57). That un-muted the session; the phone app follows the server's mute and
  resumed sending audio, while his page kept showing muted (it never adopts a mute broadcast).

The server half runs the real `_on_audio`. The page half runs a real `serve` on a free port under the
test's own COMMAND_BRIDGE_DIR, and real Chromium pages; the live server is never touched.
"""
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import numpy as np
import pytest

from command_bridge import browser_low, config, server, store
from tests.no_chromium import no_chromium

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    st = server.TunnelState("m", token=None)
    st.embedder.model_path = str(tmp_path / "none.onnx")
    st.recognizer.transcribe = lambda _s: "this must never be logged"
    st.clients.add(object())
    st.capturing = True
    st.channel_open = True
    return st


def _speak_into(state, seconds=2.5):
    """A quiet room, then speech-like noise, then silence, in 20 ms frames as the page sends them.
    The room comes first so the adaptive noise floor sits where a real room keeps it."""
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
        await asyncio.sleep(0.05)
    asyncio.run(go())


def test_muted_audio_never_reaches_the_segmenter_or_the_log(state):
    state.muted = True
    _speak_into(state)
    assert not state.buffer.speech_active and not state.buffer.utterance_open
    assert [t for t in store.read_turns("m") if t.get("text")] == []


def test_unmuted_audio_still_becomes_a_turn(state):
    """The guard is mute, not a broken audio path: the same audio unmuted is a turn."""
    _speak_into(state)
    assert [t["text"] for t in store.read_turns("m") if t.get("text")] == ["this must never be logged"]


# ---------------------------------------------------------------- no page un-mutes by connecting

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def real():
    port = _free_port()
    proc = subprocess.Popen([sys.executable, "-m", "command_bridge", "serve", "--port", str(port),
                             "--token", "probe", "--no-wake-gate"],
                            cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.monotonic() + 60
    while time.monotonic() < end:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5)
            break
        except Exception:
            time.sleep(0.1)
    yield port
    subprocess.run([sys.executable, "-m", "command_bridge", "stop"], cwd=REPO, capture_output=True, timeout=60)
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()


def _status(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/status?token=probe", timeout=5) as r:
        return json.load(r)


def _mute(port):
    import aiohttp

    async def go():
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"http://127.0.0.1:{port}/ws?token=probe") as ws:
                await ws.send_str(json.dumps({"type": "muted", "value": True}))
                await asyncio.sleep(0.5)
    asyncio.run(go())


@pytest.mark.parametrize("query", ["spectate=1", "x=1"])   # a read-only page, and a page never started
def test_a_page_that_connects_never_unmutes_the_session(real, query):
    pw = pytest.importorskip("playwright.sync_api")
    _mute(real)
    assert _status(real)["muted"] is True
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        pg = b.new_page()
        pg.goto(f"http://127.0.0.1:{real}/?token=probe&{query}")
        pg.wait_for_timeout(3000)
        b.close()
    assert _status(real)["muted"] is True, "a page that connected un-muted the session"
