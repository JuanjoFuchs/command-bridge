"""Every `say` refusal leaves a stamp in the timing log, with its code and lane.

magnus, 2026-11-06: the refusals of his says at 11:41:15, 11:41:22 and 11:42:27 had to be dated from
`main.commands.jsonl` and his own report, because `say_requested` only fires for a say that was
accepted. A refusal is the one outcome that produces no audio, so without the stamp it leaves nothing.

Driven through the real `handle_say`, each refusal reached the way it is reached live.
"""
import asyncio
import json
import time
from typing import Any

import numpy as np
import pytest

from command_bridge import config, server, timing
from command_bridge import liaison as liaison_mod


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


class _Page:
    async def send_json(self, _payload):
        pass

    async def send_bytes(self, _data):
        pass


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    st = server.TunnelState("stamp", token=None, gate_enabled=True)
    st.consumed_cursor = -1
    st.clients.add(_Page())
    st.channel_open = True
    st.capturing = True
    monkeypatch.setattr(server.tts, "synthesize", lambda *a, **k: (b"\x00\x00" * 1000, 22050))
    return st


def _say(state, **body):
    req: Any = _Req(state, {"text": "answer", "async": True, **body})
    resp = asyncio.run(server.handle_say(req))
    return resp.status, json.loads(resp.text or "{}")


def _refusals(state):
    return [e for e in timing.read(state.session) if e.get("stage") == "say_refused"]


def _speak_at_it(state):
    """Past the confirm threshold of real energy, through the real segmenter."""
    rng = np.random.default_rng(0)
    room = (0.001 * rng.standard_normal(32000)).astype(np.float32)     # the floor sits where it does live
    tone = (0.3 * np.sin(2 * np.pi * 220.0 * np.arange(8000) / 16000)).astype(np.float32)
    audio = np.concatenate([room, tone])
    for i in range(0, audio.size, 320):
        state.buffer.feed(audio[i:i + 320])
        state.last_audio_at = time.monotonic()


def test_a_refusal_while_he_speaks_is_stamped_with_code_and_lane(state):
    _speak_at_it(state)
    status, payload = _say(state, lane=state.lanes.current)
    assert status == 428 and payload["code"] == config.SPEAKING_REFUSAL_CODE
    found = _refusals(state)
    assert len(found) == 1
    assert found[0]["code"] == config.SPEAKING_REFUSAL_CODE
    assert found[0]["lane"] == state.lanes.current
    assert found[0]["utterance_open"] is True, "and which signal refused it"
    assert found[0]["reply_held"] is True, "the answer the refusal actually read"


def test_a_stamp_tells_a_refusal_for_another_reason_from_a_reply_held(state):
    state.lanes.add("atlas")
    _say(state)
    assert _refusals(state)[0]["reply_held"] is False


def test_an_unread_refusal_is_stamped(state):
    server.store.append_turn("stamp", "you there?", 0.0, 1.0, addressed=True, lane=state.lanes.current)
    status, payload = _say(state)
    assert status == 428 and payload["code"] == "unread_turns", payload
    assert [(e["code"], e["lane"]) for e in _refusals(state)] == [("unread_turns", state.lanes.current)]


def test_no_lane_on_a_shared_session_is_stamped(state):
    state.lanes.add("atlas")
    status, payload = _say(state)
    assert status == 400 and payload["code"] == "no_lane"
    assert [e["code"] for e in _refusals(state)] == ["no_lane"]


def test_a_worker_refused_in_liaison_mode_is_stamped(state, monkeypatch):
    state.lanes.add("atlas")
    monkeypatch.setattr(liaison_mod, "is_worker", lambda _l, lane: lane == "atlas")
    monkeypatch.setattr(liaison_mod, "refusal",
                        lambda *_a: {"error": "no", "code": "liaison_mode", "spoke": False})
    status, payload = _say(state, lane="atlas")
    assert status == 409
    assert [(e["code"], e["lane"]) for e in _refusals(state)] == [("liaison_mode", "atlas")]


def test_a_stamp_that_fails_never_turns_a_refusal_into_a_500(state, monkeypatch):
    real = timing.stamp

    def stamp(session, stage, **fields):
        if stage == "say_refused":
            raise OSError("disk full")
        real(session, stage, **fields)

    monkeypatch.setattr(timing, "stamp", stamp)
    state.lanes.add("atlas")
    status, payload = _say(state)
    assert status == 400 and payload["code"] == "no_lane"
    assert "disk full" in state.errors["timing"]


def test_a_say_that_is_accepted_stamps_no_refusal(state):
    status, payload = _say(state)
    assert status == 200, payload
    assert _refusals(state) == []


# ---- the refusals the CLI makes, before `/say` is ever asked --------------------------------------
# magnus, 2026-11-07: the plain say refused `frame_not_landing` at 09:41:53 left nothing on disk but its
# argv in `main.commands.jsonl`: the CLI refused it, so the server's stamp above never ran. It goes
# through the server, which is the timing log's one writer; with no server to take it, the CLI writes it.

SMALL_SHOWN = {"clients": 1, "shown": {"magnus": {"id": "roster", "age_s": 20.0}},
               "lanes": {"magnus": [{"id": "roster", "kind": "markdown", "file": "roster.md",
                                     "readable": False, "min_font_px": 3.4}]}}
ON_ROSTER = {"open": True, "lane": "magnus", "frame": "roster"}


def _cli_say(monkeypatch, state, text="the roster", status=SMALL_SHOWN, **kw):
    """The real `cmd_say`, its HTTP hop delivered to the real handlers (or to nothing, `state=None`)."""
    import types

    from command_bridge import cli

    def route(session, path, payload=None):
        if state is None:
            return {"running": False, "error": "no server", "code": "no_server"}
        if path.startswith("/canvas/status"):
            return status
        if path == "/page/view":
            return {"view": ON_ROSTER}
        req: Any = _Req(state, payload)
        if path == "/say/refused":
            resp: Any = asyncio.run(server.handle_say_refused(req))
            return json.loads(resp.text or "{}")
        if path == "/say":
            resp = asyncio.run(server.handle_say(req))
            return json.loads(resp.text or "{}")
        return {}

    monkeypatch.setattr(cli, "_request", route)
    args = {"session": "stamp", "lane": "magnus", "text": text, "voice": None, "now": True, "intent": False,
            "notify": False, "timings": False, "verify": False, "show": None}
    args.update(kw)
    return cli.cmd_say(types.SimpleNamespace(**args))


def test_a_frame_refusal_by_the_cli_is_stamped_through_the_server(state, monkeypatch):
    state.lanes.add("magnus")
    out = _cli_say(monkeypatch, state)
    assert out["code"] == config.FRAME_REFUSAL_CODE, out
    [stamp] = _refusals(state)
    assert (stamp["code"], stamp["lane"], stamp["by"]) == (config.FRAME_REFUSAL_CODE, "magnus", "cli")
    assert (stamp["reason"], stamp["frame"]) == ("too_small", "roster")
    assert stamp["canvas_view"] == ON_ROSTER, "what his page showed: the fact the 09:41 refusal lacked"
    assert "reply_held" in stamp, "the server adds its speech signals, as for its own refusals"


def test_with_no_server_the_cli_writes_the_stamp_itself(monkeypatch):
    out = _cli_say(monkeypatch, None, text="   ")
    assert out["code"] == "empty", out
    assert [(e["code"], e["lane"], e["by"]) for e in timing.read("stamp") if e.get("stage") == "say_refused"] \
        == [("empty", "magnus", "cli")]


def test_a_failed_brief_refusal_is_stamped(state, monkeypatch):
    from command_bridge import cli
    state.lanes.add("magnus")
    cli._update_session_state("stamp", brief_failed={"magnus": {
        "t": time.time(), "at": "09:40:00", "to": "lyra", "text": "x", "error": "boom"}})
    out = _cli_say(monkeypatch, state)
    assert out["code"] == "brief_failed", out
    assert [(e["code"], e["by"]) for e in _refusals(state)] == [("brief_failed", "cli")]


def test_a_refusal_by_the_server_is_stamped_once(state, monkeypatch):
    server.store.append_turn("stamp", "you there?", 0.0, 1.0, addressed=True, lane=state.lanes.current)
    out = _cli_say(monkeypatch, state, status={"shown": {}}, lane=state.lanes.current)
    assert out["code"] == "unread_turns", out
    assert [e.get("by") for e in _refusals(state)] == [None], "the server's own stamp, and no second one"


def test_the_route_is_token_gated(state):
    state.token = "t"
    req: Any = _Req(state, {"code": "empty", "lane": "x"})
    resp: Any = asyncio.run(server.handle_say_refused(req))
    assert resp.status == 403
    assert _refusals(state) == []
