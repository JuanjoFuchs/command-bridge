"""A CLI mute after his page went quiet keeps what he already said, and nothing after it.

Found 2026-11-07 beside the restart gap: once his frames go stale, `talking` reads him as stopped, so the CLI
mute's `he_is_speaking` refusal lets the mute through, and `_apply_mute` discards the open utterance: his words,
never logged. The mute now closes and logs them first, the way the shutdown does (frames stopping means speech
stopped), and still keeps nothing that arrives after it. A mute while his frames are still arriving is refused,
as before (`test_voicecheck_keeps_his_words`).

Real `serve` on a real socket with his audio; fixtures from `test_restart_flushes_his_words`.
"""
import asyncio
from typing import Any

import pytest

from tests.test_restart_flushes_his_words import (
    CORPUS,
    STALE_S,
    TOKEN,
    _open_page,
    _run,
    _stop_and_wait_down,
    his_words_held_open,
    noise_held_open,
)
from tests.test_voicecheck_keeps_his_words import his_words, logged_his_words, replay, stream

pytestmark = [pytest.mark.skipif(not CORPUS, reason="needs COMMAND_BRIDGE_VOICE_CORPUS: his audio isn't in the repo"),
              pytest.mark.voice_check]   # the corpus Server, a real serve with the check on: heavy


async def _mute(http: Any, server: Any) -> tuple[int, dict]:
    """As an agent would: a `he_is_speaking` refusal is retried until it clears. Since the server closes a
    stale utterance itself (test_finished_means_logged), his words can still be transcribing when the mute
    lands, and that is speech the mute must not cut."""
    deadline = asyncio.get_running_loop().time() + 30
    while True:
        async with http.post(f"{server.base}/mute?token={TOKEN}", json={"value": True}) as r:
            status, body = r.status, await r.json()
        if status != 409 or asyncio.get_running_loop().time() > deadline:
            return status, body
        await asyncio.sleep(0.25)


async def _wait_for_turns(server: Any, n: int, timeout: float = 60.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while len(server.turns()) < n and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.2)


def test_a_cli_mute_after_his_page_went_quiet_logs_what_he_said_and_nothing_after(tmp_path, no_stale_closer):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        await asyncio.sleep(STALE_S)
        seen["status"], seen["reply"] = await _mute(http, server)
        await _wait_for_turns(server, 1)
        seen["before"] = server.turns()
        if not seen["before"]:                      # asserted below; a page unread for a minute is dropped
            await _stop_and_wait_down(http, ws, server, True)
            return
        # Muted now: he speaks again, and none of it may be kept, through the restart either.
        await stream(ws, replay.room(1.0))
        await stream(ws, his_words())
        await stream(ws, replay.room(2.0))
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, his_words_held_open, scenario)
    try:
        assert seen["status"] == 200 and seen["reply"]["muted"] is True, seen
        # The stale closer is off: the mute closed them, and says so.
        assert [f["session"] for f in seen["reply"].get("flushed", [])] == ["main"], seen["reply"]
        assert len(seen["before"]) == 1 and logged_his_words(seen["before"]), seen["before"]
        assert len(server.turns()) == 1, server.turns()
    finally:
        server.stop()

    # The next process comes back muted and has nothing of his to log.
    again = _run(tmp_path, _open_page, lambda http, ws, s: _stop_and_wait_down(http, ws, s, True))
    try:
        assert len(again.turns()) == 1, again.turns()
    finally:
        again.stop()


async def _quiet_page(ws: Any) -> None:
    await _open_page(ws)
    await stream(ws, replay.room(2.0))


@pytest.mark.parametrize("prelude", [_quiet_page, noise_held_open], ids=["nothing-open", "noise-only"])
def test_a_cli_mute_with_none_of_his_words_open_logs_nothing(tmp_path, prelude):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        await asyncio.sleep(STALE_S)
        seen["status"], seen["reply"] = await _mute(http, server)
        await asyncio.sleep(15)                     # long enough for any close to be transcribed and logged
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, prelude, scenario)
    try:
        assert seen["status"] == 200 and seen["reply"]["muted"] is True, seen
        assert server.turns() == [], server.turns()
    finally:
        server.stop()
