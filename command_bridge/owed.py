"""What a lead lane owes him (spec 069): frames he hasn't seen, briefs he hasn't heard, questions left open.

A lead lane (spec 037) is the one agent that talks to him, so the team's work reaches him only through it. This module
keeps one append-only ledger per session, `sessions/<session>.owed.jsonl`, of the facts the tool already sees go by,
and counts what is still owed. Append-only so a crash loses at most the line being written and a restart reads
everything back. No model and no expiry: every item closes by an act of the lead.

Records (`k` is the kind, `at` epoch seconds):
- `baseline {lane, frames: {id: [mtime, sha]}}`: the first count of a lead lane; the frames on it then count as shown as
  they were (the queue starts at 0).
- `brief {id, lane, from}`: a brief into a lead lane, numbered for the session.
- `question {turn, lane}`: a turn addressed to a lead lane that asks a question. The turn id only, never his words: the
  text stays in the turn log, and keeping his words in a second file is not this tool's call.
- `copied {lane, frame, from}`: `canvas copy` put a worker's frame on a lane.
- `shown {lane, frame, sha}`: a `point --look` on the live lead lane, which moves the camera there now, with the content
  hash he was shown: an edit is judged by content, so a re-copy of the same bytes is no change.
- `said {clip, lane, answers, show, sha}`: an accepted say that answers items or shows a frame. It closes them only once he
  has HEARD it: until then they count as pending on that clip.
- `closed {lane, before, n, reason}`: the lead closed every item on its lane older than `before` at once (`owed --close-*
  --confirm`), with how many it saw and why: the queue of sessions already handled, never brought again.
- `played {clip}` / `unheard {clip}`: that clip's fate. Played through closes what it carried; any other end (cut,
  dropped, retracted, superseded, failed) leaves them open again.

The counting core (`count`) is pure: records, the frames on disk and a clock in, the queue out."""
from __future__ import annotations

import bisect
import contextlib
import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

from . import config, loopcost

SUFFIX = ".owed.jsonl"
OLDEST_N = 3
"""How many of the oldest open items a say result names. Enough to act on the worst without reading a list aloud."""

_QUESTION = re.compile(r"\?(?=[\s\"'”)\]!?.,;:]|$)")
"""A sentence that ends with a question mark: the recognizer's own punctuation, so no model reads intent."""

_ID = re.compile(r"^([bt])(\d+)$")

_lock = threading.RLock()
_cache: dict[str, tuple[int, list[dict[str, Any]]]] = {}
"""path -> (bytes read, records): read on from where it stopped, so a count never re-reads the whole ledger."""


@contextlib.contextmanager
def _locked() -> Generator[None, None, None]:
    """The ledger lock, its acquire charged as `owed.lock_wait`. Each step of a count is charged by name (`owed.*` in
    loop_cost's parts) because a lead's say waited ~0.6 s in `_owed_said` on ~47 ms of CPU, and nothing said on what."""
    with loopcost.part("owed.lock_wait"):
        _lock.acquire()
    try:
        yield
    finally:
        _lock.release()


def path(session: str) -> Path:
    return Path(config.session_dir()) / f"{session}{SUFFIX}"


def is_question(text: str | None) -> bool:
    return bool(_QUESTION.search(text or ""))


def parse_answers(raw: Any) -> list[str]:
    """`b41,t28512` (or a list) as normalized ids; anything not `b<n>` / `t<n>` is dropped by `bad_answers`' caller."""
    items = raw if isinstance(raw, list) else str(raw or "").split(",")
    return [str(i).strip().lower() for i in items if str(i).strip()]


def bad_answers(ids: list[str]) -> list[str]:
    return [i for i in ids if not _ID.match(i)]


def load(session: str) -> list[dict[str, Any]]:
    """Every record in the session's ledger. Only whole lines are taken: one being written is read next time."""
    p = path(session)
    key = str(p)
    with loopcost.part("owed.load"), _locked():
        done, recs = _cache.get(key, (0, []))
        try:
            size = p.stat().st_size
        except OSError:
            _cache.pop(key, None)
            return []
        if size < done:                     # replaced or truncated: start over
            done, recs = 0, []
        if size > done:
            with open(p, "rb") as fh:
                fh.seek(done)
                chunk = fh.read(size - done)
            end = chunk.rfind(b"\n") + 1
            for line in chunk[:end].splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue                # a torn line from a crash: skipped, never fatal
                if isinstance(r, dict) and r.get("k"):
                    recs.append(r)
            done += end
        _cache[key] = (done, recs)
        return list(recs)


def record(session: str, k: str, **fields: Any) -> dict[str, Any]:
    """Append one record (stamped `at` unless given) and return it. The clock is not rounded: a frame's file time is
    not either, and a show rounded down to before the write it showed read as a frame changed since."""
    rec = {"k": k, **fields}
    rec.setdefault("at", time.time())
    line = (json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    p = path(session)
    with loopcost.part("owed.record"), _locked():
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "ab") as fh:
            fh.write(line)
    return rec


def next_brief_id(session: str) -> int:
    return 1 + max((int(r.get("id") or 0) for r in load(session) if r.get("k") == "brief"), default=0)


def record_brief(session: str, lane: str, sender: str | None) -> str:
    """Number a brief into a lead lane and record it; the id the watch prints beside it (`b41`)."""
    with _locked():
        n = next_brief_id(session)
        record(session, "brief", id=n, lane=lane, **({"from": sender} if sender else {}))
    return f"b{n}"


def pending_clips(session: str) -> set[str]:
    """Clips that carried something owed and have no fate yet."""
    said, done = set(), set()
    for r in load(session):
        if r.get("k") == "said" and r.get("clip"):
            said.add(str(r["clip"]))
        elif r.get("k") in ("played", "unheard") and r.get("clip"):
            done.add(str(r["clip"]))
    return said - done


def scan(lane_dir: Path) -> dict[str, tuple[float, Path]]:
    """id -> (mtime, file) of every frame that can be owed: not a `_` file, not a live frame, not archived (FR7)."""
    from .canvas import folder as canvas_folder
    out: dict[str, tuple[float, Path]] = {}
    try:
        with os.scandir(lane_dir) as it:
            for e in it:
                if e.name.startswith("_"):
                    continue
                kk = canvas_folder.kind_of(e.name)
                if not kk or kk[0] == "live":
                    continue
                if not canvas_folder.is_frame(Path(e.path), e.is_dir()):
                    continue
                out[kk[1]] = (e.stat().st_mtime, Path(e.path))
    except OSError:
        pass
    # An image a document on the lane embeds is part of that document, not a card of its own, so it is owed as the
    # document (its bytes are in the document's hash, `file_sha`). WHICH images: the page's own rule (`_embedded`), so
    # the count equals what his page draws: only while the document is not hidden for age, and not an image shown
    # alone recently. Fed from disk here (each frame's kind, a document's text, `shown` from index.json, hidden by the
    # same `expired` the render filter uses), because `status` counts with no server.
    from .canvas import server as canvas_server
    from .config import canvas_frame_max_age_s
    now, max_age = time.time(), canvas_frame_max_age_s()
    shown = canvas_folder._shown_map(Path(lane_dir))
    frames: dict[str, dict[str, Any]] = {}
    for fid, (mtime, p) in out.items():
        kk = canvas_folder.kind_of(p.name)
        f: dict[str, Any] = {"id": fid, "kind": kk[0] if kk else "", "file": p.name, "mtime": mtime,
                             "shown_at": shown.get(p.name)}
        if f["kind"] in canvas_server.DOCUMENT_KINDS:
            try:
                f["content"] = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                pass
        f["hidden"] = canvas_folder.expired(f, now, max_age)
        frames[fid] = f
    inside = canvas_server._embedded(frames)
    # A document's time is its own file's or its newest picture's, video's or audio's (the media `file_sha` hashes):
    # a new picture under an untouched page is an edit, and the hash is only re-read when this time moves.
    for fid, f in frames.items():
        if isinstance(f.get("content"), str):
            for name in canvas_folder.media_refs(f["content"]):
                if Path(name).suffix.lower() in canvas_folder.SERVED_TYPES:
                    try:
                        out[fid] = (max(out[fid][0], (Path(lane_dir) / name).stat().st_mtime), out[fid][1])
                    except OSError:
                        pass
    return {f: v for f, v in out.items() if f not in inside}


def frames_on_disk(lane_dir: Path) -> dict[str, float]:
    return {f: m for f, (m, _p) in scan(lane_dir).items()}


def file_sha(p: Path | None) -> str | None:
    """What he sees of the frame: its file AND the pictures, video and audio it names beside it (the media `canvas copy`
    brings along). So a re-copy of the same bytes never reads as changed, and one with a new picture under the same html
    does. A named sibling that is missing hashes as missing."""
    if p is None:
        return None
    from .canvas import folder as canvas_folder
    try:
        data = p.read_bytes()
    except OSError:
        return None
    h = hashlib.sha256(data)
    refs = canvas_folder.media_refs(data.decode("utf-8", errors="ignore"))
    for name in sorted(refs):
        if Path(name).suffix.lower() not in canvas_folder.SERVED_TYPES:
            continue
        h.update(b"\0" + name.encode("utf-8") + b"\0")
        try:
            h.update(hashlib.sha256((p.parent / name).read_bytes()).digest())
        except OSError:
            h.update(b"missing")
    return h.hexdigest()[:16]


def frame_sha(lane_dir: Path, fid: str) -> str | None:
    """The content hash of frame `fid` in `lane_dir` now, for a show record."""
    with loopcost.part("owed.frame_sha"):
        hit = scan(lane_dir).get(fid)
        return file_sha(hit[1]) if hit else None


def age(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def count(records: list[dict[str, Any]], lane: str, frames: dict[str, float], now: float,
          sha_of: Callable[[str], str | None] | None = None) -> list[dict[str, Any]]:
    """PURE but for `sha_of`. Every item `lane` still owes him, oldest first: {kind, id, since, state, clip?}.

    kind: frame | changed | brief | question. state: open, or pending while a clip carrying it waits to be heard.
    `sha_of(frame id)` gives a frame's content hash now; it is asked only for a frame whose mtime is past its last show,
    and when the content is what he was shown, an mtime alone (a re-copy, a touch) is not a change."""
    mine = [r for r in records if r.get("lane") == lane or r.get("k") in ("played", "unheard")]
    fate: dict[str, tuple[str, float]] = {}
    for r in mine:
        if r.get("k") in ("played", "unheard") and r.get("clip"):
            fate.setdefault(str(r["clip"]), (r["k"], float(r.get("at") or 0)))
    said = [r for r in mine if r.get("k") == "said" and r.get("lane") == lane]

    def heard(r: dict) -> float | None:
        f = fate.get(str(r.get("clip") or ""))
        return f[1] if f and f[0] == "played" else None

    def waiting(r: dict) -> bool:
        return str(r.get("clip") or "") not in fate

    baseline = next((r for r in mine if r.get("k") == "baseline"), None)
    base_at = float(baseline.get("at") or 0) if baseline else now
    # Each frame at the baseline counts as shown as it was then: its own mtime, not the record's clock, which a file
    # clock a hair ahead of `time.time()` would put before it and read as an edit.
    raw = (baseline.get("frames") if baseline else frames) or {}
    base_frames = raw if isinstance(raw, dict) else dict.fromkeys(raw, base_at)

    items: list[dict[str, Any]] = []

    # FRAMES: shown by a point --look, or by a say --show he heard. Each show keeps (when, the content he saw).
    shows: dict[str, tuple[float, str | None]] = {}

    def saw(fid: str, t: float, sha: str | None) -> None:
        if fid not in shows or t >= shows[fid][0]:
            shows[fid] = (t, sha)
    for f, v in base_frames.items():
        m, sha = (v[0], v[1]) if isinstance(v, (list, tuple)) else (v, None)
        saw(f, max(base_at, float(m or 0)), sha)
    show_pending: dict[str, str] = {}
    for r in mine:
        if r.get("k") == "shown" and r.get("frame"):
            saw(r["frame"], float(r.get("at") or 0), r.get("sha"))
    for r in said:
        if r.get("show"):
            t = heard(r)
            if t is not None:
                saw(r["show"], t, r.get("sha"))
            elif waiting(r):
                show_pending[r["show"]] = str(r["clip"])
    for fid, mtime in frames.items():
        last = shows.get(fid)
        if last is not None and mtime <= last[0]:
            continue
        if last is not None and last[1] and sha_of is not None and sha_of(fid) == last[1]:
            continue                                  # touched or re-copied, the same content he saw
        kind = "frame" if last is None else "changed"
        items.append({"kind": kind, "id": fid, "since": mtime,
                      **({"state": "pending", "clip": show_pending[fid]} if fid in show_pending else {"state": "open"})})

    # BRIEFS and QUESTIONS: closed only by naming them on a say he heard. A heard show of a frame copied from a brief's
    # sender after it arrived marks the brief `shown` but keeps it counted: a brief can carry warnings that are not on
    # the frame it asked to show, and closing it on the show would leave them unsaid.
    answered: dict[str, str | None] = {}         # id -> None when heard, else the clip still carrying it
    for r in said:
        for i in r.get("answers") or []:
            if heard(r) is not None:
                answered[i] = None
            elif waiting(r) and answered.get(i, "") is not None:
                answered[i] = str(r["clip"])
    # A BRIEF'S `shown`, MATCHED ONCE, NOT PER BRIEF (a live ledger of 1,042 open briefs x 207 heard shows x 155
    # copies, 2.6 s of CPU a count, and a lead's --answers or --show clip waited on it before it was spoken). The times
    # each sender copied each frame, sorted; the heard shows in ledger order, kept per sender to those of a frame that
    # sender copied at all. A brief then asks only its sender's shows whether a copy falls between it and the show.
    copy_ats: dict[tuple[Any, Any], list[float]] = {}
    for c in mine:
        if c.get("k") == "copied":
            copy_ats.setdefault((c.get("frame"), c.get("from")), []).append(float(c.get("at") or 0))
    for ats in copy_ats.values():
        ats.sort()
    heard_shows = [(s["show"], float(s.get("at") or 0)) for s in said if s.get("show") and heard(s) is not None]
    shows_for: dict[Any, list[tuple[Any, float, list[float]]]] = {}

    def shown_for(sender: Any, at: float) -> Any:
        if sender not in shows_for:
            shows_for[sender] = [(show, s_at, copy_ats[(show, sender)]) for show, s_at in heard_shows
                                 if (show, sender) in copy_ats]
        for show, s_at, ats in shows_for[sender]:
            i = bisect.bisect_left(ats, at)
            if i < len(ats) and ats[i] <= s_at:
                return show
        return None

    for r in mine:
        if r.get("k") == "brief":
            bid, at = f"b{r.get('id')}", float(r.get("at") or 0)
            state = answered.get(bid, "")
            if state is None:
                continue
            sender = r.get("from")
            shown_as = shown_for(sender, at) if sender else None
            items.append({"kind": "brief", "id": bid, "since": at, **({"from": sender} if sender else {}),
                          **({"shown": shown_as} if shown_as else {}),
                          **({"state": "pending", "clip": state} if state else {"state": "open"})})
        elif r.get("k") == "question":
            tid = f"t{r.get('turn')}"
            state = answered.get(tid, "")
            if state is None:
                continue
            items.append({"kind": "question", "id": tid, "since": float(r.get("at") or 0),
                          **({"state": "pending", "clip": state} if state else {"state": "open"})})
    # A BULK CLOSE by the lead: everything of its kinds (all, when it names none) older than its cut-off. Each kind takes
    # the latest cut-off that covers it, so a lead can close briefs and frames and leave his questions open. A frame
    # edited after it is a new item.
    cuts: dict[str, float] = {}
    for r in mine:
        if r.get("k") == "closed" and r.get("lane") == lane:
            for k in r.get("kinds") or CLOSE_KINDS:
                cuts[k] = max(cuts.get(k, float("-inf")), float(r.get("before") or 0))
    if cuts:
        items = [i for i in items if float(i["since"]) >= cuts.get(close_kind(i["kind"]), float("-inf"))]
    items.sort(key=lambda i: i["since"])
    return items


CLOSE_KINDS = ("brief", "frame", "question")
"""What a bulk close can name: a `changed` frame is a frame."""


def close_kind(kind: str) -> str:
    return "frame" if kind == "changed" else kind


def close(session: str, lane: str, before: float, reason: str, n: int,
          kinds: list[str] | None = None) -> dict[str, Any]:
    """Record a bulk close of `lane`'s queue: every item older than `before` (of `kinds` only, when given), `n` of them
    when the lead looked."""
    return record(session, "closed", lane=lane, before=round(before, 3), n=n, reason=reason,
                  **({"kinds": sorted(kinds)} if kinds else {}))


def ensure_baseline(session: str, lane: str, lane_dir: Path) -> None:
    """FR8: the first count of a lane records the frames on it with their content, so they count as shown as they were
    and it starts at 0. Briefs and questions are not part of it: one recorded before the baseline still counts.
    `canvas copy` runs this before it writes, so a frame copied before the first count is owed, never folded in."""
    with loopcost.part("owed.baseline"), _locked():
        if not any(r.get("k") == "baseline" and r.get("lane") == lane for r in load(session)):
            found = scan(lane_dir)
            record(session, "baseline", lane=lane,
                   frames={f: [found[f][0], file_sha(found[f][1])] for f in sorted(found)})


def owed(session: str, lane: str, lane_dir: Path, now: float | None = None) -> list[dict[str, Any]]:
    """The full queue for one lead lane, read from disk (no server needed)."""
    ensure_baseline(session, lane, lane_dir)
    with loopcost.part("owed.scan"):
        found = scan(lane_dir)
    frames = {f: m for f, (m, _p) in found.items()}
    records = load(session)
    with loopcost.part("owed.count"):              # with the hashes of frames touched since their last show
        return count(records, lane, frames, time.time() if now is None else now,
                     sha_of=lambda f: file_sha(found[f][1]) if f in found else None)


def open_ids(items: list[dict[str, Any]]) -> set[str]:
    return {i["id"] for i in items if i["kind"] in ("brief", "question")}


def block(items: list[dict[str, Any]], now: float | None = None) -> dict[str, Any] | None:
    """The short `owed` block a say result carries (FR5); None when nothing is owed."""
    if not items:
        return None
    t = time.time() if now is None else now
    n = {k: sum(1 for i in items if i["kind"] == k) for k in ("frame", "changed", "brief", "question")}
    out: dict[str, Any] = {"frames": n["frame"], "changed": n["changed"], "briefs": n["brief"],
                           "questions": n["question"],
                           "oldest": [f"{i['id']} {age(t - i['since'])}" for i in items[:OLDEST_N]]}
    pending = sum(1 for i in items if i.get("state") == "pending")
    if pending:
        out["answer_pending"] = pending
    return out


def full(items: list[dict[str, Any]], now: float | None = None) -> list[dict[str, Any]]:
    """Every item with its age, for `status --lane` (FR6)."""
    t = time.time() if now is None else now
    return [{**{k: v for k, v in i.items() if k != "since"}, "age": age(t - i["since"])} for i in items]
