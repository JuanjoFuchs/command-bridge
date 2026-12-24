"""What he had heard of an agent's clips, and when: the news a watch carries back with his words.

An agent that reads his "yes" has to know which of its clips it answers. The time a turn is logged can't say it: that is
seconds after his last word, and a clip can end between his first word and the log. So a turn is held against the clips
from when he STARTED to speak: the last one he had heard to its end by then, and the ones he had not.

Pure: the server keeps the records and passes them in."""
import datetime as dt
import time
from typing import Any

KEEP = 64
"""How many ended clips a lane remembers. A watch returns within hours, and a turn is only held against the newest."""


def ended(ends: dict[str, list], lane: str, clip: str, at: float, said_at: Any = None, cut: bool = False) -> None:
    """Record that `clip` of `lane` ended at `at`, stopped early if `cut`. Its first end stands: a second device's
    receipt for the same clip is no second hearing. A full play does replace a cut one, since he heard the rest."""
    rows = ends.setdefault(lane, [])
    before = next((r for r in rows if r["clip"] == clip), None)
    if before is not None:
        if cut or not before["cut"]:
            return
        rows.remove(before)
        said_at = said_at if said_at is not None else before["said_at"]
    rows.append({"clip": clip, "at": at, "said_at": said_at, "cut": cut})
    del rows[:-KEEP]


def began_at(turn: dict[str, Any]) -> float | None:
    """When he began this turn: `spoke_at`, or for a typed line its own time. None for a spoken turn with no start on
    record, never a guess from the time it was logged, which trails his last word by seconds."""
    began = turn.get("spoke_at")
    if began is None and turn.get("source") == "typed":
        try:
            began = dt.datetime.fromisoformat(str(turn.get("wall"))).timestamp()
        except ValueError:
            return None
    return float(began) if isinstance(began, (int, float)) and not isinstance(began, bool) else None


def clock(epoch: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(epoch))


def fields(news: dict[str, Any]) -> dict[str, str]:
    """`for_turn`'s answer as an agent reads it beside the turn's words."""
    last, late = news.get("heard_last"), news.get("not_ended")
    return {**({"heard_last": f"{last['clip']}, ended {clock(last['ended_at'])}"} if last else {}),
            **({"not_ended": " ".join(late)} if late else {})}


def waiting(rows: list[dict]) -> list[dict]:
    """The clips he has not heard, as an agent reads them: `said_at` as a time of day, left out when unknown."""
    return [{**{k: v for k, v in r.items() if k != "said_at"},
             **({"said_at": clock(r["said_at"])} if r.get("said_at") else {})} for r in rows]


def for_turn(ends: list[dict], waiting: list[dict], began: float) -> dict[str, Any]:
    """`{heard_last?: {clip, ended_at}, not_ended?: [clip, ...]}` for a turn he began at `began`.

    `heard_last`: the last clip that had played to its end by then. `not_ended`: the clips already given to him that
    had not, oldest first: one still playing, one he talked over, one that waits. `waiting` is `[{clip, said_at}]`.
    A clip whose time is unknown is in neither, since which side of his words it fell on is not known."""
    whole = [r for r in ends if not r["cut"] and r["at"] <= began]
    late = [r for r in ends if r["at"] > began] + waiting
    late = [r for r in late if isinstance(r.get("said_at"), (int, float)) and r["said_at"] <= began]
    out: dict[str, Any] = {}
    if whole:
        last = max(whole, key=lambda r: r["at"])
        out["heard_last"] = {"clip": last["clip"], "ended_at": round(last["at"], 1)}
    if late:
        out["not_ended"] = list(dict.fromkeys(r["clip"] for r in sorted(late, key=lambda r: r["said_at"])))
    return out
