"""Engines running on a fallback, said aloud once per start.

magnus (the design-engine-guards): "(2) soft fallbacks (Whisper instead of Parakeet, GPU to
CPU) = one alert per start." Before, each was quiet: Whisper in Parakeet's place showed only in `doctor`, and a CUDA
load that failed went to the serve's stderr. What is broken refuses to start instead (config.asr_cannot_start,
voiceprint.cannot_start); this module is for what still lets him work.

One record per engine per process, so per start. `note` keeps the first reason, `news` is what no liaison has heard yet,
and `told` marks it heard. The server turns news into an `engine_degraded` alert to the liaison who speaks to him
(alerts.engine_degraded, delivered by the liaison alert loop) and stamps it in the timing log. `view` feeds status.
"""
from __future__ import annotations

import threading
import time
from typing import Any

STATE: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def note(engine: str, fallback: str, why: str, now: float | None = None) -> bool:
    """`engine` runs on `fallback` because `why`. The first reason per engine per start is kept; True if new."""
    with _lock:
        if engine in STATE:
            return False
        STATE[engine] = {"engine": engine, "fallback": fallback, "why": str(why)[:300],
                         "since": time.time() if now is None else now, "told": False}
        return True


def news() -> list[dict[str, Any]]:
    """The fallbacks no liaison has heard yet, oldest first."""
    with _lock:
        return sorted((dict(d) for d in STATE.values() if not d["told"]), key=lambda d: d["since"])


def told(engines: list[str]) -> None:
    with _lock:
        for e in engines:
            if e in STATE:
                STATE[e]["told"] = True


def view() -> list[dict[str, Any]]:
    """Every fallback this start, told or not, for status."""
    with _lock:
        return [{k: d[k] for k in ("engine", "fallback", "why", "since", "told")} for d in STATE.values()]


def reset() -> None:
    with _lock:
        STATE.clear()
