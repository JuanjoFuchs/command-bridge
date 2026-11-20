"""`say --wait`: the decisions, kept pure so they are tested without a server (item 1 of magnus's fleet actions).

408 of 1,791 says (23%) were refused; 162 of those were `user_speaking`, him still talking. `--wait` makes the
call that made the say also do the wait: while he talks it holds, then tries once more. What it never does is
speak past words he has said: an `unread_turns` refusal comes straight back to the agent, its turns attached
(the server's `marked_read` refusal), so the agent folds them in before it speaks.

The server stays the judge. A retry is a fresh `say`, so whatever it decides then (speak, refuse for his new
words, refuse because he started again) is the answer; these functions only say when to try again and when to
stop. Not wired into the CLI yet (vela, 2026-11-13 17:32: tests and the pure function first, wiring on magnus's
go).
"""
from __future__ import annotations

import math

WAIT_MAX_DEFAULT_S = 120.0
"""How long `--wait` holds for him by default: the graceful restart's own wait for him to finish (2 min), the
longest a reply is reasonably held before the agent should hear it was not said."""
WAIT_MAX_CEILING_S = 600.0
"""Never longer: past ten minutes the reply is stale, and a foreground call that long blocks the agent."""
WAIT_MAX_FLOOR_S = 1.0


def parse_wait_max(value) -> float:
    """`--wait-max` as seconds: the default when absent or not a finite number, clamped to [1, 600]."""
    if value is None or value == "":
        return WAIT_MAX_DEFAULT_S
    try:
        v = float(value)
    except (TypeError, ValueError):
        return WAIT_MAX_DEFAULT_S
    if not math.isfinite(v):
        return WAIT_MAX_DEFAULT_S
    return min(WAIT_MAX_CEILING_S, max(WAIT_MAX_FLOOR_S, v))


def next_step(result: dict, waited_s: float, wait_max_s: float) -> str:
    """What `say --wait` does with one `say` result.

    - ``done``: it spoke (or was queued/held for a lane he is not on), or failed for a reason waiting can't fix:
      return the result as it is.
    - ``wait``: refused because he is talking, and there is time left: wait for him to stop, then retry.
    - ``gave_up``: refused because he is talking, and the wait ran out: return the refusal, marked.
    - ``unread``: refused for words he said that this agent has not read: return them, never retry.
    """
    code = (result or {}).get("code")
    if code == "unread_turns":
        return "unread"
    if code == "user_speaking":
        return "wait" if waited_s < wait_max_s else "gave_up"
    return "done"


def may_retry(status: dict) -> bool:
    """Whether a status read says the retry is worth sending: the server no longer holds a reply for him.
    `reply_held` is the server's own answer to "must a clip wait for him?" (the say refusal reads it), so the
    retry goes out the moment it clears; anything the retry still finds, it refuses, and `next_step` decides."""
    return not bool((status or {}).get("reply_held"))
