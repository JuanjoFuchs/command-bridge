"""Post-ASR corrections: JJ's MEASURED mishearings, fixed in the final transcript, never blindly.

vela, 2026-11-15 14:30, from mizar's scoring: beam plus hotwords inserted names he never said on his real turns, so
greedy stays on and his measured mishearings get this map instead. Deterministic, no model (the repo's one rule).

An entry is `{id, from: [spellings], to: [replacements], where: [conditions], lane?}` in `corrections.json`
(config.corrections_file). It fires on a whole-word, case-insensitive match of one of its `from` spellings when ANY
of its `where` conditions holds:

* `start`    the turn's first word, after an optional greeting ("hey", "ok", ...)
* `address`  `start` AND followed by a comma (vela 14:32: "Measure," is mizar; "Measure the latency" is an order)
* `before:w1,w2`  the next word is one of these (`#digit`: a number)
* `after:w1,w2 w3`   the words before it end with one of these (a word or a short phrase, "on the")
* `anywhere` only for a token with no English reading

`unless` (optional) lists conditions of the same kinds (not `anywhere`) that stop an entry even when a `where`
holds: "team's" before "meeting" is Teams, but not after "my" (mizar, on acceea3: "My team's meeting").

With `lane: true` the `to` are roster agents, and the one that is UP is written; with none or several up, the raw
text stays. Without it, `to` holds exactly one replacement. Anything else is refused at load (`load_errors`), so a
typo in the file can never become a blind replace. The file is re-read when its mtime changes (`cached`).
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

GREETINGS = ("hey", "hi", "hello", "ok", "okay", "so", "and", "um", "uh", "oh")
"""Words that may come before a name at a turn's start and still leave it at the start."""

_START = re.compile(r"\W*(?:(?:" + "|".join(GREETINGS) + r")\b\W*)*", re.I)
_WORD = r"[\w']+"


@dataclass(frozen=True)
class Entry:
    id: str
    spellings: tuple[str, ...]
    to: tuple[str, ...]
    where: tuple[str, ...]
    lane: bool
    patterns: tuple[re.Pattern, ...]
    unless: tuple[str, ...] = ()


def _where_ok(w: Any) -> bool:
    if w in ("start", "address", "anywhere"):
        return True
    if isinstance(w, str) and w.startswith("before:"):
        words = [x for x in w.split(":", 1)[1].split(",") if x]
        return bool(words) and all(re.fullmatch(r"#digit|[a-z']+", x) for x in words)
    if isinstance(w, str) and w.startswith("after:"):
        # a word, or a short phrase ("on the"): "the" alone licensed "sail the sea dry" (test_corrections)
        words = [x for x in w.split(":", 1)[1].split(",") if x]
        return bool(words) and all(re.fullmatch(r"[a-z']+( [a-z']+){0,2}", x) for x in words)
    return False


def _parse(raw: Any) -> tuple[list[Entry], list[str]]:
    entries, errors = [], []
    items = raw.get("entries") if isinstance(raw, dict) else None
    for i, e in enumerate(items if isinstance(items, list) else []):
        eid = e.get("id") if isinstance(e, dict) else None
        try:
            assert isinstance(e, dict) and isinstance(eid, str) and eid, "no id"
            frm, to, where = e.get("from"), e.get("to"), e.get("where")
            assert isinstance(frm, list) and frm and all(isinstance(s, str) and s.strip() for s in frm), "no from"
            assert isinstance(to, list) and to and all(isinstance(s, str) and s.strip() for s in to), "no to"
            assert isinstance(where, list) and where and all(_where_ok(w) for w in where), "bad where"
            unless = e.get("unless", [])
            assert isinstance(unless, list) and all(_where_ok(w) and w != "anywhere" for w in unless), "bad unless"
            lane = bool(e.get("lane"))
            assert lane or len(to) == 1, "several `to` need lane: true"
            pats = tuple(re.compile(r"(?<![\w'])" + r"\s+".join(re.escape(w) for w in s.split()) + r"(?![\w'])", re.I)
                         for s in frm)
            entries.append(Entry(eid, tuple(frm), tuple(to), tuple(where), lane, pats, tuple(unless)))
        except AssertionError as exc:
            errors.append(f"entry {i} ({eid or '?'}): {exc}")
    return entries, errors


def _read(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load(path: str) -> list[Entry]:
    """The valid entries of `path`; a missing or broken file is no entries (corrections never break a turn)."""
    return _parse(_read(path))[0]


def load_errors(path: str) -> list[str]:
    """Why each refused entry was refused, for `corrections check` and doctor-style reporting."""
    raw = _read(path)
    return ["file missing or not JSON"] if raw is None and os.path.exists(path) else _parse(raw)[1]


_CACHE: dict[str, tuple[float, list[Entry]]] = {}


def cached(path: str) -> list[Entry]:
    """`load`, re-read only when the file's mtime changes: an edit to the map needs no restart."""
    try:
        m = os.path.getmtime(path)
    except OSError:
        _CACHE.pop(path, None)
        return []
    hit = _CACHE.get(path)
    if hit and hit[0] == m:
        return hit[1]
    got = load(path)
    _CACHE[path] = (m, got)
    return got


def _fires(where: str, text: str, s: int, e: int) -> bool:
    before, after = text[:s], text[e:]
    at_start = _START.fullmatch(before) is not None
    if where == "anywhere":
        return True
    if where == "start":
        return at_start
    if where == "address":
        return at_start and re.match(r"\s*,", after) is not None
    kind, words = where.split(":", 1)
    allowed = {w for w in words.split(",") if w}
    if kind == "before":
        m = re.match(r"\W*(" + _WORD + r"|\d[\d.]*)", after)
        w = m.group(1).lower() if m else ""
        return bool(w) and (w in allowed or ("#digit" in allowed and w[0].isdigit()))
    prev = [w.lower() for w in re.findall(_WORD, before)]
    return any(prev[-len(p.split()):] == p.split() for p in allowed if len(prev) >= len(p.split()))


def apply(text: str, entries: list[Entry], up: list[str] | None = None) -> tuple[str, list[str]]:
    """`text` with every firing entry applied, and the ids that fired, in order. `up`: the agents up now."""
    if not text or not entries:
        return text, []
    live = {str(n).lower() for n in (up or [])}
    fired: list[str] = []
    for ent in entries:
        if ent.lane:
            pick = [t for t in ent.to if t.lower() in live]
            if len(pick) != 1:
                continue
            repl = pick[0]
        else:
            repl = ent.to[0]
        hit = False
        for pat in ent.patterns:
            out, pos = [], 0
            for m in pat.finditer(text):
                if (any(_fires(w, text, m.start(), m.end()) for w in ent.where)
                        and not any(_fires(w, text, m.start(), m.end()) for w in ent.unless)):
                    out.append(text[pos:m.start()])
                    out.append(repl)
                    pos = m.end()
                    hit = True
            if out:
                text = "".join(out) + text[pos:]
        if hit:
            fired.append(ent.id)
    return text, fired
