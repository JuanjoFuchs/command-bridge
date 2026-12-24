"""A turn is logged in the session he said it in, whichever session had the first turn.

One microphone, one turn queue and one worker serve every session of the process, so each turn carries its own. The
real `_queue_turn`, its worker and `_emit`, on made-up sound; the recognizer is stood in for.
`test_switch_keeps_his_words` asks the same of a real `serve`, and needs recordings that aren't in the repository.
"""
import asyncio

import numpy as np
import pytest

from command_bridge import config, server, store

SR = config.TARGET_SR
said: dict[int, str] = {}


@pytest.fixture
def rooms(monkeypatch, tmp_path):
    """(main, other): two sessions of one process, the page on `main`."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_TURN_JOIN", "1")
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "claude")
    monkeypatch.setattr(config, "TURN_JOIN_LOOK_S", 0.01)
    main = server.TunnelState("main", token=None)
    other = server.TunnelState("other", token=None, hub=main.hub)
    main.hub.sessions.update(main=main, other=other)
    main.hub.active = "main"
    main.channel_open, main.muted = True, False
    main.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    monkeypatch.setattr(server.TunnelState, "frames_stale", lambda _s: False)
    monkeypatch.setattr(main.voice_check, "verdict", lambda _b: True)
    return main, other


def _close(state, text, at):
    """He finishes a sentence with the page on `state`'s session: closed there, and queued as the reader queues it."""
    samples = (0.05 * np.sin(np.arange(SR) / 9)).astype(np.float32)
    said[at] = text
    state.recognizer.transcribe = lambda s: said[round(float(s[0]))] if float(s[0]) >= 1 else text
    samples[0] = at                                       # (which sentence this is, for the stand-in)
    state.speech_pending += 1
    return server._queue_turn(state, (samples, float(at), at + 1.0), asyncio.get_running_loop(), None,
                              server._closed_turn(state))


def _logged():
    return {name: [t["text"] for t in store.read_turns(name)] for name in ("main", "other")}


def test_each_turn_is_logged_in_the_session_he_was_in(rooms):
    main, other = rooms

    async def go():
        for state, text, at in ((main, "One.", 10), (other, "Two.", 20), (other, "Three.", 30), (main, "Four.", 40)):
            main.hub.active = state.session
            await _close(state, text, at)
        await server._turns_settled(main)
    asyncio.run(go())
    assert _logged() == {"main": ["One.", "Four."], "other": ["Two.", "Three."]}


def test_turns_queued_on_both_sides_of_a_switch_each_go_home(rooms):
    main, other = rooms

    async def go():
        first = _close(main, "One.", 10)
        main.hub.active = "other"
        await asyncio.gather(first, _close(other, "Two.", 20))
        await server._turns_settled(other)
    asyncio.run(go())
    assert _logged() == {"main": ["One."], "other": ["Two."]}


@pytest.mark.parametrize("he_left", [False, True], ids=["he stayed", "he left"])
def test_a_turn_waits_for_the_rest_only_in_the_session_he_is_in(rooms, he_left):
    main, _other = rooms

    async def go():
        main.hub.active = "other" if he_left else "main"
        main.buffer._seen_speech = True                   # he is speaking again already
        await _close(main, "hey claude one.", 10)
        held, logged = main.held_turn is not None, _logged()
        main.buffer._seen_speech = False
        await server._turns_settled(main)
        return held, logged
    held, logged = asyncio.run(go())
    assert held == (not he_left) and logged["main"] == (["hey claude one."] if he_left else [])


@pytest.mark.parametrize("then", ["he speaks", "all turns are settled", "the server stops"])
def test_a_held_turn_is_never_joined_or_logged_in_another_session(rooms, then):
    main, other = rooms

    async def go():
        main.buffer._seen_speech = True
        await _close(main, "hey claude one and", 10)
        assert main.held_turn is not None, "fixture: the first turn waits for the rest"
        main.hub.active = "other"
        if then == "he speaks":
            main.buffer._seen_speech = False
            await _close(other, "hey claude two.", 12)               # close enough in time to be the rest of it
        elif then == "all turns are settled":
            await server._turns_settled(other)
        else:
            await server._log_held(asyncio.get_running_loop(), server._take_held(other))
        assert main.held_turn is None
    asyncio.run(go())
    assert _logged() == {"main": ["hey claude one and"], "other": ["hey claude two."] if then == "he speaks" else []}
    waits = {st.session: list(st.lane_awaiting_read.values()) for st in (main, other)}
    assert waits == {"main": [0], "other": [0] if then == "he speaks" else []}, "and its agent is told there"


@pytest.mark.parametrize("audio_stops", [False, True], ids=["he talks on", "his audio stops"])
def test_a_switch_waits_until_a_held_turn_is_in_the_log(rooms, monkeypatch, audio_stops):
    """Through the route, the one way to switch: never with a turn held, so its words are home before he is elsewhere."""
    main, _other = rooms
    seen = []

    class Request:
        app, headers, query, remote = {"state": main}, {}, {}, "127.0.0.1"

        async def json(self):
            return {"name": "other"}
    monkeypatch.setattr(server, "_check", lambda _r, _s: (True, ""))

    async def switch():
        status = (await server.handle_session_post(Request())).status       # type: ignore[arg-type]
        seen.append((status, main.hub.active, main.held_turn is not None, _logged()["main"]))
        return status

    async def go():
        main.buffer._seen_speech = True
        await _close(main, "hey claude one and", 10)
        if audio_stops:
            monkeypatch.setattr(server.TunnelState, "frames_stale", lambda _s: True)
        await switch()
        main.buffer._seen_speech = False
        for _ in range(300):
            await asyncio.sleep(0.01)
            if await switch() == 200:
                return
    asyncio.run(go())
    assert seen[0] == (409, "main", True, []), "refused, and nothing switched"
    assert seen[-1] == (200, "other", False, ["hey claude one and"]), "in the log before the page moved"
    assert _logged()["other"] == []


def test_the_end_of_a_turn_releases_what_waits_in_its_own_session(rooms, monkeypatch):
    main, other = rooms
    released = []

    async def release(state, why):
        released.append((state.session, why))
    monkeypatch.setattr(server, "_release_live_hold", release)

    async def go():
        await _close(main, "One.", 10)
        main.hub.active = "other"
        await _close(other, "Two.", 20)
    asyncio.run(go())
    assert released == [("main", "turn_end"), ("other", "turn_end")]
