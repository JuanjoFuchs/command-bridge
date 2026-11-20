"""Verbose is the only mode, server half (slice 2). JJ, 2026-09-02: *"This mode should be the only mode."*

Slice 1 stopped the CLI reading the flag. The server still stored it, published it on status, the ready
frame and every `/consumed`, accepted it from a page and from `/verbose`, and defaulted it OFF on a fresh
install (COMMAND_BRIDGE_VERBOSE unset). Here it goes. A page loaded before the change still sends
`{"type": "verbose"}` until it reloads, so that message must be ignored without a fault.
"""
import asyncio
import json

from command_bridge import config, server, timing


class _WS:
    async def send_json(self, payload):
        pass


def _state(monkeypatch, tmp_path, name="vb"):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_VERBOSE", raising=False)
    return server.TunnelState(name, token=None)


def test_a_fresh_install_carries_no_mode(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    assert not hasattr(st, "verbose")
    assert "verbose" not in st.snapshot()
    assert not hasattr(config, "verbose_default")
    assert "COMMAND_BRIDGE_VERBOSE" not in {s["key"] for s in config.SETTINGS}


def test_the_ready_frame_carries_no_mode(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_fleet_activity", lambda *a, **k: {"lanes": {}})
    assert "verbose" not in asyncio.run(server._ready_frame(st))


def test_an_open_page_that_still_sends_verbose_is_ignored(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    stamps, sent = [], []
    monkeypatch.setattr(timing, "stamp", lambda *a, **k: stamps.append(a[1:2]))

    async def bcast(*a, **k):
        sent.append(a[1:])
    monkeypatch.setattr(server, "_broadcast_json", bcast)
    asyncio.run(server._on_control(st, json.dumps({"type": "verbose", "value": False}), _WS()))
    assert sent == [] and stamps == []
    assert st.errors == {} and st.last_error is None
    assert not hasattr(st, "verbose")


def test_the_verbose_route_is_gone(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    app = server.build_app("vbroute", None)
    paths = {getattr(r.resource, "canonical", None) for r in app.router.routes()}
    assert "/verbose" not in paths and "/status" in paths
