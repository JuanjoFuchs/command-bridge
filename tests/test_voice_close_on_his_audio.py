"""His turn reaches the agent while the desk noise goes on: a real `serve` and the real CLI, on his audio.

The stubbed rules are `test_close_on_his_voice`. Under tool taps his words used to take over 69 s to arrive.
"""
import asyncio
from typing import Any

import pytest

from tests.test_finished_means_logged import cli
from tests.test_restart_flushes_his_words import CORPUS, _open_page, _run, _stop_and_wait_down
from tests.test_voicecheck_keeps_his_words import (
    desk_noise,
    his_words,
    logged_his_words,
    replay,
    stream,
)

pytestmark = [pytest.mark.skipif(not CORPUS, reason="needs COMMAND_BRIDGE_VOICE_CORPUS: his audio isn't in the repo"),
              pytest.mark.voice_check]   # the corpus Server, a real serve with the check on: heavy


@pytest.fixture(autouse=True)
def _voice_close_on(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CLOSE", "1")


async def _his_words_then_the_page(ws: Any) -> None:
    await _open_page(ws)
    await stream(ws, replay.room(2.0))
    await stream(ws, his_words())


def test_his_turn_reaches_a_watch_while_the_noise_goes_on(tmp_path):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        # A page's pace: the watch runs on the wall clock, and this has to outlast it.
        noise = asyncio.create_task(stream(ws, desk_noise(20.0), as_a_page=True))
        seen["watch"], seen["watch_s"] = await cli(server, "watch", "--all-turns", "--since", "-1")
        seen["noise_was_going"] = not noise.done()
        await noise
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, _his_words_then_the_page, scenario)
    try:
        assert not seen["watch"].get("hung"), seen["watch"]
        assert logged_his_words(seen["watch"].get("turns") or []), seen["watch"]
        assert seen["noise_was_going"], ("the watch waited out the noise", seen["watch_s"])
    finally:
        server.stop()


def test_a_long_pause_over_noise_splits_his_turn_and_keeps_his_words(tmp_path):
    async def scenario(http, ws, server):
        await stream(ws, desk_noise(6.0))
        await stream(ws, his_words())
        await stream(ws, desk_noise(6.0))
        await asyncio.sleep(3)
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, _his_words_then_the_page, scenario)
    try:
        turns = server.turns()
        spoken = [t for t in turns if logged_his_words([t])]
        assert len(spoken) == 2, turns
    finally:
        server.stop()
