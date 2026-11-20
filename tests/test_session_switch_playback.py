"""Spec 059 FR2 at the moment of SENDING (059-B review): the active session is re-checked when a clip
goes out, not only when `say` was accepted. Synthesis takes 1-6 s, and a main clip that started
before he switched to the public demo must not play in it; a demo clip that started before he
switched INTO the demo must not be left held on the lane he is on. And on a switch the page drops
what the session he left still had queued — the server keeps those clips to replay later."""
from __future__ import annotations

import asyncio
import time

from command_bridge import server


class _Page:
    """A connected page socket that records what it is sent."""

    def __init__(self) -> None:
        self.json: list[dict] = []
        self.bytes = 0

    async def send_json(self, payload):
        self.json.append(payload)

    async def send_bytes(self, data):
        self.bytes += 1

    def clips(self) -> list[str]:
        return [m.get("text", "") for m in self.json if m.get("type") == "audio_header" and not m.get("cue")]


def _two_sessions(monkeypatch, synth_s: float):
    monkeypatch.setenv("COMMAND_BRIDGE_TTS_STREAM", "0")
    monkeypatch.setenv("COMMAND_BRIDGE_CUES", "0")

    def slow(text, voice=None, speed=None, pause=None):
        time.sleep(synth_s)
        return b"\x00\x00" * 160, 16000

    monkeypatch.setattr(server.tts, "synthesize", slow)
    app = server.build_app("main", "tok")
    main = app["state"]
    demo = main.session_state("tinkerers")
    page = _Page()
    main.clients.add(page)
    main.channel_open = True
    main.cues_enabled = False
    return main, demo, page


def test_a_clip_synthesizing_when_he_leaves_is_held_not_played(monkeypatch):
    main, demo, page = _two_sessions(monkeypatch, synth_s=0.6)

    async def go():
        say = asyncio.create_task(server._speak(main, "main news", None))
        await asyncio.sleep(0.2)                    # synthesis is under way
        await server.switch_session(main, "tinkerers")
        return await say

    result = asyncio.run(go())

    assert "main news" not in page.clips(), "a main clip played in the demo session"
    assert result["delivered"] is False
    assert [c["header"]["text"] for c in main.lane_held.get(main.lanes.current, [])] == ["main news"]


def test_a_clip_synthesizing_when_he_arrives_plays(monkeypatch):
    main, demo, page = _two_sessions(monkeypatch, synth_s=0.6)

    async def go():
        say = asyncio.create_task(server._speak(demo, "demo hello", None))
        await asyncio.sleep(0.2)
        await server.switch_session(main, "tinkerers")
        return await say

    result = asyncio.run(go())

    assert result["delivered"] is True, result
    assert "demo hello" in page.clips()
    assert not demo.lane_held.get(demo.lanes.current)


def test_a_switch_hands_the_page_the_new_sessions_agents(monkeypatch):
    """JJ, 2026-10-21, in tinkerers: the page still showed main's five agent cards after the switch,
    because only `ready` or `lane` replace its lane list. A demo session must not show private agents."""
    main, demo, page = _two_sessions(monkeypatch, synth_s=0.0)
    main.lanes.add("rigel")
    asyncio.run(server.switch_session(main, "tinkerers"))
    lane_msgs = [m for m in page.json if m.get("type") == "lane"]
    assert lane_msgs, "no lane list sent on the switch"
    assert lane_msgs[-1]["lanes"] == list(demo.lanes.names)
    assert "rigel" not in lane_msgs[-1]["lanes"]
    # The hierarchy lands BEFORE the lanes, so the cards never paint ungrouped for a moment.
    types = [m.get("type") for m in page.json]
    assert "liaison" in types and types.index("liaison") < types.index("lane")


def test_a_switch_stops_the_left_sessions_clips_and_keeps_them(monkeypatch):
    main, demo, page = _two_sessions(monkeypatch, synth_s=0.0)

    async def go():
        out = await server._speak(main, "main report", None)
        assert out["delivered"] is True
        await server.switch_session(main, "tinkerers")
        # The page stops the clip it was playing and says so; that receipt must not retire it.
        stops = [m for m in page.json if m.get("type") == "stop_playback"]
        assert stops and stops[-1].get("reason") == "session_switch"
        await server._on_control(demo, '{"type": "played", "id": "%s", "cut": "session_switch"}'
                                 % out["id"], page)  # type: ignore[arg-type]
        held = [c["header"]["text"] for c in main.lane_held.get(main.lanes.current, [])]
        assert held == ["main report"]
        # …and nobody is told it was heard: it was not.
        assert not any(main.lane_played.values()) and not any(demo.lane_played.values())
        page.json.clear()
        await server.switch_session(main, "main")
        return page.clips()

    assert asyncio.run(go()) == ["main report"]
