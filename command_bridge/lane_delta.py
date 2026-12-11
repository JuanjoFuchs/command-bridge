"""command_bridge.lane_delta — the `lane_activity` push as the lanes that changed, for a page that can merge them.

The fleet board is pushed to every page every FLEET_REFRESH_S. Measured idle on 81f8413: each push was 469 KB of JSON,
about 10 MB a minute to one page, which the server encodes and the page parses in full, while between two pushes only
the working lane and a few clocks had moved. So a socket that says it can merge (`lane_activity_deltas`) gets, after
its first full push, only the lanes that changed since the push it holds:

    {"type": "lane_activity", "delta": true, "seq": n, "base": m, <every small top field>, "lanes": {changed lane:
     its whole activity}, "removed": [lanes gone]}

A page whose board isn't `base` never merges on a guess: it asks for a full one (`lane_activity_full`). A socket that
never asked, and any socket whose push isn't among the last few kept, gets the full message as before. The ready frame
and a socket's first push are always full. PURE but for the per-socket memory (`Sent`).
"""
from __future__ import annotations

import weakref
from typing import Any

KEEP = 4
"""Full messages remembered by seq, as bases a socket may hold: the broadcast's and the per-socket first pushes'."""


def delta(base: dict, msg: dict) -> dict:
    """`msg` as a delta over `base`: every top field but `lanes` as is, the lanes whose activity differs, and the
    lanes `base` had that `msg` hasn't."""
    old, new = base.get("lanes") or {}, msg.get("lanes") or {}
    out = {k: v for k, v in msg.items() if k != "lanes"}
    out.update(delta=True, base=base.get("seq"),
               lanes={name: act for name, act in new.items() if old.get(name) != act},
               removed=sorted(name for name in old if name not in new))
    return out


def merge(board: dict, d: dict) -> dict:
    """What a page holds after a delta: `board` (the full message `d` was made against) with `d` applied. The page's
    own merge does exactly this; it is here so the server's half can be checked against the full message."""
    lanes = {**(board.get("lanes") or {}), **(d.get("lanes") or {})}
    for name in d.get("removed") or []:
        lanes.pop(name, None)
    out = {k: v for k, v in d.items() if k not in ("delta", "base", "removed", "lanes")}
    out["lanes"] = lanes
    return out


class Sent:
    """Per session: which full message each socket holds, and the last few full messages by seq."""

    def __init__(self) -> None:
        self.seq = 0
        self.kept: dict[int, dict] = {}
        self.holds: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.merges: weakref.WeakSet = weakref.WeakSet()
        self.deltas: dict[int, dict] = {}
        self.deltas_for = 0

    def stamp(self, msg: dict) -> dict:
        """Give a newly computed full message its seq and keep it as a base."""
        self.seq += 1
        msg["seq"] = self.seq
        self.kept[self.seq] = msg
        for s in sorted(self.kept)[:-KEEP]:
            del self.kept[s]
        return msg

    def opt_in(self, ws: Any) -> None:
        self.merges.add(ws)

    def for_socket(self, ws: Any, msg: dict) -> dict:
        """What to send `ws` for the stamped full `msg`: a delta if it merges and holds a kept base, else `msg`.
        Either way it holds `msg` after."""
        base = self.kept.get(self.holds.get(ws, -1)) if ws in self.merges else None
        self.holds[ws] = msg["seq"]
        if base is None or base is msg:
            return msg
        if self.deltas_for != msg["seq"]:           # sockets on the same base share one delta, encoded once
            self.deltas, self.deltas_for = {}, msg["seq"]
        if base["seq"] not in self.deltas:
            self.deltas[base["seq"]] = delta(base, msg)
        return self.deltas[base["seq"]]

    def sent_full(self, ws: Any, msg: dict) -> None:
        """`ws` was sent the stamped full `msg` (its first push, the ready, or a full one it asked for). Only a NEWER
        board replaces the one held: full messages go out in seq order, but two first pushes on one connect (the
        hello's and the UI frame's) can record in the other order, and the older one's late record used to win, so the
        next delta was built on a board the page had already replaced, refused, and the whole board asked for again."""
        seq = msg.get("seq")
        if isinstance(seq, int) and seq > self.holds.get(ws, -1):
            self.holds[ws] = seq
