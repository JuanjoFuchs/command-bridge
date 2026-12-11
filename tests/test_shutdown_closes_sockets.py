"""A graceful shutdown closes every page's socket, after his open words are flushed.

On Linux and macOS aiohttp waits up to 60 s on open handlers, and a `/ws` handler returns only when its page
goes, so a stop with his page open hung a minute. `_close_sockets_on_shutdown` closes each one GOING_AWAY
(1001), across every session, and one socket that raises must not keep the rest open. It runs after
`_flush_on_shutdown`, so his words are logged before the page is let go. Pure: fake sockets, no server.
"""
from __future__ import annotations

import asyncio
import types

from aiohttp import WSCloseCode

from command_bridge import server


class _Sock:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.closed_with: int | None = None

    async def close(self, code: int = 1000, message: bytes = b"") -> bool:
        if self.fail:
            raise ConnectionResetError("already gone")
        self.closed_with = code
        return True


def _run(base) -> None:
    asyncio.run(server._close_sockets_on_shutdown({"state": base}))  # type: ignore[arg-type]


def test_every_socket_of_every_session_closes_going_away_even_after_one_raises():
    a1, bad, a2, b1 = _Sock(), _Sock(fail=True), _Sock(), _Sock()
    hub = types.SimpleNamespace(sessions={"main": types.SimpleNamespace(clients=[a1, bad, a2]),
                                          "demo": types.SimpleNamespace(clients=[b1])})
    _run(types.SimpleNamespace(hub=hub, clients=[]))
    assert [s.closed_with for s in (a1, a2, b1)] == [WSCloseCode.GOING_AWAY] * 3


def test_a_state_with_no_hub_closes_its_own_sockets():
    s = _Sock()
    _run(types.SimpleNamespace(clients=[s]))
    assert s.closed_with == WSCloseCode.GOING_AWAY


def test_his_words_are_flushed_before_the_sockets_close(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    hooks = list(server.build_app("t", token=None).on_shutdown)
    assert server._flush_on_shutdown in hooks and server._close_sockets_on_shutdown in hooks
    assert hooks.index(server._flush_on_shutdown) < hooks.index(server._close_sockets_on_shutdown)
