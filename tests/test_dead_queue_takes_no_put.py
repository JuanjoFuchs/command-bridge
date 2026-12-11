"""A put on a stream's queue that has already ended is dropped (found on c18f662, vela).

`_fanout` takes its list of subscribers under `canvas._lock` and puts to them after releasing it, so a stream can
end between the two: its `finally` marks the queue dead (never taking the lock, see
test_stream_end_never_takes_the_lock.py), and the publisher still holds it in the list it took. `_LoopQueue.put`
drops the item then, rather than parking it on a queue nobody will read again. Pure: no server, no browser.
"""
from __future__ import annotations

import asyncio
import types

from command_bridge.canvas import server as canvas
from command_bridge.canvas.aio import _LoopQueue


class _EndsTheStream:
    """A subscriber ahead of `q` in the list: its put is where `q`'s stream ends, after the list was taken."""

    def __init__(self, q: _LoopQueue) -> None:
        self.q = q
        self.dead = False

    def put(self, item, block: bool = True, timeout: float | None = None) -> None:
        self.q.dead = True            # what handle_events' finally does when the browser goes away


def test_a_stream_that_ends_mid_fanout_is_not_handed_the_event():
    loop = asyncio.new_event_loop()
    try:
        q = _LoopQueue(loop)
        st = types.SimpleNamespace(subscribers=[_EndsTheStream(q), q])
        sent = canvas._fanout(st, "frame", {"id": "x", "lane": "procyon"})
        assert sent == 2, "the publisher took both, so the end landed inside the race window"
        loop.run_until_complete(asyncio.sleep(0))   # run whatever the put scheduled on the loop
        assert q.get_nowait() is None, "an ended stream's queue was handed an event nobody will read"
    finally:
        loop.close()


def test_a_live_stream_still_gets_the_event():
    loop = asyncio.new_event_loop()
    try:
        q = _LoopQueue(loop)
        st = types.SimpleNamespace(subscribers=[q])
        canvas._fanout(st, "frame", {"id": "x", "lane": "procyon"})
        loop.run_until_complete(asyncio.sleep(0))
        assert q.get_nowait() == ("frame", {"id": "x", "lane": "procyon"})
    finally:
        loop.close()
