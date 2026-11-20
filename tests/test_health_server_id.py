"""`/health` says it is Command Bridge and WHICH one, with nothing secret, and `/status` gives the same id.

mizar (vela, 2026-11-14 14:42): a client probes a known address's `/health` to tell "the same Command Bridge, only busy"
from "gone", and "a Command Bridge is back" during a restart. `{"ok": true}` proved neither: any process on the port
answered it, so a stale address kept a client still-looking forever. `/health` stays no-auth and leak-free (this
server's own rule): `service` names the program, and `server_id` is random per process, so it says which server without
saying anything about it (a pid would). `/status`, behind the token, carries the same id for a client to compare.
"""
import asyncio
import json

import pytest

from command_bridge import security, server


class _Req:
    def __init__(self, remote="127.0.0.1", host="127.0.0.1:8765", headers=None):
        self.remote = remote
        self.host = host
        self.headers = {"Host": host, **(headers or {})}


def _health(**req) -> dict:
    resp = asyncio.run(server.handle_health(_Req(**req)))   # type: ignore[arg-type]
    return json.loads(resp.text or "{}")


# mizar on 3118166 (vela 14:50): his https front makes /health reachable from the public internet, and
# `service: command-bridge` fingerprints a live-mic tool to any scanner. The id goes to a DIRECT LOCAL caller only. A
# tunnel forwards from 127.0.0.1, so the peer alone is fooled (ai-docs/reference/security.md): any proxy header, or a
# Host that isn't a local name, makes the caller external.
EXTERNAL = [
    {"headers": {"X-Forwarded-For": "203.0.113.9"}},
    {"headers": {"X-Forwarded-Proto": "https"}},
    {"headers": {"X-Forwarded-Host": "cb.example.com"}},
    {"headers": {"Forwarded": "for=203.0.113.9;proto=https"}},
    {"headers": {"X-Real-IP": "203.0.113.9"}},
    {"headers": {"Via": "1.1 proxy"}},
    {"headers": {"CF-Connecting-IP": "203.0.113.9"}},
    {"headers": {"True-Client-IP": "203.0.113.9"}},
    {"headers": {"ngrok-skip-browser-warning": "1"}},
    {"headers": {"Tailscale-User-Login": "jj@example.com"}},
    {"host": "cb.example.ngrok.app"},
    {"host": "100.101.102.103:8765"},
    {"host": ""},
    {"remote": "192.168.1.5", "host": "192.168.1.20:8765"},
    {"remote": "100.64.1.2", "host": "127.0.0.1:8765"},
]


@pytest.mark.parametrize("req", EXTERNAL, ids=[str(i) for i in range(len(EXTERNAL))])
def test_anyone_but_a_direct_local_caller_gets_only_ok(req):
    assert _health(**req) == {"ok": True}


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "[::1]:8765", "127.0.0.1", "LOCALHOST:8765"])
def test_a_direct_local_caller_is_local_by_any_local_name(host):
    assert security.direct_local("127.0.0.1", host, {"Host": host})
    assert security.direct_local("::1", host, {"Host": host})


def test_health_names_the_program_and_the_server():
    h = _health()
    assert h["ok"] is True and h["service"] == "command-bridge"
    assert isinstance(h["server_id"], str) and len(h["server_id"]) >= 16


def test_health_carries_nothing_but_those_three():
    assert set(_health()) == {"ok", "service", "server_id"}


def test_the_id_is_this_process_and_status_gives_the_same(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    assert _health()["server_id"] == _health()["server_id"]
    st = server.TunnelState("t", token=None)
    assert st.snapshot()["server_id"] == _health()["server_id"]
