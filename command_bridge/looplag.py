"""command_bridge.looplag — how long the event loop went without running, and which engine warms were loading then.

mizar's shot-ready round: the first canvas shot after a server start waited over 11 s for the
stream's first `sync`, 3 of 3 starts, against about 4 s for every later one. The timing log of both of that day's
restarts showed the server answering no request until the TTS warm's load had ended (16:47:22.02 -> the 13 waiting
watches reopened 22.19-22.36; 17:55:46.70 -> 46.90-47.05), so the warms that `server.run` starts before the socket opens
looked to be holding the loop. Nothing measured the loop itself, so which warm, and for how long, was a guess.

A ticker on the loop sleeps TICK_S and measures how late it woke; a wake later than STAMP_MS is a `loop_lag` stamp with
the warm threads alive when the gap began and when it ended (a warm that held the loop to its last line may be gone by
the time the loop runs again). Plus two one-off marks on the same clock, seconds since `mark_started` (set in
`server.run` just before the warms start): when the app's last startup hook ran (`startup_done`), and when the first
canvas stream was sent its `sync` (`canvas_first_sync`).

`startup_done` is the end of startup BY CONSTRUCTION: `server._mark_startup_done` is the last hook `build_app` adds, and
aiohttp awaits its hooks in turn, so it runs once every other hook has returned (the socket opens right after). The
ticker can't say that: its task starts in an earlier hook, and any later hook that awaits (`_prune_vision`,
`_archive_canvas_on_start`: run_in_executor) yields the loop to it mid-startup. the ticker's first run was
stamped `loop_ready` and read as the end of startup, which the probe disproved (an awaiting hook after it: the mark
at 0.016 s, startup's end at 0.516 s); the stage is renamed so a log's old `loop_ready` rows aren't read as this.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

WARM_THREADS = ("tts-warm", "turn-warm", "voice-warm")
"""The names `server.run` gives the engine warm threads it starts at serve."""
TICK_S = 0.1
STAMP_MS = 250
"""A wake this much later than asked is stamped: well over a busy loop's own jitter, well under what a page notices."""

_started: float | None = None
_first_sync_told = False
_sink: Callable[..., None] | None = None
"""Where every stamp here goes, set by the server (`set_sink`): ONE timing log for the loop's lag and the first sync,
whichever session the page that connected asked for (the review of 980414b: the stream's own session and the
app's could differ, so the two stamps the card compares could land in two logs)."""


def set_sink(sink: Callable[..., None] | None) -> None:
    """`sink(stage, **facts)` for every stamp this module makes; None stops them."""
    global _sink
    _sink = sink


def mark_started(now: float | None = None) -> None:
    """The serve's start on the monotonic clock: every stamp here says how long after it."""
    global _started, _first_sync_told
    _started = time.monotonic() if now is None else now
    _first_sync_told = False


def since_start(now: float | None = None) -> float | None:
    if _started is None:
        return None
    return round((time.monotonic() if now is None else now) - _started, 3)


def warming(threads: Callable[[], Iterable[Any]] = threading.enumerate) -> list[str]:
    """The engine warm threads alive now, by name."""
    return sorted(t.name for t in threads() if t.name in WARM_THREADS and t.is_alive())


async def watch(stamp: Callable[..., None], tick: float = TICK_S, stamp_ms: float = STAMP_MS,
                clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Any] = asyncio.sleep,
                threads: Callable[[], Iterable[Any]] = threading.enumerate) -> None:
    """Forever: sleep `tick`, and when the wake came more than `stamp_ms` late, `stamp(stage, **facts)` a `loop_lag`.
    It runs from its startup hook on, so it measures the loop during the later hooks too; it marks no stage of startup
    (see the module note). A stamp that raises never ends the watch."""
    def tell(stage: str, **facts: Any) -> None:
        try:
            stamp(stage, **facts)
        except Exception:  # noqa: BLE001 — a failed stamp must not end the watch
            pass

    while True:
        t0, before = clock(), warming(threads)
        await sleep(tick)
        t1 = clock()
        late_ms = (t1 - t0 - tick) * 1000
        if late_ms > stamp_ms:
            tell("loop_lag", lag_ms=round(late_ms), since_start_s=since_start(t1),
                 warming_before=before, warming_after=warming(threads))


def startup_done(stamp: Callable[..., None] | None = None, now: float | None = None,
                 threads: Callable[[], Iterable[Any]] = threading.enumerate) -> bool:
    """Stamp `startup_done` (since the start mark, and the warms still loading) to `stamp` or else the server's sink;
    called by the app's last startup hook. Whether it stamped: not without a serve's start mark. Never raises."""
    stamp = stamp or _sink
    if _started is None or stamp is None:
        return False
    try:
        stamp("startup_done", since_start_s=since_start(now), warming=warming(threads))
    except Exception:  # noqa: BLE001 — a stamp never breaks the startup it describes
        pass
    return True


def first_sync(stamp: Callable[..., None] | None = None, now: float | None = None) -> bool:
    """Stamp `canvas_first_sync` for the first canvas stream sent its `sync` since the serve started, once, to `stamp`
    or else the server's sink. Whether it stamped. Never raises."""
    global _first_sync_told
    stamp = stamp or _sink
    if _first_sync_told or _started is None or stamp is None:
        return False
    _first_sync_told = True
    try:
        stamp("canvas_first_sync", since_start_s=since_start(now))
    except Exception:  # noqa: BLE001 — a stamp never breaks the stream it describes
        pass
    return True
