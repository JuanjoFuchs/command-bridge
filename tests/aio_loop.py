"""Stop a test's aiohttp server loop so its open handlers finish (mizar, 2026-11-13).

The page-test fixtures ran the canvas app on a private loop in a thread and tore it down with
`loop.call_soon_threadsafe(loop.stop)`. Stopping a loop leaves every pending task suspended, so the canvas
`/events` handler never reached its `finally` and never removed its subscriber queue from the canvas state:
each such module left one more behind (test_canvas_anim 0->1, test_canvas_code_copy 1->2,
test_canvas_look_served 2->3), and a later test that counted subscribers (test_canvas_low_res) failed only in
that order.

`stop_loop` cancels every task still on the loop and waits for them, so each handler runs its `finally`, then
stops the loop."""
from __future__ import annotations

import asyncio


async def _cancel_all(left: set[asyncio.Task] | None = None) -> None:
    """`left`: for a loop that has moved to another thread, its tasks, asked for from outside it
    (`asyncio.all_tasks(loop)`). From Python 3.14 a loop run on a second thread does not see, from inside, the tasks
    the first one started."""
    me = asyncio.current_task()
    tasks = [t for t in (asyncio.all_tasks() if left is None else left) if t is not me and not t.done()]
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def stop_loop(loop: asyncio.AbstractEventLoop, timeout: float = 10.0) -> None:
    """Cancel every task on `loop` (running in another thread), wait for them, then stop it."""
    if loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(_cancel_all(), loop).result(timeout)
        except Exception:  # noqa: BLE001 — a teardown must still stop the loop
            pass
    loop.call_soon_threadsafe(loop.stop)
