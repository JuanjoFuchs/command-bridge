"""Spec 059 Stage 1 — the in-process seams of sessions side by side.

The CLI-level flow (AC1-AC4, FR10) is `tests/e2e/test_sessions_side_by_side.py`. Here: AC6 (the
models load once however many sessions there are), FR5 at the route (no `session` parameter means
the DEFAULT session, never the active one), and `lane <verb> --session` parsing.
"""
from __future__ import annotations

import asyncio

from aiohttp.test_utils import make_mocked_request

from command_bridge import cli, server


def _counting(monkeypatch):
    """Stand-ins for every model the server constructs, each counting its constructions."""
    counts = {"recognizer": 0, "turn": 0, "embedder": 0, "wake": 0}

    def fake(key):
        class _Fake:
            available = False
            model_name = "fake"

            def __init__(self, *a, **k):
                counts[key] += 1

            def complete(self, *a, **k):
                return None

            def describe(self):
                return {"enabled": True}

        return _Fake

    monkeypatch.setenv("COMMAND_BRIDGE_TURN_DETECT", "1")
    monkeypatch.setattr(server.asr_mod, "Recognizer", fake("recognizer"))
    monkeypatch.setattr(server.turndetect, "TurnDetector", fake("turn"))
    monkeypatch.setattr(server.voiceprint, "Embedder", fake("embedder"))
    monkeypatch.setattr(server, "WakeGate", fake("wake"))
    return counts


def test_the_models_are_constructed_once_with_one_session_or_three(monkeypatch):
    """AC6 / NFR1: a second and third session add no model load. (GPU memory itself is not measured
    here: the suite never loads a model on the GPU the live server holds.)"""
    counts = _counting(monkeypatch)
    one = server.build_app("main", "tok")
    with_one = dict(counts)

    for k in counts:
        counts[k] = 0
    app = server.build_app("main", "tok")
    state = app["state"]
    state.session_state("tinkerers")
    state.session_state("third")

    assert sorted(state.hub.sessions) == ["main", "third", "tinkerers"]
    assert with_one == {"recognizer": 1, "turn": 1, "embedder": 1, "wake": 1}
    assert counts == with_one
    # And every session reads the SAME objects.
    sessions = list(state.hub.sessions.values())
    assert all(s.recognizer is state.recognizer and s.clients is state.clients for s in sessions)
    assert one["state"].hub is not state.hub


def test_a_request_without_a_session_goes_to_the_default_not_the_active_one():
    """FR5: the page showing another session never redirects a flagless agent."""
    app = server.build_app("main", "tok")
    hub = app["state"].hub
    asyncio.run(server.switch_session(app["state"], "tinkerers"))
    assert hub.active == "tinkerers"

    bare = make_mocked_request("GET", "/status?token=tok", app=app)
    named = make_mocked_request("GET", "/status?token=tok&session=tinkerers", app=app)
    alias = make_mocked_request("GET", "/status?token=tok&session=dev", app=app)

    assert server._session_of(bare).session == "main"
    assert server._session_of(named).session == "tinkerers"
    assert server._session_of(alias).session == "main"     # `dev` is `main` (FR8)


def test_a_session_can_be_created_without_switching_the_page(tmp_sessions, monkeypatch):
    """059-B review: `--session X` must be usable before JJ switches to X, so `session X --no-switch`
    creates it (and its runtime file) and leaves the page where it is."""
    app = server.build_app("main", "tok")
    hub = app["state"].hub
    hub.runtime = {"host": "127.0.0.1", "port": 8799, "token": "tok", "lan": None}
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))   # a mocked peer has no IP

    async def post():
        req = make_mocked_request("POST", "/session?token=tok", app=app)

        async def body():
            return {"name": "tinkerers", "purpose": "demo", "switch": False}
        req.json = body  # type: ignore[method-assign]
        return await server.handle_session_post(req)

    resp = asyncio.run(post())
    assert resp.status == 200
    assert hub.active == "main"
    assert "tinkerers" in hub.sessions and hub.purposes["tinkerers"] == "demo"
    assert (cli.read_runtime("tinkerers") or {}).get("session") == "tinkerers"

    seen = {}
    monkeypatch.setattr(cli, "_request", lambda s, p, payload=None: seen.update(payload=payload) or {})
    cli.main(["session", "tinkerers", "--purpose", "demo", "--no-switch"])
    assert seen["payload"] == {"name": "tinkerers", "purpose": "demo", "switch": False}


def test_lane_takes_session_after_its_verb_too():
    parse = cli.build_parser().parse_args
    assert parse(["lane", "add", "draco", "--session", "tinkerers"]).session == "tinkerers"
    assert parse(["lane", "--session", "tinkerers", "add", "draco"]).session == "tinkerers"
    assert parse(["lane", "add", "draco"]).session == cli.config.DEFAULT_SESSION
