"""A graceful stop never drops his open words, even when the page stopped sending frames.

Found 2026-11-07 by the builder of the page-paced restart test: his page stops sending mid-utterance with the
socket alive (a wedged or backgrounded tab), a restart is asked for, and after END_OF_UTTERANCE_MS with no frames
`frames_stale` hides the open utterance from `talking`, so the wait lets go; nothing is `speech_pending`, so the
drain doesn't hold; and on Windows `os.kill(SIGTERM)` is TerminateProcess, so the socket's `finally: _flush` never
runs. His words were never logged. magnus: *"a graceful restart must never drop his open words."*

And the other half, the privacy rule (the server is the only gate): the stop logs nothing he wouldn't have logged
by stopping normally: noise stays unlogged, and what arrives after a mute is never kept
(`test_mute_keeps_his_words`).

Real `serve` on a real socket with his audio, as in `test_voicecheck_keeps_his_words`, whose fixtures these share.
"""
import asyncio
import json
import time
from typing import Any

import pytest

from tests.test_voicecheck_keeps_his_words import (
    CORPUS,
    NOISE_S,
    SR,
    TOKEN,
    Server,
    desk_noise,
    his_words,
    logged_his_words,
    replay,
    stream,
    wait_up,
)

pytestmark = [pytest.mark.skipif(not CORPUS, reason="needs COMMAND_BRIDGE_VOICE_CORPUS: his audio isn't in the repo"),
              pytest.mark.voice_check]   # the corpus Server, a real serve with the check on: heavy

STALE_S = 3.0
"""Past END_OF_UTTERANCE_MS (1.5 s) + STALE_CLOSE_MARGIN_S (0.5 s), with a second of room for a server still working
through the last frames: no frames for this long and `frames_stale` reads him as stopped. At exactly 2.0 s a stop
landed on the boundary and read him as still talking."""


@pytest.fixture
def no_stale_closer(monkeypatch):
    """The server's stale close never runs (config.STALE_CLOSE_TICK_S at ten hours), so a stop, mute or switch
    after his page went quiet is the one that closes his open words: its backstop is tested on its own, and its
    reply must name what it flushed. With the closer on, it closes first (test_finished_means_logged)."""
    monkeypatch.setenv("COMMAND_BRIDGE_STALE_CLOSE_TICK_MS", str(10 * 3600 * 1000))


async def _open_page(ws: Any) -> None:
    await ws.send_json({"type": "hello", "sample_rate": SR})
    await ws.send_json({"type": "channel", "value": True})
    await ws.send_json({"type": "capturing", "value": True})
    await asyncio.sleep(0.3)


async def his_words_held_open(ws: Any) -> None:
    """Room, his words, then desk noise that keeps his utterance open: and then the page goes quiet."""
    await _open_page(ws)
    await stream(ws, replay.room(2.0))
    await stream(ws, his_words())
    await stream(ws, desk_noise(NOISE_S))


async def noise_held_open(ws: Any) -> None:
    """Room, then desk noise alone: an utterance is open and nobody spoke in it."""
    await _open_page(ws)
    await stream(ws, replay.room(2.0))
    await stream(ws, desk_noise(NOISE_S))


async def _ack_the_notice(ws: Any) -> None:
    """A page that has played "Restarting the server" the moment it arrives, so the notice holds nothing up."""
    while True:
        msg = await ws.receive()
        if msg.type.name in ("CLOSE", "CLOSING", "CLOSED", "ERROR"):
            return
        if isinstance(msg.data, str) and json.loads(msg.data).get("cue") == "shutdown":
            await ws.send_json({"type": "played", "id": "cue-shutdown"})
            return


async def _stop_and_wait_down(http: Any, ws: Any, server: Server, restart: bool) -> dict:
    """Ask for the stop, send no more frames, and wait for the process to go."""
    acking = asyncio.create_task(_ack_the_notice(ws))
    async with http.post(f"{server.base}/shutdown?token={TOKEN}", json={"restart": restart}) as r:
        reply = await r.json()
    deadline = time.monotonic() + 90
    while server.proc.poll() is None and time.monotonic() < deadline:
        await asyncio.sleep(0.2)
    acking.cancel()
    return reply


def _run(tmp_path, prelude, scenario) -> Server:
    aiohttp = pytest.importorskip("aiohttp")
    desk_noise(NOISE_S)                     # a build whose noise can't hold his words skips here, before a server
    server = Server(tmp_path)

    async def go() -> None:
        async with aiohttp.ClientSession() as http:
            await wait_up(http, server)
            async with http.ws_connect(f"{server.base}/ws?token={TOKEN}") as ws:
                if prelude is not None:
                    await prelude(ws)
                await scenario(http, ws, server)

    try:
        asyncio.run(go())
        server.proc.wait(timeout=120)
    except BaseException:
        server.stop()
        raise
    return server


@pytest.mark.parametrize("restart,stale_first", [(True, True), (True, False), (False, True)],
                         ids=["restart-after-the-page-went-quiet", "restart-as-the-page-goes-quiet",
                              "plain-stop-after-the-page-went-quiet"])
def test_a_stop_after_his_page_goes_quiet_logs_his_open_words_once(tmp_path, no_stale_closer, restart, stale_first):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        if stale_first:
            await asyncio.sleep(STALE_S)
        seen["reply"] = await _stop_and_wait_down(http, ws, server, restart)

    server = _run(tmp_path, his_words_held_open, scenario)
    try:
        turns = server.turns()
        assert len(turns) == 1 and logged_his_words(turns), turns
        if stale_first:
            # No frame would ever close them and the stale closer is off: the stop did, and says so.
            assert [f["session"] for f in seen["reply"].get("flushed", [])] == ["main"], seen["reply"]
    finally:
        server.stop()

    # The restart that follows has nothing of his left to log: no duplicate.
    again = _run(tmp_path, _open_page, lambda http, ws, s: _stop_and_wait_down(http, ws, s, True))
    try:
        assert len(again.turns()) == 1, again.turns()
    finally:
        again.stop()


def test_a_stop_over_an_open_noise_utterance_logs_nothing(tmp_path):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        await asyncio.sleep(STALE_S)
        seen["reply"] = await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, noise_held_open, scenario)
    try:
        assert server.turns() == [], "a stop turned desk noise into a turn"
    finally:
        server.stop()
