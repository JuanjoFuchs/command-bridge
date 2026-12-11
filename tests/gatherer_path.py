"""Run a fleet test's board through the gatherer path (TNI spec 005 stage 2, AC7).

A fleet test that hands its readers a board (`fleet.cached_board` replaced by a lambda) states what those readers do
with each lane's files. On the gatherer path the same activity arrives as the gatherer's entities document instead.
`use_board(monkeypatch, board, "gatherer")` turns the test's board into that document (one session entity per row,
its files and commands as the contract carries them) and a registry naming those sessions, serves them, and leaves
the REAL `fleet.cached_board` -> `board_from_source` -> `gatherer_board.build_board` to make the board. The test's
claims then hold of what the gatherer path drew, not of the lambda.
"""
import json
import os

from command_bridge import fleet, gatherer_board

RECORDED = os.path.join(os.path.dirname(__file__), "fixtures", "gatherer-entities-v1.json")
FILE_KEYS = {"read": 0, "edit": 0, "write": 0, "chars": 0, "last_op": None}


def recorded() -> dict:
    """The recorded, scrubbed `GET /entities` (a fresh copy)."""
    with open(RECORDED, encoding="utf-8") as fh:
        return json.load(fh)


def serve(monkeypatch, doc: dict, registry: list, now: float | None = None, annotations: dict | None = None) -> None:
    """The gatherer serves `doc`, the registry is `registry`, and the clock reads `now` (default: the document's `t`).
    The board's last good document is `doc`, fetched just now, so the push (`wait=False`) draws it without a thread."""
    now = float(doc.get("t") or 0.0) if now is None else now
    monkeypatch.setattr(gatherer_board, "fetch_entities", lambda timeout=None, held=None: json.loads(json.dumps(doc)))
    monkeypatch.setattr(fleet, "_load_registry", lambda: [dict(r) for r in registry])
    monkeypatch.setattr(fleet.time, "time", lambda: now)
    monkeypatch.setattr(fleet, "_GDOC", {"doc": json.loads(json.dumps(doc)), "at": now, "inflight": False})
    monkeypatch.delenv("COMMAND_BRIDGE_FLEET_SOURCE", raising=False)
    # A test is an isolated run, which reads no gatherer it did not name (config.isolated, the rig rule); the fetch
    # above is faked, so the URL is only a name.
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", "http://127.0.0.1:9")
    if annotations is not None:
        def fake(files):
            return {p: {**f, **annotations.get(p, {"repo": None, "in_repo": False, "dirty": False})}
                    for p, f in files.items()}
        monkeypatch.setattr(fleet, "_annotate_git", fake)
        monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many: [fake(f) for f in many])   # a build's one call


def as_entities(board: dict) -> tuple[dict, list, dict, float]:
    """A test's fleet-shaped board -> (entities document, registry, git annotations, now). A row whose session has no
    activity at all (a dead pane file) gets no entity, as the gatherer lists none for it."""
    agents, registry, notes, stamps = [], [], {}, []
    for i, row in enumerate(board.get("lanes") or []):
        act = row.get("activity") or {}
        sid = f"00000000-0000-4000-8000-{i + 1:012d}"
        epoch = act.get("last_activity_epoch")
        files = {}
        for p, f in (act.get("files") or {}).items():
            t = f.get("t") if f.get("t") is not None else epoch
            files[p] = {**FILE_KEYS, **{k: f[k] for k in FILE_KEYS if k in f}, "t": float(t or 0.0)}
            notes[p] = {k: f[k] for k in ("repo", "in_repo", "dirty") if k in f}
            stamps.append(files[p]["t"])
        commands = {k: dict(c) for k, c in (act.get("commands") or {}).items()}
        registry.append({"lane": row.get("lane"), "pane": row.get("pane"), "harness": row.get("harness") or "claude-code",
                         "session_id": sid})
        if files or commands or epoch:
            agents.append({"id": sid, "harness": "claude-code", "name": row.get("lane"), "parent": None, "type": None,
                           "desc": None, "started": 0.0, "ended": None, "state": "idle", "since": 0.0, "open": False,
                           "last": None, "files": files, "commands": commands})
    now = float(board.get("server_epoch") or max(stamps, default=0.0))
    doc = {"schema": 1, "t": now, "seq": 1, "oldest": 1, "window_s": 86400, "agents": agents}
    return doc, registry, notes, now


def use_board(monkeypatch, board: dict, source: str) -> None:
    """`fleet` hands the readers the board itself, as the test always did; `gatherer` makes the real board from it
    through the gatherer path."""
    if source == "fleet":
        monkeypatch.setattr(fleet, "cached_board", lambda *a, **k: board)
        return
    doc, registry, notes, now = as_entities(board)
    serve(monkeypatch, doc, registry, now, notes)
