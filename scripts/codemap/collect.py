"""The code map's live action (CB describe `live`): stdin one JSON object {action, args, data, lane, context, ...},
stdout {data, result} or {error}.

`refresh` (every 60 s, no args): the map of the lane it shows, re-read. `show` {lane?, commit?}: switch the lane, or pin
one commit (the approval case; `commit: ""` unpins). The lane defaults to the one the frame is in.

Which session a lane is: its newest record in the fleet registry (source.json `registry`), and that session's entity
in the agent-state gatherer's /entities (source.json `gatherer`), whose `files` say what it edited and wrote and whose
`started` says where its diff begins. READ ONLY: git and the files are only read. The data carries no clock, so an
unchanged map is the same data and CB writes nothing.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import codemap  # noqa: E402

GATHERER_TIMEOUT_S = 5.0


class Refused(Exception):
    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def sources() -> dict[str, str]:
    try:
        with open(os.path.join(HERE, "source.json"), encoding="utf-8") as fh:
            got = json.load(fh)
    except (OSError, ValueError) as exc:
        raise Refused("no_sources", f"source.json can't be read: {exc}", "copy source.json beside collect.py") from exc
    return {k: os.path.expanduser(str(v)) for k, v in got.items()}


def session_of(lane: str, registry_dir: str) -> str | None:
    """The lane's newest registered session id, or None."""
    best: tuple[str, str] | None = None
    try:
        names = os.listdir(registry_dir)
    except OSError:
        return None
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(registry_dir, name), encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        if rec.get("lane") == lane and rec.get("session_id"):
            at = str(rec.get("registered_at") or "")
            if best is None or at > best[0]:
                best = (at, rec["session_id"])
    return best[1] if best else None


def entity_of(session_id: str, gatherer: str) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # loopback only, never a proxy
    try:
        with opener.open(gatherer.rstrip("/") + "/entities", timeout=GATHERER_TIMEOUT_S) as r:
            doc = json.loads(r.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused("gatherer_unavailable", f"the agent-state gatherer can't be read: {exc}",
                      "it runs with Command Bridge; the map comes back on the next refresh") from exc
    return next((a for a in doc.get("agents") or [] if isinstance(a, dict) and a.get("id") == session_id), None)


def view(lane: str, commit: str, running: list[str], src: dict[str, str]) -> dict[str, Any]:
    sid = session_of(lane, src["registry"])
    if not sid:
        raise Refused("no_session", f"no session is registered for {lane}",
                      "an agent registers with fleet.py register; pick a running lane")
    ent = entity_of(sid, src["gatherer"])
    if ent is None:
        raise Refused("no_entity", f"the gatherer has no session {sid[:8]} for {lane} (nothing in its window)")
    paths = [p for p, _ in codemap.touched(ent)]
    if commit:
        roots: list[str] = []
        cache: dict[str, str | None] = {}
        for p in paths:
            r = codemap.repo_root(p, cache)
            if r and r not in roots:
                roots.append(r)
        m = codemap.build_commit(roots, commit)
    else:
        m = codemap.build(paths, ent.get("started"))
    return {"lane": lane, "commit": commit, "lanes": sorted(set(running) | {lane}), **m}


def main() -> int:
    req = json.loads(sys.stdin.read() or "{}")
    action, args = req.get("action"), req.get("args") or {}
    prev = (req.get("data") or {}).get("state") or {}
    lane = str(args.get("lane") or prev.get("lane") or req.get("lane") or "")
    commit = str(args["commit"] if "commit" in args else prev.get("commit") or "")
    running = list(((req.get("context") or {}).get("running_lanes")) or [])
    try:
        if action not in ("refresh", "show"):
            raise Refused("unknown_action", f"no action {action!r}", "refresh or show")
        state = view(lane, commit, running, sources())
        out = {"data": {"state": state}, "result": {"lane": lane, "commit": commit,
                                                    "files": sum(len(r["files"]) for r in state["repos"])}}
    except Refused as exc:
        out = {"error": {"code": exc.code, "message": exc.message, "hint": exc.hint}}
    sys.stdout.buffer.write(json.dumps(out).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
