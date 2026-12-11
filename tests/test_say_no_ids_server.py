"""The server refuses a clip that speaks an ID number, so no client can speak one: the CLI's check is only the early one.

`POST /say` is reachable by any client holding the token (a script, the phone app, another tool), and the CLI's
refusal covers only `command-bridge say`. So `/say` checks the text itself, with the same rule and the same masked
refusal, before anything is synthesized.
"""
import asyncio
import json

import pytest

from command_bridge import cli, server
from tests.test_vision_still import _Req, make_state


@pytest.fixture
def state(monkeypatch, tmp_path):
    return make_state(monkeypatch, tmp_path)


def _call(body):
    resp = asyncio.run(server.handle_say(_Req(body)))   # type: ignore[arg-type]
    return resp.status, json.loads(resp.text or "{}")


@pytest.mark.parametrize("text,kind", [
    ("Sam's EIN is 84-1234567.", "id_number"),
    ("call 201-555-0123 tomorrow", "phone_number"),
    ("it is eight four one two three four five six seven", "spelled_digits"),
])
def test_post_say_refuses_an_id_number_before_anything_is_synthesized(state, monkeypatch, text, kind):
    synth = []
    monkeypatch.setattr(server, "_speak", lambda *a, **k: synth.append(1))
    status, body = _call({"text": text})
    assert status == 400 and body["code"] == "speaks_id_number" and body["kind"] == kind, body
    assert synth == [], "nothing may be synthesized"
    assert "1234567" not in json.dumps(body) and "555-01" not in json.dumps(body), body
    assert "frame" in body["remedy"], body


def test_the_server_and_the_cli_refuse_with_the_same_words(state, monkeypatch):
    monkeypatch.setattr(server, "_speak", lambda *a, **k: None)
    _, served = _call({"text": "SSN 123-45-6789"})

    def no(*a, **k):
        raise AssertionError("reached the server")
    monkeypatch.setattr(cli, "_request", no)
    import types
    args = types.SimpleNamespace(text="SSN 123-45-6789", text_parts=["SSN 123-45-6789"], lane="procyon",
                                 session="main", intent=False)
    local = cli._say(args)
    for key in ("code", "kind", "error", "remedy"):
        assert served[key] == local[key], key


def test_the_refusal_is_stamped_in_the_timing_log(state, monkeypatch):
    stamps = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, event, **kw: stamps.append((event, kw)))
    monkeypatch.setattr(server, "_speak", lambda *a, **k: None)
    _call({"text": "routing 021000021"})
    assert any(e == "say_refused" and kw.get("code") == "speaks_id_number" for e, kw in stamps), stamps
