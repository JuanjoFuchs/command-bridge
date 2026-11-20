"""`fleet relay`: tell a worker what JJ ruled, quoting him, and tell him it was passed on, as ONE action.

magnus's fleet actions, item 1 (2026-11-13; magnus 17:32:49 "GO"): 736 quoted briefs, 678 followed by a say
within two calls. The failure was 45 relays where the brief went out and the say was then refused: the worker
acted on a ruling, and JJ never heard that it had been passed on.

So the say goes FIRST, and the brief only after it was accepted. A refused say sends nothing: he has said
something this lead has not read, which may change the ruling, so nobody acts on it yet. Everything that could
make the brief fail (an unknown worker, an empty note) is checked before the say, so "both or neither" holds as
far as the tool can know. The quote is read from the turn log (`--turn`), so his words and time are never
retyped.

Pure: the CLI does the I/O.
"""
from __future__ import annotations

import re
from typing import Any


def quote_of(turn: dict[str, Any]) -> tuple[str, str]:
    """(his words, HH:MM:SS) from a logged turn. `wall` is ISO local time; anything shorter gives ''."""
    text = " ".join(str(turn.get("text") or "").split())
    wall = str(turn.get("wall") or "")
    at = wall[11:19] if len(wall) >= 19 and wall[10] == "T" else ""
    return text, at


def brief_text(lead: str, at: str, quote: str, note: str | None) -> str:
    """The relay's brief, in the shape leads already send: `[from <lead>] JJ, HH:MM:SS: '<words>' <note>`."""
    head = f"[from {lead}] JJ" + (f", {at}" if at else "") + f": '{quote}'"
    note = " ".join((note or "").split())
    return f"{head} {note}" if note else head


TIME_RE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")


def valid_at(at: str) -> bool:
    """A clock time he could have said it at: HH:MM or HH:MM:SS, in range (vela: '99:99' passed on shape)."""
    m = TIME_RE.fullmatch(at or "")
    return bool(m) and int(m[1]) < 24 and int(m[2]) < 60 and int(m[3] or 0) < 60


def say_key(text: str) -> str:
    """The server's "same sentence" test for `duplicate_held` (server._say_key, spec 028 FR3), copied so this
    module stays pure; a test pins the two together."""
    return " ".join(str(text or "").split()).strip(" .!?,;:—-").casefold()


_NTH = ["", " again", " again, a third one", " again, a fourth one", " again, a fifth one", " again, a sixth one",
        " again, a seventh one", " again, an eighth one", " again, a ninth one", " again, a tenth one"]


def default_tell(worker: str, held: list[str]) -> str:
    """What he hears when the lead writes no `--tell`: "Passed to <worker>." Naming the worker kept relays to two
    workers apart (mizar on 842e3b2). A second relay to the SAME worker while the first clip is still held said
    the same words and was refused `duplicate_held` (vela 2026-11-13), so the clip counts up past whatever is
    still held on the lane: "... again.", "... again, a third one." Never his own words back (no
    read-back of his request). `held` = the texts of the lane's unheard clips."""
    taken = {say_key(t) for t in held}
    for n in range(1, 1000):
        tail = _NTH[n - 1] if n <= len(_NTH) else f" again, number {n}"
        clip = f"Passed to {worker}{tail}."
        if say_key(clip) not in taken:
            return clip
    return f"Passed to {worker}."


def say_accepted(result: Any) -> bool:
    """Did the say go through (spoken, queued, or held for when he is back)? A refusal carries `code`; a
    transport failure carries `error`. Only an accepted say lets the brief go out."""
    return isinstance(result, dict) and not result.get("code") and not result.get("error")
