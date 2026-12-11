"""command_bridge.gatherer_board — the repo canvas's board, built from the gatherer's entities document.

JJ: "I would like a new tab, similar to the sunflower tab, but it would be the sunflower but
with the new gatherer. And this one should run using the gatherer so that I have the two tabs and I can compare."

The gatherer (Tokens Not Included's `tni-agents`, TNI spec 005) publishes `GET /entities`: every agent and
sub-agent with its per-file and per-command totals, in a neutral contract that names no lane (FR8). The page's
sunflower draws `{lane: activity}`, the shape `fleet.build_board` makes from its own reading of the session logs.
This module is the translation between the two, and the ONLY place it lives: the lane a session belongs to is
Command Bridge's knowledge (its fleet registry), never the gatherer's.

Nothing here reads a session log. Git (`fleet._annotate_git`), the hidden repos and the retention window are
Command Bridge's own and applied exactly as the existing sunflower applies them, so the two tabs differ only
where their sources do.

STDLIB ONLY, like `fleet`: the server imports it.
"""
from __future__ import annotations

import datetime as dt
import threading

WINDOW_H = 24
"""The same window `fleet.cached_board()` reads (its `hours` default). The gatherer's totals cover its whole kept
stream, so an entry last touched before this is dropped, as fleet.py never counts it."""


def _commit_t(commands: dict) -> float | None:
    """When `git commit` last ran: ONLY for a gatherer older than the contract's commit fact (`last_commit`, TNI
    7345dbe). fleet.py takes it from the raw command line (`git commit` or `commit-unit apply` anywhere in it), which
    the contract never carries, so this misses a wrapper's commit command (11 lanes live, the stage-2 verifier)."""
    rec = commands.get("git commit")
    if not isinstance(rec, dict):
        return None
    return rec.get("last_in_t") or rec.get("t") or None


def activity_of(entity: dict, cutoff: float = 0.0) -> dict:
    """One entity's totals in the shape `fleet._read_claude_session` returns. PURE (new dicts).

    `files` and `commands` are fleet.py's records field for field (the contract's promise), so they pass through;
    an entry last touched before `cutoff` is dropped. `counts` is rebuilt from the files: bash and search calls
    are not in the contract's totals, so they read 0 rather than a guess."""
    files = {p: dict(f) for p, f in (entity.get("files") or {}).items()
             if isinstance(f, dict) and (f.get("t") or 0.0) >= cutoff}
    commands = {k: dict(c) for k, c in (entity.get("commands") or {}).items()
                if isinstance(c, dict) and (c.get("t") or 0.0) >= cutoff}
    counts = {"read": 0, "edit": 0, "write": 0, "bash": 0, "search": 0, "commits": 0}
    for f in files.values():
        for k in ("read", "edit", "write"):
            counts[k] += int(f.get(k) or 0)
    # The committing ring (the page's `last_commit_epoch`) and the commit count are the gatherer's commit fact: an
    # entity's `commits` (its sub-agents' included) and `last_commit` (its own newest), fleet.py's rule applied to the
    # raw line on the gatherer's side. A gatherer from before that fact falls back to `git commit` alone.
    has_fact = "commits" in entity and "last_commit" in entity
    gc = commands.get("git commit")
    counts["commits"] = (int(entity.get("commits") or 0) if has_fact
                         else int(gc.get("n") or 0) if isinstance(gc, dict) else 0)
    stamps = [f.get("t") or 0.0 for f in files.values()] + [c.get("t") or 0.0 for c in commands.values()]
    last = max(stamps, default=0.0) or None
    first = min((s for s in stamps if s), default=None)
    # THE COMMIT TICK on each repo box (the last thing only the old tab showed; magnus: "Bring the
    # commit tick to Squared first"): the gatherer's `commit_dirs` ({dir: {n, t}}, regulus's field, fleet.py's record
    # field for field), resolved to repos the way the old tab's are, a worktree folded into its repository. A gatherer
    # without the field, or a directory older than the cutoff, gives no tick rather than a guess.
    cdirs = {d: r for d, r in (entity.get("commit_dirs") or {}).items()
             if isinstance(r, dict) and (r.get("t") or 0.0) >= cutoff}
    extra = {}
    if cdirs:
        from . import fleet
        extra["repo_commits"] = fleet.commits_by_repo(cdirs)
    return {
        **extra,
        "counts": counts,
        "files_touched": len(files),
        "files": files,
        "commands": commands,
        "last_activity": _iso(last),
        "last_activity_epoch": last,
        "last_commit_epoch": (entity.get("last_commit") or None) if has_fact else _commit_t(commands),
        "since": _iso(first),
        "source": "gatherer",
        "entity": entity.get("id"),
        "state": entity.get("state"),
    }


def _iso(t: float | None) -> str | None:
    if not t:
        return None
    try:
        return dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):   # Windows can't localise an epoch near 0; say it in UTC
        return (dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=t)).isoformat(timespec="seconds")


def lane_map(registry: list) -> dict:
    """{session id: lane} from Command Bridge's fleet registry, the bridge every agent writes for itself.
    The newest registration of a session wins, as a lane relaunched into a new pane re-registers."""
    out: dict = {}
    for rec in sorted((r for r in registry if isinstance(r, dict)), key=lambda r: str(r.get("registered_at") or "")):
        sid, lane = rec.get("session_id"), rec.get("lane")
        if sid and lane:
            out[str(sid)] = str(lane)
    return out


def _index(agents: list) -> tuple[dict, dict]:
    """(by id, children by parent id) over the document's agents: built once per board, not once per lane, which read
    every agent of the document twice per lane."""
    by_id: dict = {}
    kids: dict = {}
    for a in agents:
        if not isinstance(a, dict):
            continue
        if a.get("id"):
            by_id[a["id"]] = a
        if a.get("parent"):
            kids.setdefault(a["parent"], []).append(a)
    return by_id, kids


def _descendants(agents: list, root: str, kids: dict | None = None) -> list:
    """Every agent under `root`, at any depth, each once. `seen` guards a parent loop: the document is another
    process's, read over HTTP, and a cycle in it must not hang the server's executor. `kids`: `_index`'s, when the
    caller built it once for many roots."""
    if kids is None:
        kids = _index(agents)[1]
    out, todo, seen = [], [root], {root}
    while todo:
        for k in kids.get(todo.pop(), []):
            if k["id"] in seen:
                continue
            seen.add(k["id"])
            out.append(k)
            todo.append(k["id"])
    return out


def _subagent_rows(agents: list, root: str, kids: dict | None = None, desc: list | None = None) -> list:
    """Each sub-agent under `root` as the board lists it: who it is, its state, how many files and commands of
    its own (its totals are already in the lane's). In the order they STARTED (then by id), never the document's own
    order: a document merged from a delta (changed records replaced in place, new ones added) holds the same agents in
    another order than the whole document would, and the board must be the same either way. `desc`: `_descendants`'
    answer, when the caller already has it."""
    def started(s: dict) -> float:
        v = s.get("started")
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    return [{"id": s["id"], "parent": s.get("parent"), "type": s.get("type"), "desc": s.get("desc"),
             "state": s.get("state"), "started": s.get("started"), "ended": s.get("ended"),
             "files": len(s.get("files") or {}), "commands": len(s.get("commands") or {})}
            for s in sorted(desc if desc is not None else _descendants(agents, root, kids),
                            key=lambda s: (started(s), str(s["id"])))]


# EACH LANE'S ACTIVITY, KEPT WHILE ITS RECORDS ARE THE SAME OBJECTS. A build maps every lane's session and sub-agents
# into its activity, about 80 ms of the server's CPU a build on the live machine with no page, though only one or two
# records change between documents. A document merged from a delta (apply_delta) keeps the held document's record
# OBJECTS for every record the delta didn't name, so a lane whose session and sub-agents are the same objects as at its
# last build has the same activity, and is not mapped again. A whole document is all new objects: every lane is mapped,
# the fallback without asking. Reused only while no kept entry has fallen out of the window since (the cutoff moves
# with the clock). What changes with time alone, the runs (runs_of: the stream's ended runs, the document's time) and
# git, is done every build. {session id: {"recs", "hours", "oldest", "base"}}; lanes no longer built are dropped.
_LANES: dict = {}
_LANES_LOCK = threading.Lock()


def _oldest_kept(entity: dict, cutoff: float) -> float | None:
    """The oldest stamp `activity_of(entity, cutoff)` keeps (files, commands, commit directories), or None."""
    stamps = [r.get("t") or 0.0 for k in ("files", "commands", "commit_dirs")
              for r in (entity.get(k) or {}).values() if isinstance(r, dict)]
    return min((s for s in stamps if s >= cutoff), default=None)


def _lane_activity(e: dict, agents: list, kids: dict, cutoff: float, hours: float) -> dict:
    """`activity_of` and the sub-agent rows for one session: kept from its last build when its records are the same
    objects and nothing kept has left the window (see _LANES), else mapped again. The caller gets its own top-level
    dict, so the build's git files and runs never reach what is kept; below it the values are shared read-only, as
    fleet's kept board shares its lane rows (a deep copy costs about what the mapping does)."""
    from . import loopcost
    desc = _descendants(agents, e["id"], kids)
    recs = (e, *desc)
    with _LANES_LOCK:
        hit = _LANES.get(e["id"])
    if (hit is not None and hit["hours"] == hours and len(hit["recs"]) == len(recs)
            and all(a is b for a, b in zip(hit["recs"], recs, strict=False))
            and (hit["oldest"] is None or hit["oldest"] >= cutoff)):
        return dict(hit["base"])
    with loopcost.part("board.source.lane_build"):
        base = activity_of(e, cutoff)
        base["subagents"] = _subagent_rows(agents, e["id"], desc=desc)
        with _LANES_LOCK:
            _LANES[e["id"]] = {"recs": recs, "hours": hours, "oldest": _oldest_kept(e, cutoff), "base": base}
    return dict(base)


def entities_tag(doc: dict | None) -> str | None:
    """The tag the gatherer gives the entities document it publishes (its `ETag`): the stream seq it reflects and the
    time it was made, both read from the document itself, as JSON writes them. None for a document without both."""
    import json
    if not isinstance(doc, dict):
        return None
    seq, t = doc.get("seq"), doc.get("t")
    if not isinstance(seq, int) or isinstance(seq, bool) or not isinstance(t, (int, float)) or isinstance(t, bool):
        return None
    return f'"{seq}-{json.dumps(t)}"'


def apply_delta(held: dict, delta: dict) -> dict | None:
    """The document `delta` turns `held` into, or None when it can't be applied (the reader then asks for the whole
    document). A delta (`kind: "delta"`) carries the records changed since `since` WHOLE, by id, and the ids `gone`;
    it applies only to the document at exactly that seq. The result is a NEW document (`held` is read by other threads
    and is never edited): held's records in held's order with each changed one replaced, the gone ones dropped, new
    ones added after, and every document field from the delta (`seq` and `t` among them, so the next If-None-Match
    names what the gatherer published). PURE."""
    if not isinstance(held, dict) or not isinstance(delta, dict) or delta.get("kind") != "delta":
        return None
    if delta.get("schema") != 1 or not isinstance(held.get("seq"), int) or delta.get("since") != held.get("seq"):
        return None
    # THE SAME GATHERER RUN: a gatherer restarted renumbers from its own start, so an equal seq from another run is
    # another document (an empty delta after a restart was the case); each run names itself, and only its own applies
    if not held.get("run") or delta.get("run") != held.get("run"):
        return None
    changed, gone = delta.get("changed"), delta.get("gone")
    if not isinstance(changed, list) or not isinstance(gone, list):
        return None
    if not all(isinstance(r, dict) and r.get("id") for r in changed):
        return None
    by_id = {r["id"]: r for r in changed}
    dropped = set(gone)
    agents = []
    for a in held.get("agents") or []:
        aid = a.get("id") if isinstance(a, dict) else None
        if aid in dropped:
            continue
        agents.append(by_id.pop(aid) if aid in by_id else a)
    agents.extend(r for r in changed if r["id"] in by_id)          # new ones, in the delta's order
    # every document field the delta carries (seq, t, window_s, oldest, terminals, ...) is the current snapshot's
    doc = {**held, **{k: v for k, v in delta.items() if k not in DELTA_ONLY}, "agents": agents}
    check(doc)
    return doc


DELTA_ONLY = frozenset({"kind", "since", "changed", "gone"})   # a delta's own fields, never the document's


BOARD_FETCH_AGENT = "command-bridge-board"
# What the last fetch_entities was (the one fetch thread's): "whole", "delta" or "unchanged", the bytes it read and
# the thread CPU its JSON parse took, for fleet's counters (gatherer_fetches).
LAST_FETCH: dict = {"kind": None, "bytes": 0, "parse_s": 0.0}


def fetch_entities(timeout: float | None = None, held: dict | None = None) -> dict:
    """GET the gatherer's `/entities` (`config.gatherer_url()`), synchronously, for `fleet.board_from_source`.
    Raises on anything but a schema-1 document, so the caller falls back rather than drawing a guess. No proxy:
    the gatherer is on loopback, and an HTTP_PROXY in the environment must not carry its file names elsewhere.

    `held`, the document the caller already has: the request names its tag (`If-None-Match`), and a gatherer that has
    published nothing since answers 304, so `held` itself comes back with nothing read or parsed. The gatherer
    republishes only when its stream moves, while the board asks every push: re-reading and parsing the same document
    every 2 s was nearly all of the fetch's CPU. A gatherer that knows no tags answers 200 as before.

    `timeout` bounds the WHOLE fetch, not each read: urllib's timeout is per socket operation, so a gatherer sending
    one byte a second never tripped it (the stage-2 verifier froze the push 45 s+ that way). Each read's own timeout is
    the time left, and the body is read in pieces with the deadline checked between them. Once the response has
    closed (a Content-Length reply read to its end closes itself) the socket is never touched again: setting a
    timeout on it then raised WinError 10038, so only a chunked reply ever got through (the stage-2 verifier).

    THE CONNECT HAS A DEADLINE OF ITS OWN, TNI_CONNECT_TIMEOUT_S (inside the budget): a port nobody listens on is
    refused at once on most systems, but Windows retries a refused loopback connect for about 2 s, and with the whole
    budget as its timeout every first fetch with the gatherer down paid it, the sunflower 2 tab's quick "isn't
    answering" with it. The headers and the body then get what is left of the budget, so a gatherer that is up but
    slow to answer is still given its time."""
    import contextlib
    import http.client
    import json
    import time
    import urllib.error
    from urllib.parse import urlsplit

    from . import config
    budget = config.GATHERER_TIMEOUT_S if timeout is None else timeout
    deadline = time.monotonic() + budget
    tag = entities_tag(held)

    def get(since: int | None, run: str | None, if_none_match: str | None):
        """One GET of /entities (`?since=<seq>&run=<run>` when given): ("unchanged", None, 0) for a 304, else
        ("body", parsed, bytes), with the parse's thread CPU added to LAST_FETCH."""
        from urllib.parse import quote
        url = urlsplit(config.gatherer_url() + "/entities")
        delta_q = f"since={since}&run={quote(str(run), safe='')}" if since is not None and run else ""
        query = "&".join(q for q in (url.query, delta_q) if q)
        # (http.client, not urllib: urllib has one timeout for the connect and every read; and it reads no proxy)
        conn_cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(url.hostname or "127.0.0.1", url.port,
                        timeout=max(0.001, min(config.TNI_CONNECT_TIMEOUT_S, deadline - time.monotonic())))
        try:
            conn.connect()
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"the gatherer's /entities took over {budget:g} s")
            conn.sock.settimeout(left)
            # (named, so the gatherer and a test can tell the board's fetch from the message follower's)
            conn.request("GET", url.path + (f"?{query}" if query else ""),
                         headers={"User-Agent": BOARD_FETCH_AGENT,
                                  **({"If-None-Match": if_none_match} if if_none_match else {})})
            r = conn.getresponse()
        except BaseException:
            conn.close()
            raise
        if r.status != 200:
            r.read()
            conn.close()
            if r.status == 304 and if_none_match:
                return "unchanged", None, 0
            raise urllib.error.HTTPError(config.gatherer_url() + "/entities", r.status, r.reason, r.headers, None)
        with r, contextlib.closing(conn):
            # (the response's own socket: a reply that closes the connection leaves conn.sock None while it reads)
            sock = getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None)
            parts = []
            while not r.isclosed():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"the gatherer's /entities took over {budget:g} s")
                if sock is not None and sock.fileno() != -1:
                    sock.settimeout(left)
                piece = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
                if not piece:
                    break
                parts.append(piece)
            raw = b"".join(parts)
            c0 = time.thread_time()
            body = json.loads(raw.decode("utf-8"))
            LAST_FETCH["parse_s"] += time.thread_time() - c0
        LAST_FETCH["bytes"] += len(raw)
        return "body", body, len(raw)

    LAST_FETCH.update(kind=None, bytes=0, parse_s=0.0)
    # A DELTA WHEN A DOCUMENT IS HELD (TNI's `?since=<seq>`): only the records changed since the held one travel, a few
    # KB against the whole 1.2 MB the gatherer republishes about every second while agents work. A gatherer that
    # knows no `since` answers the whole document, read as before.
    # (a held document from a gatherer that names no run is read whole each time: nothing ties a delta to it)
    since = held.get("seq") if tag and held is not None else None
    run = held.get("run") if held is not None else None
    kind, body, _n = get(since, run, tag)
    if kind == "unchanged" and held is not None:
        LAST_FETCH["kind"] = "unchanged"
        return held
    if isinstance(body, dict) and body.get("kind") == "delta":
        merged = apply_delta(held, body) if held is not None else None
        if merged is not None:
            LAST_FETCH["kind"] = "delta"
            return merged
        # a delta this can't apply (not from the held seq, or malformed): the whole document, in the same budget
        kind, body, _n = get(None, None, None)
    check(body)
    assert isinstance(body, dict)              # (check raises on anything else)
    LAST_FETCH["kind"] = "whole"
    return body


def check(doc) -> None:
    """The little of the contract the board relies on; a ValueError names what is missing."""
    if not isinstance(doc, dict) or doc.get("schema") != 1:
        raise ValueError(f"not a schema-1 entities document (schema={doc.get('schema') if isinstance(doc, dict) else None!r})")
    if not isinstance(doc.get("agents"), list):
        raise ValueError("entities document has no agents list")


def build_board(doc: dict, registry: list, now: float, hours: float = WINDOW_H, period_s: float = 0.0) -> dict:
    """The gatherer's entities document -> `fleet.build_board`'s board, row for row (TNI spec 005 stage 2).

    One row per registry record, as fleet.py's board has it, so every reader of `fleet.cached_board` (the page's
    lanes, the cards, the dots, `command-bridge fleet`, `fleet hide`) works unchanged. A row's activity is its
    session's entity (`activity_of`): its totals already include every sub-agent's, at any depth, and
    `subagents` lists them. A registered session the gatherer doesn't list has nothing in the window: an empty
    activity, as fleet.py's board gives an idle log. Git is annotated as fleet.py does. PURE but for git."""
    from . import fleet
    check(doc)
    agents = [a for a in doc["agents"] if isinstance(a, dict) and a.get("id")]
    index = _index(agents)
    by_id, kids = index
    cutoff = now - hours * 3600
    ended = list(STREAM.ended)
    seen: dict = {}
    lanes = []
    for reg in registry:
        if not isinstance(reg, dict):
            continue
        harness = reg.get("harness")
        sid = reg.get("session_id")
        if not sid and reg.get("log_path"):
            sid = str(reg["log_path"]).replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".jsonl")
        key = (harness, sid)
        act = seen.get(key)
        if act is None:
            if harness != "claude-code":
                act = {"error": f"no reader for harness {harness}"}
            else:
                e = by_id.get(str(sid)) if sid else None
                if e is not None:
                    act = _lane_activity(e, agents, kids, cutoff, hours)
                else:
                    act = activity_of({}, cutoff)
                    act["subagents"] = []
                act.update(runs_of(agents, e["id"], ended, float(doc.get("t") or now), index)
                           if e else {"running": [], "ended": []})
            seen[key] = act
        lanes.append({"lane": reg.get("lane"), "pane": reg.get("pane"), "harness": harness,
                      "registered": True, "activity": act})
    # Git for every lane at once: one check per root per build (fleet.annotate_git_lanes), as fleet.py's board does.
    # (its own part, board.source.git, inside board.source: the board's source is mapping the document onto the
    # registry plus this, and which of the two carries a build's cost decides what a rebuild must skip)
    from . import loopcost
    acts = [a for a in seen.values() if isinstance(a.get("files"), dict)]
    # (`period_s`: the caller builds once a period, so git's answer may be that much older: fleet.annotate_git_lanes.
    # Passed only when set, so a reader without a period calls it exactly as before)
    with loopcost.part("board.source.git"):
        files = [a["files"] for a in acts]
        annotated = fleet.annotate_git_lanes(files, period_s=period_s) if period_s else fleet.annotate_git_lanes(files)
    for a, files in zip(acts, annotated, strict=False):
        a["files"] = files
    with _LANES_LOCK:                       # (a session no longer built keeps nothing)
        built = {a.get("entity") for a in seen.values()}
        for sid in [s for s in _LANES if s not in built]:
            del _LANES[sid]
    lanes.sort(key=lambda r: (r.get("activity", {}).get("counts", {}) or {}).get("edit", 0)
               + (r.get("activity", {}).get("counts", {}) or {}).get("write", 0), reverse=True)
    return {"window_hours": hours,
            "since_utc": (dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
                          + dt.timedelta(seconds=cutoff)).isoformat(timespec="seconds"),
            "generated": fleet._now_iso(), "server_epoch": now, "lanes": lanes, "source": "gatherer",
            "gatherer": {"seq": doc.get("seq"), "t": doc.get("t"), "window_s": doc.get("window_s")}}


def board_from_entities(doc: dict, registry: list, now: float, hours: float = WINDOW_H) -> dict:
    """The gatherer's entities document -> `{lanes: {lane: activity}, unmapped: [...], seq, t}`. PURE.

    Only main sessions become lanes: a session's totals already include every sub-agent's, at any depth, as
    fleet.py credits them (spec 005 FR2), so adding a sub-agent's own entry again would count its work twice.
    Each lane lists its sub-agents under `subagents` (id, type, description, state, own files and commands),
    which fleet.py's board cannot say.

    A session's lane is its fleet registration; with none, the name its log gives it; with neither it is
    `unmapped`. Two sessions on one lane (a relaunch): the freshest wins, as `server._fleet_activity` does."""
    agents = [a for a in (doc.get("agents") or []) if isinstance(a, dict) and a.get("id")]
    by_session = lane_map(registry)
    cutoff = now - hours * 3600
    lanes: dict = {}
    unmapped = []
    for e in agents:
        if e.get("parent"):
            continue
        lane = by_session.get(e["id"]) or e.get("name")
        if not lane:
            unmapped.append(e["id"])
            continue
        act = activity_of(e, cutoff)
        act["subagents"] = _subagent_rows(agents, e["id"])
        act.update(runs_of(agents, e["id"], list(STREAM.ended), float(doc.get("t") or now)))
        prev = lanes.get(lane)
        if prev is not None and (prev.get("last_activity_epoch") or 0) >= (act.get("last_activity_epoch") or 0):
            continue
        lanes[lane] = act
    return {"lanes": lanes, "unmapped": unmapped, "seq": doc.get("seq"), "t": doc.get("t"),
            "schema": doc.get("schema")}


# ---- messages between agents (JJ: "I see the Sunflower two working fine. I haven't seen the
# communications between agents though.") ----------------------------------------------------------------------
# The old tab draws a brief between two lanes from the server's own `brief` broadcast (spec 060). The gatherer's
# stream says the same from the logs: a `message` event, {from, to, channel} (spec 005 FR10). These map one onto the
# lanes the board draws, so `sunflower ²` draws its lines from the gatherer alone.

DRAWN_CHANNELS = ("note", "mail")
"""Agent to agent. `spawn`/`return` are between a lane and its own sub-agent, which is no node on the tree (its work
is already on the lane's files), so they draw nothing; `speech`, `prompt` and `reply` are with a person."""
MSG_KEEP = 500
"""Message events the server keeps for the page (`MessageRing`): a page polling every 2 s needs seconds of them."""


def parse_sse(text: str) -> tuple[list, str]:
    """Server-Sent Events text -> ([(id, event, data dict)], the unfinished tail). PURE. A block whose data isn't
    JSON is dropped: the stream is another process's."""
    import json
    *blocks, tail = text.replace("\r\n", "\n").split("\n\n")
    out = []
    for b in blocks:
        eid, kind, data = None, "message", []
        for line in b.split("\n"):
            if line.startswith("id:"):
                eid = line[3:].strip()
            elif line.startswith("event:"):
                kind = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if data:
            try:
                out.append((eid, kind, json.loads("\n".join(data))))
            except ValueError:
                continue
    return out, tail


ENDED_KEEP = 2000
"""Command runs whose end the ring keeps (each command's latest marks its dot). Measured live: about 1,500
events an hour, about 16% of them command calls, so some 250 runs an hour; 2,000 is about 8 hours of them."""
REPLAY_EVENTS = 10_000
"""On its first connect the follower replays this many events before the gatherer's newest (about 6 to 7 hours at the
measured 1,500 an hour), bounded by the oldest it keeps, so a server restart doesn't lose the dots' last ends."""
MSG_FRESH_S = 15.0
"""A line between agents is drawn while it is news: a replayed message older than this is never handed to the page."""
CALL_KEEP = 4000
"""Calls remembered until their end arrives (a result carrying `duration_s`): enough for a busy fleet's background
jobs, which end minutes or hours after they began."""


class MessageRing:
    """What the follower keeps of the gatherer's stream, by `seq`, all bounded, one writer (the follower) and readers
    on the event loop or the board's executor:
    - `events`: the newest MSG_KEEP `message` events (the lines between agents);
    - `ended`: the newest MSG_KEEP command runs that ENDED, each with its real `duration_s` and `outcome` (TNI 1ff708b,
      JJ: "Is the Sunflower Two tab also using the real durations from the updated gatherer?").
      A result names only its call, so each call's agent, program and subcommand are kept (`calls`) until its end."""

    def __init__(self, keep: int = MSG_KEEP, ended_keep: int = ENDED_KEEP) -> None:
        import collections
        self.events: collections.deque = collections.deque(maxlen=keep)
        self.ended: collections.deque = collections.deque(maxlen=ended_keep)
        self.calls: collections.OrderedDict = collections.OrderedDict()
        self.last = 0

    def add(self, ev: dict) -> None:
        seq = ev.get("seq") if isinstance(ev, dict) else None
        if not isinstance(seq, int) or seq <= self.last:
            return
        self.last = seq
        kind = ev.get("kind")
        if kind == "message":
            self.events.append(ev)
        elif kind == "call" and ev.get("call") and ev.get("cmd"):
            self.calls[ev["call"]] = {"agent": ev.get("agent"), "cmd": ev["cmd"], "sub": ev.get("sub"),
                                      "t": ev.get("t"), "bg": bool(ev.get("bg"))}
            while len(self.calls) > CALL_KEEP:
                self.calls.popitem(last=False)
        elif kind == "result" and ev.get("duration_s") is not None:
            # the result that completes its call (a background job's receipt carries no duration: it waits on)
            c = self.calls.pop(ev.get("call"), None)
            if c is not None:
                dur = float(ev["duration_s"])
                self.ended.append({"seq": seq, "agent": c["agent"], "cmd": c["cmd"], "sub": c["sub"], "bg": c["bg"],
                                   "duration_s": dur, "outcome": ev.get("outcome") or "ok",
                                   "end": (c["t"] or ev.get("t") or 0.0) + dur})

    def since(self, seq: int, fresh_after: float | None = None) -> list:
        """Messages after `seq`; with `fresh_after`, only those stamped after it (a replay's old lines are no news)."""
        return [e for e in list(self.events)
                if e["seq"] > seq and (fresh_after is None or (e.get("t") or 0.0) >= fresh_after)]


STREAM = MessageRing()
"""The one follower's ring, per process: the server's `_gatherer_follow` writes it; both boards (the main board's
`build_board` in an executor, `sunflower ²`'s `page_payload`) read it."""


RUN_STALE_S = 3600.0
"""An open call older than this is no longer believed to be running WHEN the gatherer says its agent or its session is
idle or ended (spec 005 FR9: a call of its own open reads `working`, so idle beside an open call means the call was
left behind). Age alone never darkens a call: a long build in a live session looks just like a silent one (the
verifier). The `npx` that read "running" for 4h 45m was a sub-agent's, the sub-agent ended."""
IDLE_STATES = ("idle", "ended")


def runs_of(agents: list, root: str, ended: list, now: float | None = None,
            index: tuple[dict, dict] | None = None) -> dict:
    """One lane's commands in motion, its sub-agents' included as its totals are. PURE.

    `running`: every open call (the contract's `open_calls`) of the session and its sub-agents that runs a program:
    {cmd, sub, t (when it began), bg, waits}, but never one of an agent the contract says has ENDED (its open calls
    are leftovers), nor one older than RUN_STALE_S while its agent or its session reads idle or ended. `ended`: the
    LATEST end of each program and subcommand among the ring's `ended` for this lane: {seq, cmd, sub, duration_s,
    outcome, end}. Calls with no program (a Read, an Agent) light no command dot."""
    by_id, kids = index or _index(agents)
    tree = [by_id[root]] if root in by_id else []
    tree += list(_descendants(agents, root, kids))
    ids = {a["id"] for a in tree}
    session = by_id.get(root) or {}

    def live(a: dict, c: dict) -> bool:
        if a.get("ended") is not None or a.get("state") == "ended":
            return False
        old = now is not None and now - (c.get("t") or 0.0) > RUN_STALE_S
        if c.get("bg"):
            # a background job runs while its session idles, which is normal (the verifier: orion's 4.5 h
            # `browser.py launch`): lit for as long as its session hasn't ended
            return session.get("ended") is None and session.get("state") != "ended"
        if old and (a.get("state") in IDLE_STATES or session.get("ended") is not None
                    or session.get("state") in IDLE_STATES):
            return False
        return True
    running = [{"cmd": c["cmd"], "sub": c.get("sub"), "t": c.get("t"), "bg": bool(c.get("bg")), "waits": c.get("waits")}
               for a in tree for c in (a.get("open_calls") or [])
               if isinstance(c, dict) and c.get("cmd") and live(a, c)]
    latest: dict = {}
    for e in ended:
        if e.get("agent") in ids:
            k = (e["cmd"], e.get("sub"))
            if k not in latest or e["seq"] > latest[k]["seq"]:
                latest[k] = e
    return {"running": running,
            "ended": [{k: e[k] for k in ("seq", "cmd", "sub", "duration_s", "outcome", "end")} for e in latest.values()]}


def _root(by_id: dict, aid: str) -> dict | None:
    """The main session an agent or sub-agent belongs to; None when the document doesn't know it."""
    a, seen = by_id.get(aid), set()
    while a is not None and a.get("parent") and a["id"] not in seen:
        seen.add(a["id"])
        a = by_id.get(a["parent"])
    return a


def message_lanes(events: list, doc: dict, registry: list) -> list:
    """The gatherer's `message` events -> [{seq, t, from, to, channel}] between LANES, as the board maps sessions
    (`board_from_entities`: the fleet registration, else the name the log gives it). PURE.

    A sub-agent's message is its lane's. An address the sender wrote (`{kind: address, value}`) is a lane when its
    value names one. Kept only between two different lanes, on a DRAWN_CHANNELS channel: a person, a `spawn` or
    `return` inside one lane, or a party the board has no lane for draw nothing."""
    by_id = {a["id"]: a for a in (doc.get("agents") or []) if isinstance(a, dict) and a.get("id")}
    by_session = lane_map(registry)
    lanes = set(by_session.values()) | {a.get("name") for a in by_id.values() if not a.get("parent") and a.get("name")}

    def lane_of(p) -> str | None:
        if isinstance(p, dict):
            v = p.get("value")
            return v if p.get("kind") == "address" and v in lanes else None
        if not isinstance(p, str) or p == "person":
            return None
        r = _root(by_id, p)
        return (by_session.get(r["id"]) or r.get("name")) if r else None

    out = []
    for e in events:
        if not isinstance(e, dict) or e.get("kind") != "message" or e.get("channel") not in DRAWN_CHANNELS:
            continue
        src = lane_of(e.get("from"))
        if not src:
            continue
        for p in e.get("to") or []:
            dst = lane_of(p)
            if dst and dst != src:
                out.append({"seq": e.get("seq"), "t": e.get("t"), "from": src, "to": dst, "channel": e["channel"]})
    return out


def page_payload(doc: dict, session: str | None, now: float | None = None, events: list | None = None) -> dict:
    """What `GET /fleet/gatherer` answers: the board for the page, with git status, the hidden repos and the
    keep-since epoch applied exactly as `server._fleet_activity` applies them for the sunflower beside it.
    SYNCHRONOUS (git + the registry on disk): call it through an executor."""
    import time

    from . import fleet
    now = time.time() if now is None else now
    registry = fleet._load_registry()
    board = board_from_entities(doc, registry, now)
    names = list(board["lanes"])
    annotated = fleet.annotate_git_lanes([board["lanes"][n]["files"] for n in names])
    lanes = {n: {**board["lanes"][n], "files": files} for n, files in zip(names, annotated, strict=False)}
    lanes = fleet.filter_hidden(lanes, fleet.load_hidden())
    try:
        since: float | None = fleet.retain_since(session, now)
    except Exception:
        since = None
    return {"server_epoch": now, "lanes": lanes, "retain_since": since, "source": "gatherer",
            "messages": message_lanes(events or [], doc, registry),
            "gatherer": {"seq": board["seq"], "t": board["t"], "schema": board["schema"],
                         "unmapped": board["unmapped"]}}
