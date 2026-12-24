"""`finished` means his words are logged and readable, even when his page went quiet mid-sentence.

Found 2026-11-07 beside the restart, mute and switch gaps: once his frames go stale, the snapshot hides his open
utterance (`frames_stale`), so `watch --reply` answered `finished: true` with no turns and `say` spoke, while his
sentence sat unlogged in the buffer: an agent could reply before reading what he said. Staleness exists so a dead
page can't hang a wait, so the fix is not to wait on the page: the server closes a stale open utterance itself,
the same close the mute, the switch and the shutdown use, before the snapshot stops counting it, and `finished`
and his turn arrive together.

Real `serve` on a real socket with his audio, and the real CLI against it; fixtures from
`test_restart_flushes_his_words`.
"""
import asyncio
import json
import os
import sys
import time
from typing import Any

import pytest

from tests.test_restart_flushes_his_words import (
    CORPUS,
    STALE_S,
    _open_page,
    _run,
    _stop_and_wait_down,
    his_words_held_open,
    noise_held_open,
)
from tests.test_voicecheck_keeps_his_words import ROOT, logged_his_words, replay, stream

pytestmark = [pytest.mark.skipif(not CORPUS, reason="needs COMMAND_BRIDGE_VOICE_CORPUS: his audio isn't in the repo"),
              pytest.mark.voice_check]   # the corpus Server, a real serve with the check on: heavy

CLI_TIMEOUT_S = 60.0
"""Far past anything here: a CLI call still running at this point counts as hung."""


async def cli(server: Any, *argv: str) -> tuple[dict, float]:
    """The real `command-bridge` against the isolated server, off the event loop: (result, seconds it took)."""
    env = dict(os.environ, COMMAND_BRIDGE_DIR=server.dir,
               COMMAND_BRIDGE_ENV_FILE=os.path.join(server.dir, "no-such.env"))
    env.pop("COMMAND_BRIDGE_VOICE_CORPUS", None)
    if argv[0] == "watch":
        argv = (*argv, "--json")        # without it a watch prints plain lines
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        sys.executable, os.path.join(ROOT, "bin", "command-bridge-run.py"), *argv,
        cwd=ROOT, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), CLI_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        return {"hung": True}, time.monotonic() - t0
    return json.loads(out.decode("utf-8") or "{}"), time.monotonic() - t0


WIDE_EOU_MS = 8000
"""The quiet-page test's END_OF_UTTERANCE_MS: the say lands in the window between his frames stopping and the
server closing his sentence on every machine, so its refusal is asserted every run (at 1.5 s a fast machine
closed first and the check never ran)."""


def test_a_quiet_page_mid_sentence_finishes_with_his_turn_and_refuses_a_say_until_then(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_END_OF_UTTERANCE_MS", str(WIDE_EOU_MS))
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        t_quiet = time.monotonic()                         # his frames have stopped: the page went quiet
        seen["turns_at_say"] = server.turns()
        seen["say_before"], _ = await cli(server, "say", "--now", "one moment")
        seen["say_before_s"] = time.monotonic() - t_quiet
        # --all-turns: his audio carries no wake word, so the gate logs it unaddressed, and a plain watch
        # consumes that without returning it. What is asserted is that it is in the log and handed over.
        seen["watch"], seen["watch_s"] = await cli(server, "watch", "--reply", "--all-turns", "--since", "-1")
        seen["say_after"], _ = await cli(server, "say", "--now", "got it")
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, his_words_held_open, scenario)
    try:
        w = seen["watch"]
        assert not w.get("hung"), "a watch hung on a quiet page"
        assert w.get("finished") is True, w
        assert logged_his_words(w.get("turns") or []), ("finished, without the words he said", w)
        assert seen["watch_s"] < WIDE_EOU_MS / 1000 + 15, seen["watch_s"]
        # The say landed while his sentence was still open (the window held), and was refused: no reply over
        # words that weren't readable yet.
        assert seen["turns_at_say"] == [] and seen["say_before_s"] < WIDE_EOU_MS / 1000, seen
        assert seen["say_before"].get("spoke") is False, seen["say_before"]
        assert seen["say_after"].get("spoke") not in (False, None), seen["say_after"]
        assert len(server.turns()) == 1, server.turns()
    finally:
        server.stop()


def test_a_say_after_his_page_went_quiet_is_never_ahead_of_his_words(tmp_path):
    """The window the bug lived in (mizar's M1): his frames have stopped and the wait for them has let go. The
    say may be refused, or may speak once his turn is in the log. Before the server closed the sentence itself
    it spoke with nothing logged. Turning the stale closer off (COMMAND_BRIDGE_STALE_CLOSE_TICK_MS) brings that
    back, and this goes red."""
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        await asyncio.sleep(STALE_S)
        seen["say"], _ = await cli(server, "say", "--now", "one moment")
        seen["turns_when_answered"] = server.turns()
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, his_words_held_open, scenario)
    try:
        spoke = seen["say"].get("spoke") not in (False, None)
        assert not spoke or logged_his_words(seen["turns_when_answered"]), seen
    finally:
        server.stop()


async def _quiet_page(ws: Any) -> None:
    await _open_page(ws)
    await stream(ws, replay.room(2.0))


@pytest.mark.parametrize("prelude", [_quiet_page, noise_held_open], ids=["nothing-open", "noise-only"])
def test_a_dead_page_never_hangs_a_watch_or_a_say(tmp_path, prelude):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        await asyncio.sleep(STALE_S)
        seen["watch"], seen["watch_s"] = await cli(server, "watch", "--reply", "--since", "-1")
        seen["say"], _ = await cli(server, "say", "--now", "still here")
        await _stop_and_wait_down(http, ws, server, True)

    server = _run(tmp_path, prelude, scenario)
    try:
        assert not seen["watch"].get("hung") and seen["watch"].get("finished") is True, seen["watch"]
        assert not seen["watch"].get("turns"), seen["watch"]
        assert seen["watch_s"] < 15, seen["watch_s"]
        assert seen["say"].get("spoke") not in (False, None), seen["say"]
        assert server.turns() == [], server.turns()
    finally:
        server.stop()
