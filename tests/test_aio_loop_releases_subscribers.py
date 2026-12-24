"""`tests.aio_loop.stop_loop` lets the canvas `/events` handler finish, so its subscriber queue is removed
(mizar, 2026-11-13: three page-test modules each left one behind, and a later test counting subscribers failed
only after them). No browser: the stream is opened with a plain socket read, the way a page holds it open."""
import asyncio
import threading
import time
import urllib.request

import pytest

from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.aio_loop import stop_loop


def _serve():
    from aiohttp import web
    loop = asyncio.new_event_loop()
    started = threading.Event()
    box = {}

    async def boot():
        app = web.Application()
        aio.setup(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        box["port"] = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
        started.set()

    threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True).start()
    assert started.wait(10)
    return loop, f"http://127.0.0.1:{box['port']}"


def _hold_events(base: str) -> None:
    """Open /events and keep it open (read the first bytes, then just hold the connection)."""
    resp = urllib.request.urlopen(base + "/events", timeout=10)
    resp.read(1)
    threading.Thread(target=lambda: (time.sleep(30), resp.close()), daemon=True).start()


def _wait_for(n: int, seconds: float = 5.0) -> int:
    t0 = time.time()
    while time.time() - t0 < seconds and canvas.subscriber_count() != n:
        time.sleep(0.05)
    return canvas.subscriber_count()


@pytest.fixture
def clean_subscribers():
    before = canvas.subscriber_count()
    yield before
    del canvas._subscribers[before:]          # whatever a red case left, so the module guard stays quiet


def test_stop_loop_removes_the_subscriber_an_open_stream_added(clean_subscribers):
    loop, base = _serve()
    _hold_events(base)
    assert _wait_for(clean_subscribers + 1) == clean_subscribers + 1, "the stream never subscribed"
    stop_loop(loop)
    assert _wait_for(clean_subscribers) == clean_subscribers


def test_a_bare_loop_stop_leaves_it_behind(clean_subscribers):
    """The old teardown, for contrast: the case the module guard in conftest.py now fails."""
    loop, base = _serve()
    _hold_events(base)
    assert _wait_for(clean_subscribers + 1) == clean_subscribers + 1
    loop.call_soon_threadsafe(loop.stop)
    time.sleep(0.5)
    assert canvas.subscriber_count() == clean_subscribers + 1
    # And it ends what it left, here, on that loop: a handler left suspended is finalized by the garbage
    # collector on whatever thread runs it later. That is how this test hung the next module's test_anim_highlight
    # one full run in two, before a stream's end stopped taking canvas._lock (test_stream_end_never_takes_the_lock).
    from tests.aio_loop import _cancel_all
    loop.run_until_complete(_cancel_all(asyncio.all_tasks(loop)))
    loop.close()
    assert canvas.subscriber_count() == clean_subscribers
