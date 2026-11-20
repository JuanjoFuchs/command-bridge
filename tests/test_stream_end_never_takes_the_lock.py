"""A canvas `/events` stream's end never takes `canvas._lock` (procyon, 2026-11-20; vela 18:31).

The full suite hung in test_anim_highlight. A stream handler that an earlier test left suspended (a bare loop stop)
was finalized by the garbage collector inside the test thread while that thread held `canvas._lock` (in
`canvas.apply`), and the handler's `finally` waited on that same non-reentrant lock: the thread waited on itself.
The collector decides when, so it hung one full run in two. The same end can come to any stream whose loop goes away
without cancelling it. So the end only marks its queue dead, and the publisher drops dead queues under the lock it
already holds. Here the finalizer runs on purpose, inside a thread that holds the lock."""
from __future__ import annotations

import asyncio
import threading
import time

from command_bridge.canvas import server as canvas
from tests.test_aio_loop_releases_subscribers import _hold_events, _serve


def _live() -> list:
    """The default session's queues whose stream has not ended (read the way the publisher reads them)."""
    return [q for q in canvas._subscribers if not getattr(q, "dead", False)]


def test_a_stream_finalized_while_its_thread_holds_the_canvas_lock_does_not_wait_on_it(monkeypatch):
    # A throwaway lock, so a red run strands only this one and never the suite's.
    monkeypatch.setattr(canvas, "_lock", threading.Lock())
    before = len(_live())
    loop, base = _serve()
    _hold_events(base)
    t0 = time.time()
    while time.time() - t0 < 5 and len(_live()) == before:
        time.sleep(0.05)
    assert len(_live()) == before + 1, "the stream never subscribed"

    loop.call_soon_threadsafe(loop.stop)   # the old teardown: every handler is left suspended mid-stream
    t0 = time.time()
    while time.time() - t0 < 5 and loop.is_running():
        time.sleep(0.05)
    suspended = [t for t in asyncio.all_tasks(loop) if not t.done()]
    assert suspended, "no suspended handler to finalize"

    done = threading.Event()

    def finalize() -> None:
        with canvas._lock:                 # as canvas.apply holds it when the collector runs
            for t in suspended:
                try:
                    t.get_coro().close()   # what the garbage collector does to an abandoned coroutine
                except RuntimeError:       # a frame further up that awaits in its own cleanup: not ours
                    pass
        done.set()

    threading.Thread(target=finalize, daemon=True).start()
    assert done.wait(5), "the stream's end waited on canvas._lock, held by the very thread finalizing it"
    assert len(_live()) == before, "the ended stream still counts as a subscriber"
    with canvas._lock:
        canvas._live_subscribers(canvas.state())   # the publisher's prune: the dead queue leaves the list
        assert len(canvas._subscribers) == before
    loop.close()
