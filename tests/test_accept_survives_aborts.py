"""A connection that dies while it is being accepted must not close the server's listening socket.

On Windows, asyncio's proactor answers any OSError from accept by closing the listener for good, and a
client that resets as it connects produces WinError 64. Reproduced 2026-11-08 on a real `serve`: deaf
for every page after 119 reset connections, 2.1 s in, until a restart.

These run on the real ProactorEventLoop with one failed accept injected beneath the fix.
"""
import asyncio
import sys

import pytest

from command_bridge import server

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the proactor loop is Windows only")


def _failed(loop, winerror):
    fut = loop.create_future()
    fut.set_exception(OSError(None, "injected", None, winerror))
    return fut


def _run(winerror, scenario):
    loop = asyncio.ProactorEventLoop()
    accept, failures = loop._proactor.accept, [winerror]

    def flaky(listener):
        return _failed(loop, failures.pop()) if failures else accept(listener)

    loop._proactor.accept = flaky
    server._steady_accept(loop)

    async def echo(reader, writer):
        writer.write(await reader.read(1))
        await writer.drain()
        writer.close()

    async def main():
        srv = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        await asyncio.sleep(0.05)              # the injected failure lands
        try:
            return await scenario(srv, port)
        finally:
            srv.close()
            await asyncio.wait_for(srv.wait_closed(), 5)

    try:
        return loop.run_until_complete(asyncio.wait_for(main(), 15))
    finally:
        loop.close()


async def _round_trip(port):
    reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
    writer.write(b"x")
    await writer.drain()
    data = await asyncio.wait_for(reader.read(1), 5)
    writer.close()
    return data


@pytest.mark.parametrize("winerror", [64, 1236, 10053, 10054])
def test_a_connection_lost_during_accept_leaves_the_server_listening(winerror):
    async def scenario(_srv, port):
        return [await _round_trip(port), await _round_trip(port)]

    assert _run(winerror, scenario) == [b"x", b"x"]


def test_any_other_accept_failure_still_surfaces():
    """Only a connection dying is routine. A listener that is itself broken must not retry forever."""
    async def scenario(srv, port):
        with pytest.raises(OSError):
            await _round_trip(port)
        return True

    assert _run(87, scenario) is True


def test_stopping_the_server_cancels_the_pending_accept():
    async def scenario(srv, port):
        assert await _round_trip(port) == b"x"
        srv.close()
        await asyncio.wait_for(srv.wait_closed(), 5)
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
        return True

    assert _run(64, scenario) is True


def test_a_loop_without_a_proactor_is_left_alone():
    class Selector:
        pass

    server._steady_accept(Selector())   # no error, nothing to wrap
