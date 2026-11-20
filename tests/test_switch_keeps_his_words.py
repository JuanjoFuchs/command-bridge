"""A session switch after his page went quiet logs his open sentence in the session he said it in.

Found 2026-11-07 beside the restart and mute gaps: once his frames go stale, `talking` reads him as stopped, so
the switch's `user_speaking` refusal lets it through, and his open sentence stays in the buffer of the session he
left. Nothing closes it there (a disconnect flushes the session the page shows), so it was logged late, or never,
or joined by whatever he said after switching back. magnus, 17:29: *"his open sentence must follow him."* It is
closed and logged in the session he spoke it in before the switch completes; a switch while his frames still
arrive is refused, as before (`test_voicecheck_keeps_his_words`).

Real `serve` on a real socket with his audio; fixtures from `test_restart_flushes_his_words`.
"""
import asyncio
from typing import Any

import pytest

from tests.test_restart_flushes_his_words import (
    CORPUS,
    NOISE_S,
    SR,
    STALE_S,
    TOKEN,
    _open_page,
    _run,
    _stop_and_wait_down,
    his_words_held_open,
)
from tests.test_voicecheck_keeps_his_words import (
    desk_noise,
    his_words,
    logged_his_words,
    replay,
    stream,
)

pytestmark = [pytest.mark.skipif(not CORPUS, reason="needs COMMAND_BRIDGE_VOICE_CORPUS: his audio isn't in the repo"),
              pytest.mark.voice_check]   # the corpus Server, a real serve with the check on: heavy


async def _switch(http: Any, server: Any, name: str) -> tuple[int, dict]:
    """As an agent would: a `user_speaking` refusal is retried until it clears. Since the server closes a stale
    utterance itself (test_finished_means_logged), his words can still be transcribing when the switch lands."""
    deadline = asyncio.get_running_loop().time() + 30
    while True:
        async with http.post(f"{server.base}/session?token={TOKEN}", json={"name": name}) as r:
            status, body = r.status, await r.json()
        if status != 409 or asyncio.get_running_loop().time() > deadline:
            return status, body
        await asyncio.sleep(0.25)


async def _turns_settle(server: Any, session: str, n: int, timeout: float = 25.0) -> list[dict]:
    deadline = asyncio.get_running_loop().time() + timeout
    while len(server.turns(session)) < n and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.2)
    return server.turns(session)


def test_a_switch_after_his_page_went_quiet_logs_his_sentence_where_he_said_it(tmp_path, no_stale_closer):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        await asyncio.sleep(STALE_S)
        seen["status"], seen["reply"] = await _switch(http, server, "other")
        seen["main"] = await _turns_settle(server, "main", 1)
        # He goes on in the session he switched to: its own turn, never joined to the one before.
        await stream(ws, replay.room(1.0))
        await stream(ws, his_words())
        await stream(ws, replay.room(3.0))
        seen["other"] = await _turns_settle(server, "other", 1)
        # And back: nothing of his was left behind for the room to close.
        seen["back"] = await _switch(http, server, "main")
        await stream(ws, replay.room(3.0))
        await asyncio.sleep(5)
        seen["main_after"], seen["other_after"] = server.turns("main"), server.turns("other")
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, his_words_held_open, scenario)
    try:
        assert seen["status"] == 200, seen
        # The stale closer is off: the switch closed it, in main, and says so.
        assert [f["session"] for f in seen["reply"].get("flushed", [])] == ["main"], seen["reply"]
        said_until = 2.0 + his_words().size / SR + NOISE_S
        assert len(seen["main"]) == 1 and logged_his_words(seen["main"]), seen["main"]
        assert seen["main"][0]["t_end"] <= said_until + 1.0, (seen["main"], said_until)
        assert len(seen["other"]) == 1 and logged_his_words(seen["other"]), seen["other"]
        assert seen["back"][0] == 200, seen["back"]
        assert seen["main_after"] == seen["main"] and seen["other_after"] == seen["other"], seen
        assert server.turns("main") == seen["main"], server.turns("main")   # and the stop found nothing either
    finally:
        server.stop()


def test_a_restart_logs_his_open_sentence_in_the_session_the_page_shows(tmp_path, no_stale_closer):
    """One segmenter serves every session, so the stop's close must log in the ACTIVE one, not the first hosted
    (the restart fix of a15eb1b handed it every session, and main came first)."""
    seen: dict[str, Any] = {}

    async def in_other(ws):
        await _open_page(ws)

    async def scenario(http, ws, server):
        seen["to_other"] = await _switch(http, server, "other")
        await stream(ws, replay.room(2.0))
        await stream(ws, his_words())
        await stream(ws, desk_noise(NOISE_S))
        await asyncio.sleep(STALE_S)
        seen["reply"] = await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, in_other, scenario)
    try:
        assert seen["to_other"][0] == 200, seen
        assert [f["session"] for f in seen["reply"].get("flushed", [])] == ["other"], seen["reply"]
        other = server.turns("other")
        assert len(other) == 1 and logged_his_words(other), other
        assert server.turns("main") == [], server.turns("main")
    finally:
        server.stop()


def test_a_switch_with_nothing_open_moves_and_logs_nothing(tmp_path):
    seen: dict[str, Any] = {}

    async def quiet(ws):
        await _open_page(ws)
        await stream(ws, replay.room(2.0))

    async def scenario(http, ws, server):
        await asyncio.sleep(STALE_S)
        seen["status"], seen["reply"] = await _switch(http, server, "other")
        await asyncio.sleep(5)
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, quiet, scenario)
    try:
        assert seen["status"] == 200 and seen["reply"].get("active") == "other", seen
        assert "flushed" not in seen["reply"], seen["reply"]
        assert server.turns("main") == [] and server.turns("other") == []
    finally:
        server.stop()
