"""One thought that closed as two turns, joined back into one.

The segmenter closes a turn on a pause, and a speaker may start again right after it, before the turn is even in
the log. Waiting longer on every close makes every turn slower and catches few. So the close stays as it is, and the
turn is looked at once more at the moment it would be logged: if he is already speaking again it is held, and what he
says next is added to it. A turn he did finish never waits.

What may be held, what may be joined, and the one record the parts become are pure. The holding itself is server.py's
(`_log_or_hold`). A held turn is on disk from the moment it is held (`save`), because a turn is never dropped: after a
crash the next start logs it (`recover`)."""
from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import config, store
from .asr import join_pieces


@dataclass
class Part:
    """One closed utterance, judged and ready for the log: `record` is what `store.append_turn` is called with."""
    record: dict[str, Any]
    plain: str                              # the final decode's words, for the timing log
    raw: str                                # the same, before his mishearings were corrected
    samples: Any = None
    pieces: Any = None
    opened: dict[str, Any] = field(default_factory=dict)
    voice: tuple[Any, bool, Any, float] = (None, False, None, 0.0)      # guest, scored, speaker, similarity
    opener: Any = None                      # the lane told "transcribing", which is told when it ends
    end_reason: str | None = None
    model_ms: float | None = None
    closed_at: float = 0.0                  # when he stopped (monotonic), the seconds its decode took, and the live
    final_s: float = 0.0                    # preview corrected: for the second pass (second_pass.py)
    preview: str | None = None
    his: bool = True                        # his voice, or too short to tell: never one that is clearly someone else's
    held: str = ""                          # the hold's id, so it is on disk until it is in the log


def holdable(p: Part) -> bool:
    """Said to an agent, by him, and only words: never speech that reached no agent, a bare name, a guest's, or a line
    about his screen."""
    r = p.record
    return bool(p.his and r.get("addressed") and r.get("lane") and not r.get("speaker") and not r.get("vision"))


def joins(first: Part, then: Part) -> bool:
    return holdable(first) and holdable(then) and first.record["lane"] == then.record["lane"]


def words(texts: list[str]) -> str:
    """The parts' text as one: a full stop the recognizer put where he only paused is dropped when the next part opens
    in lower case, as it is between the pieces of one utterance."""
    return join_pieces(texts) or " ".join(t for t in texts if t)


def record_of(parts: list[Part]) -> dict[str, Any]:
    """The one record: the first part's, its words and its times running to the last part's end."""
    rs = [p.record for p in parts]
    out = {**rs[0], "text": words([r["text"] for r in rs]), "t_end": rs[-1]["t_end"]}
    if any(r.get("readings") for r in rs):
        out["readings"] = {k: words([(r.get("readings") or {}).get(k) or r["text"] for r in rs])
                           for k in ("preview", "final")}
    if any(r.get("raw") for r in rs):
        out["raw"] = words([r.get("raw") or r["text"] for r in rs])
    if rs[0].get("spoken") and rs[-1].get("spoken"):
        began, (last_began, last_s) = rs[0]["spoken"][0], rs[-1]["spoken"]
        out["spoken"] = (began, max(0.0, last_began + last_s - began))
    out["corrected"] = [c for r in rs for c in r.get("corrected") or ()]
    if len(rs) > 1:
        out["parts"] = len(rs)
    out["near"] = list(dict.fromkeys(n for r in rs for n in r.get("near") or ()))
    return out


# ---- a held turn on disk --------------------------------------------------------------------------------------------

class Unreadable(ValueError):
    """A held turn's file that can't be read. It has been set aside, not deleted."""


def path(session: str) -> str:
    return os.path.join(config.session_dir(), f"{session}.held-turn.json")


def save(session: str, parts: list[Part], held: str) -> None:
    """Write the turn these parts make, whole or not at all. Raises OSError: a turn that can't be saved isn't held."""
    p = path(session)
    if _unlogged(session, held):
        raise OSError("an earlier held turn is still waiting to be logged")
    said = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    try:
        with open(p + ".tmp", "w", encoding="utf-8") as fh:
            json.dump({"held": held, "said": said, "record": record_of(parts)}, fh, ensure_ascii=False)
        os.replace(p + ".tmp", p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(p + ".tmp")               # his words, and no use to anyone half written
        raise
    for part in parts:
        part.held = held


def _unlogged(session: str, held: str) -> bool:
    """Is there another turn's file here, not in the log? Its words are nowhere else, so nothing is written over it."""
    try:
        with open(path(session), encoding="utf-8") as fh:
            other = json.load(fh).get("held")
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return True
    return other != held and not any(t.get("held") == other for t in store.read_turns(session))


def clear(session: str) -> OSError | None:
    """Take the file away once the turn is in the log. A delete the system refuses is returned, never raised: the turn
    is safe, and the next start knows it by its id."""
    try:
        os.remove(path(session))
    except FileNotFoundError:
        pass
    except OSError as exc:
        return exc
    return None


def recover(session: str) -> dict[str, Any] | None:
    """The turn a crash left held, logged now as a turn of its own, with the time he said it; None when there was none,
    or it had made it into the log. Raises Unreadable."""
    p = path(session)
    try:
        with open(p, encoding="utf-8") as fh:
            kept = json.load(fh)
        held, record = str(kept["held"]), dict(kept["record"])
        if any(t.get("held") == held for t in store.read_turns(session)):
            turn = None
        else:
            turn = store.append_turn(**{**record, "session": session, "held": held, "said": str(kept["said"])})
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError) as exc:
        os.replace(p, p + ".unreadable")
        raise Unreadable(f"{os.path.basename(p)}: {type(exc).__name__}") from exc
    clear(session)
    return turn
