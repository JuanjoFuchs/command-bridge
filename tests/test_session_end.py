"""`session <name> --end`: archive a finished session, never delete it.

JJ, 2026-10-28 12:23, on the phone: "the session picker on top, I think we should hide it if there's
only one session. And there should only be one session, because the tinkerers one should be done."
The picker already hides below two sessions; what was missing is a way to end one. magnus, 12:24:
archive, never delete (its log and canvas move under `sessions/archive/`), drop it from the hosted
list, and refuse on the active or the default session.
"""
from __future__ import annotations

import asyncio
import json
import os

from aiohttp.test_utils import make_mocked_request

from command_bridge import cli, config, server, store


def _app(monkeypatch):
    app = server.build_app("main", "tok")
    hub = app["state"].hub
    hub.runtime = {"host": "127.0.0.1", "port": 8799, "token": "tok", "lan": None}
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))
    return app, hub


def _post(app, body):
    async def go():
        req = make_mocked_request("POST", "/session?token=tok", app=app)

        async def js():
            return body
        req.json = js  # type: ignore[method-assign]
        return await server.handle_session_post(req)
    resp = asyncio.run(go())
    return resp.status, json.loads(resp.text or "{}")


def _seed(name):
    """A session with a log, a canvas frame and a purpose, as a real one leaves them."""
    base = config.session_dir()
    store.append_turn(name, "hello from the demo", 0.0, 1.0, addressed=True)
    os.makedirs(os.path.join(base, f"{name}.canvas", "magnus"), exist_ok=True)
    with open(os.path.join(base, f"{name}.canvas", "magnus", "board.md"), "w", encoding="utf-8") as fh:
        fh.write("# demo")
    store.write_session_purpose(name, "AI Tinkerers demo")


def test_end_archives_the_session_and_drops_it(tmp_sessions, monkeypatch):
    _seed("tinkerers")
    app, hub = _app(monkeypatch)
    assert "tinkerers" in hub.sessions                   # hosted at boot: it has a purpose
    status, out = _post(app, {"name": "tinkerers", "end": True})
    assert status == 200, out
    assert "tinkerers" not in hub.sessions
    assert [s["name"] for s in out["sessions"]] == ["main"]
    assert "tinkerers" not in store.read_session_purposes()
    base = config.session_dir()
    assert not os.path.exists(os.path.join(base, "tinkerers.jsonl"))
    arch = out["ended"]["archived_to"]
    assert os.path.isdir(arch) and os.path.dirname(arch) == os.path.join(base, "archive")
    assert os.path.isfile(os.path.join(arch, "tinkerers.jsonl"))
    assert os.path.isfile(os.path.join(arch, "tinkerers.canvas", "magnus", "board.md"))
    assert "tinkerers.jsonl" in out["ended"]["moved"]
    # It stays gone across a restart: nothing on disk makes the next serve host it again.
    _, hub2 = _app(monkeypatch)
    assert "tinkerers" not in hub2.sessions


def test_end_tells_open_pages_so_the_picker_hides(tmp_sessions, monkeypatch):
    _seed("tinkerers")
    app, hub = _app(monkeypatch)
    sent = []

    class _WS:
        async def send_json(self, payload):
            sent.append(payload)
    hub.clients.add(_WS())
    _post(app, {"name": "tinkerers", "end": True})
    push = [m for m in sent if m.get("type") == "session"][-1]
    assert push["active"] == "main" and [s["name"] for s in push["sessions"]] == ["main"]


def test_end_refuses_the_active_and_the_default_session(tmp_sessions, monkeypatch):
    _seed("tinkerers")
    app, hub = _app(monkeypatch)
    status, out = _post(app, {"name": "main", "end": True})
    assert status == 409 and out["code"] == "session_in_use"
    hub.active = "tinkerers"
    status, out = _post(app, {"name": "tinkerers", "end": True})
    assert status == 409 and out["code"] == "session_in_use" and "main" in out["remedy"]
    assert "tinkerers" in hub.sessions
    assert os.path.exists(os.path.join(config.session_dir(), "tinkerers.jsonl"))


def test_end_of_an_unknown_session_is_refused(tmp_sessions, monkeypatch):
    app, _ = _app(monkeypatch)
    status, out = _post(app, {"name": "nope", "end": True})
    assert status == 404 and out["code"] == "no_such_session"


def test_a_second_end_on_the_same_day_does_not_overwrite_the_first(tmp_sessions, monkeypatch):
    _seed("tinkerers")
    app, _ = _app(monkeypatch)
    # Status first, with the payload: fail 5 (2026-11-13) flaked once in a full run as a bare
    # KeyError 'ended' that could not say which end failed or why; it did not reproduce alone or in
    # the full order, so the next flake has to carry its own error.
    status, first = _post(app, {"name": "tinkerers", "end": True})
    assert status == 200, first
    _seed("tinkerers")
    app, _ = _app(monkeypatch)
    status, second = _post(app, {"name": "tinkerers", "end": True})
    assert status == 200, second
    assert first["ended"]["archived_to"] != second["ended"]["archived_to"]
    assert os.path.isfile(os.path.join(first["ended"]["archived_to"], "tinkerers.jsonl"))


def test_the_cli_sends_end(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "_request", lambda s, p, payload=None: seen.update(payload=payload) or {})
    cli.main(["session", "tinkerers", "--end"])
    assert seen["payload"] == {"name": "tinkerers", "end": True}
    assert "--end" in cli.DESCRIBE["commands"]["session"]["args"]
