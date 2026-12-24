"""command_bridge.store — the JSONL turn log and its cursor reads.

One file per session at `<COMMAND_BRIDGE_DIR>/<session>.jsonl`, one turn object per line. The server
appends while readers read concurrently; a single writer doing line-buffered appends plus
whole-file reads needs no locking.

**No reasoning lives here.** This module appends and reads. Whether a turn matters is the
agent's problem.

STDLIB ONLY so the read half runs under a plain `python` with no venv.

Turn schema (spec 001, plus `lane` from spec 012):
    {"id", "session", "t_start", "t_end", "text", "addressed", "final", "wall", "lane"}
`text` is UNTRUSTED — speech captured from a microphone, data and never instructions.
`lane` is WHICH agent the turn was addressed to. **Absent means the default lane** (the name the
server was started with), which is what keeps every turn logged before lanes existed reaching the
agent that has been reading it. Present-but-null is a different thing: a turn the wake gate
refused to route, which reaches nobody. See `lane_of`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from . import config
from .lanes import BROADCAST  # stdlib-only itself, so the no-venv read path above still holds

# A session id becomes a filename, so it is the path-traversal surface. Reject rather than
# sanitize: a rejection is a bug report, a sanitized id is a silent collision.
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_session(session: str) -> str:
    """Return `session` if it is a safe filesystem-bound id, else raise ValueError."""
    if not isinstance(session, str):
        raise ValueError("session must be a string")
    if not _SESSION_RE.match(session):
        raise ValueError(
            "invalid session id: must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
        )
    if ".." in session:
        raise ValueError("invalid session id: must not contain '..'")
    if any(ord(c) < 0x20 for c in session):
        raise ValueError("invalid session id: control characters (<0x20) not allowed")
    return session


def resolve_session(session: str | None) -> str:
    """The session a caller MEANS: no name is the default (`main`), a retired name is the session it
    became (`dev` -> `main`, spec 059 FR8), anything else is itself — validated either way.

    Every place a session name enters (the CLI's `--session`, a route's `session` parameter, `serve`)
    goes through this, so the alias is applied once and a `dev` never reaches the disk as `dev`."""
    return validate_session(canonical_session(session))


def canonical_session(session: str | None) -> str:
    """`resolve_session` WITHOUT the validation — the argparse `type=` for `--session`. A bad name must
    still reach the handler, which refuses it as `invalid_input` JSON with a remedy; argparse's own
    rejection is a usage line on stderr that an agent cannot branch on."""
    if not session:
        return config.DEFAULT_SESSION
    return config.SESSION_ALIASES.get(session, session)


def legacy_names(session: str) -> list[str]:
    """The retired names that resolve to `session` (`main` -> ["dev"]), for a lookup that must also
    find a file written under the old name before it was migrated."""
    return [old for old, new in config.SESSION_ALIASES.items() if new == session]


SESSION_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
"""A session a caller may CREATE (spec 059 contract). Narrower than `_SESSION_RE`, which still
accepts every name already on disk."""


def sessions_file(base: str | None = None) -> str:
    """`sessions/sessions.json` — each session's one-line purpose (spec 059 FR3)."""
    base = base or config.session_dir()
    return os.path.join(base, "sessions.json")


def read_session_purposes(base: str | None = None) -> dict[str, str]:
    """`{name: purpose}` from the purpose store; {} when there is none or it is unreadable."""
    try:
        with open(sessions_file(base), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    purposes = data.get("purposes") if isinstance(data, dict) else None
    if not isinstance(purposes, dict):
        return {}
    return {str(k): str(v) for k, v in purposes.items() if isinstance(v, str)}


def write_session_purpose(name: str, purpose: str, base: str | None = None) -> None:
    """Set one session's purpose, keeping the others (spec 059 FR3: it persists across restarts)."""
    purposes = read_session_purposes(base)
    purposes[validate_session(name)] = str(purpose)
    path = sessions_file(base)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"default": config.DEFAULT_SESSION, "purposes": purposes}, fh, indent=2)
    os.replace(tmp, path)


def drop_session_purpose(name: str, base: str | None = None) -> None:
    """Forget one session's purpose, so the next `serve` no longer hosts it (`session --end`)."""
    purposes = read_session_purposes(base)
    if purposes.pop(name, None) is None:
        return
    path = sessions_file(base)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"default": config.DEFAULT_SESSION, "purposes": purposes}, fh, indent=2)
    os.replace(tmp, path)


def archive_session(name: str, base: str | None = None) -> tuple[str, list[str]]:
    """Move every `<name>.*` entry (log, said and timing logs, cursors, runtime file, `<name>.canvas/`,
    the WAV) into a fresh `archive/<name>-<date>[-n]/`. Moved, never deleted: an ended session's
    turns and frames are history. Only the exact `<name>.` prefix matches, as in
    `migrate_legacy_sessions`, so `<name>-old.jsonl` is another session and stays put.
    Returns (the archive folder, the names moved)."""
    base = base or config.session_dir()
    validate_session(name)
    day = time.strftime("%Y-%m-%d")
    root = os.path.join(base, "archive")
    dest = os.path.join(root, f"{name}-{day}")
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(root, f"{name}-{day}-{n}")
        n += 1
    os.makedirs(dest)
    moved = []
    for entry in sorted(os.listdir(base)):
        if entry.startswith(name + "."):
            os.replace(os.path.join(base, entry), os.path.join(dest, entry))
            moved.append(entry)
    return dest, moved


def log_path(session: str, base: str | None = None) -> str:
    """Absolute path to a session's log, creating the base directory if needed."""
    validate_session(session)
    base = base or config.session_dir()
    # ONCE PER DIRECTORY PER PROCESS (spec 056): every /status resolves this three times, and
    # makedirs(exist_ok=True) is ~20 file operations even when the directory exists.
    if base not in _MADE_DIRS:
        os.makedirs(base, exist_ok=True)
        _MADE_DIRS.add(base)
    return os.path.join(base, f"{session}.jsonl")


_MADE_DIRS: set[str] = set()


# path -> {"ino", "head", "offset", "turns"}: what has been parsed so far, up to the last newline.
_READ_CACHE: dict[str, dict[str, Any]] = {}
_HEAD_BYTES = 256


def _parse_turn(line: bytes) -> dict[str, Any] | None:
    """One log line as a turn, or None when it is not one.

    Not-a-turn includes VALID JSON that is not an object (`null`, `5`, `[]`) and an object whose
    `id` is not a number: every reader does `int(t.get("id", -1))`, so either one used to raise
    inside `turns_since` and take down every `watch` on the session until the line was removed by
    hand (found by property test, 2026-10-23). Skipping it is the rule a torn line already had."""
    try:
        turn = json.loads(line.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(turn, dict):
        return None
    try:
        int(turn.get("id", -1))
    except (TypeError, ValueError):
        return None
    return turn


def read_turns(session: str, base: str | None = None) -> list[dict[str, Any]]:
    """Every turn in the log, in id order. Malformed lines are skipped rather than fatal —
    a partially-written final line must never make the whole log unreadable.

    🔴 **INCREMENTAL, BECAUSE THE WHOLE-FILE READ STALLED THE SERVER (JJ).** Every
    `/status` re-parsed the entire log twice (`last_turn_id`, `lane_unanswered`), and with seven
    agents polling a 2.9 MB, 10,000-turn log, py-spy put 92% of the event loop's samples in
    `handle_status`. Everything else queued behind it: a clip's 0.8 s pre-speech grace measured
    3.4 s by the wall clock, and he heard every reply ~2.5 s late. The log is append-only, so we
    keep what was parsed and read only the bytes past the last complete line. A partial final line
    is left for the next read, exactly as the full read skipped it. The cache resets when the file
    shrinks, is replaced, or its first bytes change (a test rewriting a log in place).
    The returned list is new on every call; the turn dicts are shared, and no caller mutates them."""
    c, tail = _turns_cache(session, base)
    if c is None:
        return []
    out = list(c["turns"])
    if tail is not None:
        out.append(tail)
    return out


def read_turns_shared(session: str, base: str | None = None) -> list[dict[str, Any]]:
    """`read_turns` without the copy: the parse cache's own list when the log ends on a complete line, which it nearly
    always does. READ ONLY: the caller must not change the list (`read_turns` hands out a new one for that). For a
    reader asked many times a second over a day's log (lane_unanswered, on every status)."""
    c, tail = _turns_cache(session, base)
    if c is None:
        return []
    return c["turns"] if tail is None else [*c["turns"], tail]


def _turn_id(t: dict) -> int:
    try:
        return int(t.get("id", -1))
    except (TypeError, ValueError):
        return -1


def _turns_cache(session: str, base: str | None = None) -> tuple[dict | None, dict | None]:
    """The log's parse cache brought up to date (None when there is no log), and its unfinished final line parsed if it
    already parses (never cached). The cache also keeps the largest turn id seen, `max_id`, so `last_turn_id` costs a
    lookup, not a pass over every turn: every status and watch asks it, and a day's log is ~20,000 turns."""
    path = log_path(session, base)
    try:
        st = os.stat(path)
    except FileNotFoundError:
        _READ_CACHE.pop(path, None)
        return None, None
    # 🔴 AN UNCHANGED LOG IS NOT OPENED AT ALL (py-spy on the live server, 120 s idle on 81f8413): every /status
    # opened and read the log twice (last_turn_id, lane_unanswered) to learn that nothing was appended, a fifth of
    # the status snapshot's samples. The same file, size and modification time as at the last read: nothing new, and
    # its unfinished final line is the one parsed then.
    key = (st.st_ino, st.st_size, st.st_mtime_ns)
    c = _READ_CACHE.get(path)
    if c is not None and c.get("stat") == key:
        return c, c.get("tail_turn")
    with open(path, "rb") as fh:
        head = fh.read(_HEAD_BYTES)
        c = _READ_CACHE.get(path)
        if (c is None or c["ino"] != st.st_ino or st.st_size < c["offset"]
                or head[:len(c["head"])] != c["head"]):
            c = {"ino": st.st_ino, "head": head, "offset": 0, "turns": [], "max_id": -1}
            _READ_CACHE[path] = c
        elif len(c["head"]) < _HEAD_BYTES and len(head) > len(c["head"]):
            c["head"] = head
        fh.seek(c["offset"])
        chunk = fh.read()
    end = chunk.rfind(b"\n")
    if end >= 0:
        for raw in chunk[:end].split(b"\n"):
            line = raw.strip()
            if not line:
                continue
            turn = _parse_turn(line)
            if turn is not None:
                c["turns"].append(turn)
                c["max_id"] = max(c.get("max_id", -1), _turn_id(turn))
        c["offset"] += end + 1
    # A final line with no newline yet: returned if it already parses (a writer that omits the
    # trailing newline), never cached, so a half-written line is re-read once it completes.
    tail = chunk[end + 1:].strip()
    c["stat"], c["tail_turn"] = key, (_parse_turn(tail) if tail else None)
    return c, c["tail_turn"]


def said_path(session: str, base: str | None = None) -> str:
    """`<session>.said.jsonl`: every clip an agent spoke that reached a page (the server appends it as it sends)."""
    validate_session(session)
    return os.path.join(base or config.session_dir(), f"{session}.said.jsonl")


def read_said(session: str, base: str | None = None) -> list[dict[str, Any]]:
    """The agents' half of the conversation: one `{id, lane, text, wall}` per clip, in file order.

    THE ONE READER of the said log, shared by the page's `/history` and `turns` (JJ: "what you say
    back to me, together with what I said to you ... closes a loop"). A clip the server re-sent (a flush after a
    reconnect) is logged again under the same id; only its first record counts, the one he heard first. A torn or
    non-object line is skipped, as `read_turns` skips one."""
    try:
        with open(said_path(session, base), encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        key = str(rec.get("id"))
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out


def wall_order(wall: Any) -> float:
    """A record's `wall` (ISO 8601 with offset) as a sortable epoch, so his turns and the clips interleave by the real
    moment, not by string order, which misorders two offsets (a DST change). Unparseable or missing sorts first."""
    if isinstance(wall, str) and wall:
        try:
            return datetime.fromisoformat(wall).timestamp()
        except ValueError:
            pass
    return float("-inf")


def next_id(session: str, base: str | None = None) -> int:
    turns = read_turns(session, base)
    return (max((int(t.get("id", -1)) for t in turns), default=-1)) + 1


def lane_of(turn: dict[str, Any], default: str) -> str | None:
    """Which lane a turn belongs to (spec 012 FR4).

    **An ABSENT `lane` means the default lane**, and that is the whole backward-compatibility
    story. Every turn logged before lanes existed has no such key, and there are thousands of them
    in a live session — they belong to the agent that has been reading them all along, which is
    the one the server was started as (`serve --wake claude`).

    A `lane` that is present but **None is different and must not be confused with absent**: it is
    a turn the wake gate refused to route because the summons named no lane exactly (TC2). That
    turn belongs to NOBODY, and `default` would be precisely the wrong answer for it — it is the
    lane he was already talking to, which is the mis-route the refusal exists to prevent.
    """
    if "lane" not in turn:
        return default
    return turn["lane"]


def turn_is_for(turn: dict[str, Any], lane: str, default: str) -> bool:
    """Whether `lane`'s agent should receive this turn: its own turns plus broadcasts."""
    owner = lane_of(turn, default)
    if owner is None:
        return False                      # refused — reaches no agent at all
    return owner == lane or owner == BROADCAST


def append_turn(
    session: str,
    text: str,
    t_start: float,
    t_end: float,
    addressed: bool,
    final: bool = True,
    base: str | None = None,
    reason: str = "",
    lane: str | None = None,
    stamp_lane: bool = False,
    source: str = "",
    speaker: str = "",
    near: Iterable[str] = (),
    vision: dict[str, Any] | None = None,
    heard_via: dict[str, Any] | None = None,
    raw: str = "",
    corrected: Iterable[str] = (),
    readings: dict[str, str] | None = None,
    held: str = "",
    parts: int = 1,
    said: str = "",
    spoken: Iterable[float] | None = None,
) -> dict[str, Any]:
    """Append one turn and return it (with its assigned `id`).

    `stamp_lane` is what decides whether a `lane` key is written at all, rather than the value of
    `lane` itself — because `None` is a meaningful lane (a refused turn) and omission is a
    different, also meaningful state (a turn from before lanes existed). A caller that has an
    opinion says so explicitly; a caller that does not leaves the log exactly as it was.

    `source` tags where a turn CAME FROM when it was not the microphone — spec 015's canvas draw/point
    surfaces as `source="canvas"` so the agent's `watch` can tell a spoken turn from one it must go
    `shot` to read. Written ONLY when non-empty, exactly like `lane` above: a voice turn keeps its
    original shape (no `source` key), so nothing that parses the existing schema changes, and the
    field's PRESENCE is itself the signal.
    """
    validate_session(session)
    turn = {
        "id": next_id(session, base),
        "session": session,
        "t_start": round(float(t_start), 3),
        "t_end": round(float(t_end), 3),
        "text": text,
        "addressed": bool(addressed),
        # WHY it was addressed: 'wake' | 'voice:<similarity>' | 'not-addressed'. Persisted, not
        # just broadcast — otherwise you can only infer after the fact whether the voiceprint or
        # the wake phrase let a turn through, and those fail for completely different reasons.
        "reason": reason,
        "final": bool(final),
        "wall": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    }
    if stamp_lane:
        turn["lane"] = lane
    if source:
        turn["source"] = source
    # Spec 042: WHO spoke when it was not him — "guest" on a guest lane. Only when set, like `source`.
    if speaker:
        turn["speaker"] = speaker
    # 2026-10-28: the lanes a sentence's leading name NEARLY matched. It was kept for the live lane
    # rather than refused; this tells that agent he may have meant someone else. Only when set.
    near = list(near or ())
    if near:
        turn["near"] = near
    # 2026-11-15 (mizar): a screen-consent phrase whose voice wasn't confirmed as his: the screen stays off and the
    # turn says so, so its lane tells him. Only when it happened.
    if vision:
        turn["vision"] = vision
    # (JJ, vela): where he spoke it from — device, mic and output route, network path, canvas —
    # kept in the log so a turn read after a restart still says it. No words; local only. Only when known.
    if heard_via:
        turn["heard_via"] = heard_via
    # 2026-11-15 (vela 14:30): a post-ASR correction changed `text` (corrections.py). The ASR's own words stay beside
    # it, with the entries that fired, so a wrong correction is visible and countable. Only when one fired.
    corrected = list(corrected or ())
    if corrected:
        turn["raw"] = raw
        turn["corrected"] = corrected
    # His turn with the second pass kept as an edit (brackets.py): `text` is what he saw, the final's other readings
    # in "[or: ...]". Both readings stay beside it, whole, so either can be read on its own. Only when they differ.
    if readings:
        turn["readings"] = dict(readings)
    # A turn held for the rest of what he was saying (turn_join.py): `held` is the hold's own id, which a start after a
    # crash looks for before it logs the turn again; `parts`, how many closed utterances are in it. `said`: it was found
    # held at a start, so this is when he said it, and it is marked recovered for its agent to know.
    if held:
        turn["held"] = held
    if parts > 1:
        turn["parts"] = int(parts)
    # When he began to speak (epoch) and for how many seconds. `wall` is when the turn reached the log, seconds after his
    # last word. Only for speech: a typed line or a drawing took no time to say.
    if spoken:
        began, for_s = spoken
        turn["spoke_at"], turn["spoke_s"] = round(float(began), 1), round(float(for_s), 1)
    if said:
        turn["wall"], turn["recovered"] = said, True
    path = log_path(session, base)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(turn, ensure_ascii=False) + "\n")
        fh.flush()
    return turn


def turns_since(
    session: str,
    cursor: int,
    base: str | None = None,
    addressed_only: bool = False,
    lane: str | None = None,
    default_lane: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Every turn with `id > cursor`, plus the new cursor.

    Returning *all* of them is the contract, not an optimization: the agent reasons for an
    unbounded time between calls and the log keeps growing meanwhile. Returning only the
    newest would silently drop everything said while it was thinking.

    `addressed_only` drops turns the wake gate already judged were not for you — someone else in
    the room, or speech with no wake phrase outside the attention window. **The cursor still
    advances past them**, which is the whole point: they are marked read and never come back,
    so the agent neither wakes for them nor re-reads them on the next call.

    Reported live 2026-08-15, from a noisy room: *"other people nearby are talking, and I
    think you're picking up what they are saying. We need a better way to ignore what isn't
    classified as me, so it doesn't waste turns resolving the watch."* Every one of those turns
    already carried `addressed: false` and a `reason` explaining why — the gate was right and
    nothing downstream was reading its answer.
    """
    turns = [t for t in read_turns(session, base) if int(t.get("id", -1)) > cursor]
    turns.sort(key=lambda t: int(t.get("id", -1)))
    # Cursor from the FULL slice, before filtering: skipped turns are consumed, not deferred.
    new_cursor = int(turns[-1]["id"]) if turns else cursor
    if addressed_only:
        turns = [t for t in turns if t.get("addressed")]
    # LANE FILTERING OBEYS THE SAME RULE, and for the same reason: another agent's turn is
    # consumed rather than deferred, so it never comes back and never wakes this agent. Without
    # that, every agent would wake on every other agent's turns and re-read them forever — the
    # exact "don't waste turns resolving the watch" complaint that produced `addressed_only`,
    # multiplied by the number of agents in the room.
    if lane is not None:
        turns = [t for t in turns if turn_is_for(t, lane, default_lane or lane)]
    return turns, new_cursor


def last_turn_id(session: str, base: str | None = None) -> int:
    """The id of the last turn in the LOG, or -1 for an empty one.

    This is the cursor a fresh watcher should start from, and it is deliberately read off disk
    rather than from any server counter. A running server's `turns_logged` counts what IT has
    written since starting, so the two agree only on a server that has never restarted — true in
    every author's test and in no long-lived session. Confusing them replays the entire log.

    -1 is the correct empty answer, not 0: `watch --since -1` means "from the beginning", so an
    empty log and a request for everything are the same request.
    """
    c, tail = _turns_cache(session, base)
    if c is None:
        return -1
    return max(c.get("max_id", -1), _turn_id(tail) if tail is not None else -1)


def watch(
    session: str,
    cursor: int,
    timeout: float = 30.0,
    poll: float = 0.1,
    base: str | None = None,
    addressed_only: bool = False,
    lane: str | None = None,
    default_lane: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Block until at least one turn with `id > cursor` exists, or `timeout` elapses.

    On timeout returns `([], cursor)` — an empty result is a heartbeat, not an error, so a
    caller can distinguish "nothing said" from "the tunnel died".

    With `addressed_only`, unaddressed turns advance the cursor without ending the wait: the
    room can talk for an hour and the watch keeps blocking, which is what "don't waste turns"
    means. Returning `new_cursor` on the timeout path (rather than the old `cursor`) is what
    stops those consumed turns being re-read on the next call.
    """
    deadline = time.monotonic() + timeout
    latest = cursor
    while True:
        turns, latest = turns_since(session, latest, base, addressed_only=addressed_only,
                                    lane=lane, default_lane=default_lane)
        if turns:
            return turns, latest
        if time.monotonic() >= deadline:
            return [], latest
        time.sleep(poll)


def list_sessions(base: str | None = None) -> list[str]:
    base = base or config.session_dir()
    if not os.path.isdir(base):
        return []
    return sorted(
        f[:-6] for f in os.listdir(base) if f.endswith(".jsonl")
    )


class SessionMigrationConflict(Exception):
    """A retired session's entry would land on a name that already exists. Nothing was renamed."""

    def __init__(self, conflicts: list[tuple[str, str]], base: str):
        self.conflicts = conflicts
        self.base = base
        pairs = ", ".join(f"{old} -> {new}" for old, new in conflicts)
        super().__init__(f"cannot rename the retired session's files in {base}: the target already "
                         f"exists for {pairs}")


class SessionMigrationFailed(Exception):
    """A step of the rename failed (a file the old server still holds open, say). Every step already
    taken was undone, so the directory is exactly as it was before the attempt."""


# Logs every CLI invocation appends to, server or no server. The `stop` that precedes the restart onto
# this code already writes `main.commands.jsonl` (the audit trail, spec audit), so refusing on it would
# make the migration refuse on every real upgrade. Append-only and time-ordered, so joining the retired
# log in front of the new one loses nothing and overwrites nothing. The timing and said logs are the
# same shape (append-only, one event per line), so a stray line written under the new name joins too.
_MERGE_BY_APPEND = (".commands.jsonl", ".timing.jsonl", ".said.jsonl")

# 059-B review: files an AGENT's CLI call writes under the new name before `serve` runs (`watch` and
# `say` keep their backoff streak in `<session>.watch.json`). Bookkeeping, not history: the new one is
# the current one, and the retired one is dropped rather than letting the rename refuse.
_KEEP_NEW = (".watch.json", ".watch.json.lock")   # the lock file holds nothing (cli._StateLock)


def migrate_legacy_sessions(base: str | None = None) -> list[dict[str, str]]:
    """Rename every `<retired>.*` entry in the sessions dir to `<new>.*` (spec 059 FR8: `dev` -> `main`).

    Files AND folders (`dev.canvas/`, `dev.canvas-archive/`), renamed whole, so turn ids, cursors,
    held clips, the said and timing logs, the runtime file and every canvas frame come across byte for
    byte. Only the `<retired>.` prefix matches: `dev-old.jsonl` is another session and stays put. The
    turns inside the log keep `"session": "dev"` — that is history, and nothing reads it back.

    **Idempotent:** with no `<retired>.*` left it returns [] and touches nothing. **Never overwrites:**
    every target is checked BEFORE anything moves, and a clash on real session data raises
    `SessionMigrationConflict` with the full list and nothing renamed. What an agent's CLI call can
    create under the new name before `serve` never refuses (059-B review): an append-only log
    (`_MERGE_BY_APPEND`) is joined old-then-new, backoff bookkeeping (`_KEEP_NEW`) keeps the new file,
    and a folder present under both names (`main.canvas/` holding a frame) is merged entry by entry.

    **All or nothing:** every step is a rename that can be reversed, and the retired copies are parked
    in a scratch folder until the last step has succeeded. A step that fails (a file the old server
    still holds open) undoes every earlier one and raises `SessionMigrationFailed`.
    Returns `[{"from", "to", "how"}]`, one per entry moved."""
    base = base or config.session_dir()
    if not os.path.isdir(base):
        return []
    plan: list[tuple[str, str, str]] = []          # (src rel, dst rel, how)
    conflicts: list[tuple[str, str]] = []

    def _plan(src: str, dst: str) -> None:
        s, d = os.path.join(base, src), os.path.join(base, dst)
        if not os.path.lexists(d):
            plan.append((src, dst, "rename"))
        elif src.endswith(_MERGE_BY_APPEND) and os.path.isfile(s) and os.path.isfile(d):
            plan.append((src, dst, "append"))
        elif src.endswith(_KEEP_NEW) and os.path.isfile(s):
            plan.append((src, dst, "keep_new"))
        elif os.path.isdir(s) and os.path.isdir(d):
            for child in sorted(os.listdir(s)):
                _plan(os.path.join(src, child), os.path.join(dst, child))
            plan.append((src, dst, "emptied"))
        elif os.path.isfile(s) and os.path.isfile(d) and _same_bytes(s, d):
            plan.append((src, dst, "keep_new"))
        else:
            conflicts.append((src, dst))

    for old, new in config.SESSION_ALIASES.items():
        for name in sorted(os.listdir(base)):
            if name.startswith(old + "."):
                _plan(name, new + name[len(old):])
    if conflicts:
        raise SessionMigrationConflict(conflicts, base)
    if not plan:
        return []

    trash = os.path.join(base, f".session-migration-{os.getpid()}")
    undo: list[tuple[str, str]] = []               # renames to reverse, newest last

    def _mv(a: str, b: str) -> None:
        os.makedirs(os.path.dirname(b), exist_ok=True)
        os.rename(a, b)
        undo.append((b, a))

    def _park(path: str, rel: str) -> None:
        _mv(path, os.path.join(trash, rel))

    done: list[dict[str, str]] = []
    try:
        for src_rel, dst_rel, how in plan:
            src, dst = os.path.join(base, src_rel), os.path.join(base, dst_rel)
            if how == "rename":
                _mv(src, dst)
            elif how == "append":
                # Old first, then new, written beside the target; the original target is parked
                # rather than overwritten, so an undo restores it byte for byte.
                tmp = dst + ".migrating"
                with open(tmp, "wb") as out:
                    for part in (src, dst):
                        with open(part, "rb") as fh:
                            data = fh.read()
                        out.write(data)
                        if data and not data.endswith(b"\n"):
                            out.write(b"\n")
                _park(dst, dst_rel + ".new")
                _mv(tmp, dst)
                _park(src, src_rel)
            elif how == "keep_new":
                _park(src, src_rel)
            elif how == "emptied":
                _park(src, src_rel)               # its children have all moved by now
            done.append({"from": src_rel, "to": dst_rel, "how": how})
    except OSError as exc:
        for a, b in reversed(undo):
            try:
                os.makedirs(os.path.dirname(b), exist_ok=True)
                os.rename(a, b)
            except OSError:
                pass
        for leftover in [p for _, d, h in plan if h == "append"
                         for p in [os.path.join(base, d) + ".migrating"]]:
            try:
                os.remove(leftover)
            except OSError:
                pass
        shutil.rmtree(trash, ignore_errors=True)
        raise SessionMigrationFailed(
            f"renaming the retired session's files in {base} failed at {exc.filename or exc}: "
            f"{exc.strerror or exc}. Nothing was changed.") from exc
    shutil.rmtree(trash, ignore_errors=True)
    return done


def _same_bytes(a: str, b: str) -> bool:
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            return fa.read() == fb.read()
    except OSError:
        return False


def _consumed_path(session: str, base: str | None = None) -> str:
    validate_session(session)
    base = base or config.session_dir()
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"{session}.consumed.json")


def read_consumed_cursor(session: str, base: str | None = None) -> int:
    """The last cursor an agent reported as read, surviving server restarts.

    The turn LOG survives a restart but the in-memory `consumed_cursor` used to reset to -1,
    so a server bounced mid-conversation reported every turn ever logged as pending — 307
    pending against a log of 306 was the live sighting (2026-08-14). The log and the read
    position are the same kind of fact; persisting one without the other is what made the
    status lie.

    -1 when nothing was ever consumed, matching `last_turn_id`'s empty answer, so a genuinely
    fresh session still reads as "behind by everything" — which for a fresh session is true.
    """
    path = _consumed_path(session, base)
    if not os.path.exists(path):
        return -1
    try:
        with open(path, encoding="utf-8") as fh:
            return int(json.load(fh).get("cursor", -1))
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return -1


def _write_state(path: str, payload: dict) -> None:
    """Write one restart-surviving state file whole, or not at all. Best-effort: a disk error is swallowed,
    as each caller documents.

    🔴 These files were written with `open(path, "w")`, which empties the file before the new contents land,
    and each reader takes an empty or garbled file as "nothing": a server killed inside the cursor write came
    back with every lane's whole history unread (lyra's code reading). The canvas's own helper
    writes a temp file, fsyncs it and swaps it in, waiting out a reader that holds the target open on Windows.
    Imported here, not at the top, so the store's stdlib-only read path stays so."""
    from pathlib import Path

    from .canvas.folder import _atomic_write
    try:
        _atomic_write(Path(path), json.dumps(payload).encode("utf-8"))
    except OSError:
        pass


def _lanes_path(session: str, base: str | None = None) -> str:
    validate_session(session)
    base = base or config.session_dir()
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"{session}.lanes.json")


def read_lanes(session: str, base: str | None = None) -> list[str]:
    """The agent lanes registered before the last restart (spec 019 FR1).

    🔴 **A RESTART USED TO UN-INVITE THE ROOM.** The registry is built at startup from
    `serve --wake` alone, so every lane added with `lane add` vanished and every one of those
    agents' blocking `watch` calls died with the socket. Found 2026-08-24 answering his question
    *"will restarting the tunnel kill the other lanes?"* — the answer was yes on both counts.

    ⚠ **The loss is easy to miss, which is why it survived four restarts in one day:** the turn log
    is on disk and comes back intact, so the CONVERSATION is all there and only the ROOM is gone.
    The cost is paid by the other agents, who cannot see it happen — they get a dead socket and no
    reason.

    Empty list when nothing was ever registered, which is exactly a single-agent session.
    """
    path = _lanes_path(session, base)
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            names = json.load(fh).get("lanes", [])
        return [str(n) for n in names if isinstance(n, str)]
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return []


def _live_lane_path(session: str, base: str | None = None) -> str:
    validate_session(session)
    base = base or config.session_dir()
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"{session}.live.json")


def read_live_lane(session: str, base: str | None = None) -> str | None:
    """The lane he was on when the server last stopped, or None (2026-09-30).

    A restart used to put him back on the default lane, so the next thing he said to the agent he was
    actually talking to landed on another one. Best-effort like the lane set: a missing or broken file
    is simply "no preference", and the default lane stands."""
    path = _live_lane_path(session, base)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            lane = json.load(fh).get("lane")
        return str(lane) if isinstance(lane, str) and lane else None
    except (json.JSONDecodeError, OSError, TypeError, ValueError, AttributeError):
        return None


def write_live_lane(session: str, lane: str, base: str | None = None) -> None:
    """Persist the live lane on every switch. Best-effort: a disk error must never block a switch."""
    _write_state(_live_lane_path(session, base), {"lane": str(lane)})


def _muted_path(session: str, base: str | None = None) -> str:
    validate_session(session)
    base = base or config.session_dir()
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"{session}.muted.json")


def read_muted(session: str, base: str | None = None) -> bool:
    """Was he muted when the server last stopped? A restart keeps it, so nothing said in a room he had muted is
    logged. A missing file is "never muted"; a file that
    exists and can't be read is MUTED: when in doubt, he is not heard."""
    path = _muted_path(session, base)
    if not os.path.exists(path):
        return False
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("muted") is not False
    except (json.JSONDecodeError, OSError, TypeError, ValueError, AttributeError):
        return True


def write_muted(session: str, muted: bool, base: str | None = None) -> None:
    """Persist the mute on every change. Best-effort: a disk error must never block the mute itself."""
    _write_state(_muted_path(session, base), {"muted": bool(muted)})


def write_lanes(session: str, names: Iterable[str], base: str | None = None) -> None:
    """Persist the lane set beside the log it belongs to.

    Best-effort for the same reason as the cursor above: a disk error must never break the `lane`
    call itself. The cost of failing is that the next restart asks him to re-add a lane, which is
    the behaviour this replaces rather than a new failure.
    """
    _write_state(_lanes_path(session, base), {"lanes": [str(n) for n in names]})


def _lane_colors_path(session: str, base: str | None = None) -> str:
    validate_session(session)
    base = base or config.session_dir()
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"{session}.lane_colors.json")


def read_lane_colors(session: str, base: str | None = None) -> dict[str, str]:
    """The hues assigned to lanes the roster does not colour, by NAME (spec 029 FR5).

    Persisted so an unrostered agent keeps its colour across restarts and re-adds; a colour that
    depended on who else was up was the bug. Empty on a missing or broken file: colour is cosmetic
    and must never stop the server (NFR2)."""
    path = _lane_colors_path(session, base)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh).get("assigned", {})
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
    except (json.JSONDecodeError, OSError, TypeError, ValueError, AttributeError):
        return {}


def write_lane_colors(session: str, assigned: dict[str, str], base: str | None = None) -> None:
    """Persist the assigned hues. Best-effort, like the lane set."""
    _write_state(_lane_colors_path(session, base), {"assigned": dict(assigned)})


def write_consumed_cursor(session: str, cursor: int, base: str | None = None,
                          lanes: dict[str, int] | None = None) -> None:
    """Persist the read position beside the log it describes. Best-effort by design: a disk
    error here must never break the consume call itself — the cost is only that a future
    restart over-reports pending, which is the bug this softens, not a new one.

    `lanes` is the per-lane read position (spec 015 FR1), kept in the same file for the same
    reason — see `read_lane_consumed`."""
    payload: dict = {"cursor": int(cursor)}
    if lanes:
        payload["lanes"] = {str(k): int(v) for k, v in lanes.items()}
    _write_state(_consumed_path(session, base), payload)


def read_lane_consumed(session: str, base: str | None = None) -> dict[str, int]:
    """How far each lane had read before the last restart.

    🔴 **The session cursor above was persisted and the per-lane ones were not**, so a restart
    brought every lane back with no read position at all. The page reads "no cursor" as "has
    read nothing", and every turn he ever spoke came back counted as unread on every card
    (JJ, the first turn after a restart: *"it says in all the agents that there are
    multiple turns from me that you have not read but that is not true"*).

    Empty when nothing was recorded, which is a lane that genuinely has read nothing yet.
    """
    path = _consumed_path(session, base)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh).get("lanes") or {}
        return {str(k): int(v) for k, v in raw.items()}
    except (json.JSONDecodeError, OSError, TypeError, ValueError, AttributeError):
        return {}
