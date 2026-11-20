"""command_bridge.agent_state — what every agent is doing, read from an optional agent-state file.

Command Bridge can take each lane's state (working, idle, blocked, off) from a JSON file another
program writes. Command Bridge only reads it: `/fleet/state`, the page's cards and the lead alerts all
take their state from here, so they cannot disagree with each other. Nothing in this repo writes it.

The file is `COMMAND_BRIDGE_AGENT_STATE_FILE`, default `~/.agent-state/agents.json`. Its format:

    {"t": <unix seconds the writer stamped it>,
     "agents": [{"lane": "<lane name>", "up": true,
                 "activity": "working" | "delegating" | "waiting" | "idle",
                 "since": <unix seconds this activity began>, "voice": <optional>}, ...]}

The writer should replace it atomically (write a temp file, then rename) about once a second.

When the file is missing, unreadable or older than `AGENT_STATE_STALE_S`, the state is UNAVAILABLE,
said so with a remedy, and never derived here instead. Everything else in Command Bridge works without it.

STDLIB ONLY, like `fleet`.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import config

CODE = "agent_state_unavailable"
ENV = "COMMAND_BRIDGE_AGENT_STATE_FILE"

# The file's four activity words -> the words Command Bridge's views already speak (`working`,
# `idle`, `blocked`, plus `off` for a pane that is down). Delegating is working: its sub-agents are
# doing the lane's work. Waiting is `blocked`, stopped on a prompt only he can answer.
WORDS = {"working": "working", "delegating": "working", "waiting": "blocked", "idle": "idle"}


def path() -> Path:
    """The agent-state file: `COMMAND_BRIDGE_AGENT_STATE_FILE`, else `~/.agent-state/agents.json`."""
    return Path(config.agent_state_file())


def _num(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _unavailable(why: str) -> dict[str, Any]:
    remedy = (f"run a program that writes the agent-state file (format in command_bridge/agent_state.py), "
              f"or point {ENV} at one")
    return {"error": f"agent state unavailable: {why}", "code": CODE, "remedy": remedy}


def read(file: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """`{"doc": <agent-state document>}`, or the unavailable error (`error`, `code`, `remedy`). Never
    raises. A refused open (the writer's rename in flight) is retried before it counts."""
    p = Path(file) if file is not None else path()
    now = time.time() if now is None else now
    text = None
    for attempt in range(config.AGENT_STATE_READ_RETRIES + 1):
        try:
            text = p.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return _unavailable(f"{p} is missing")
        except PermissionError:
            if attempt == config.AGENT_STATE_READ_RETRIES:
                return _unavailable(f"{p} can't be opened")
            time.sleep(config.AGENT_STATE_RETRY_S)
        except OSError as exc:
            return _unavailable(f"{p} can't be read ({type(exc).__name__})")
    try:
        doc = json.loads(text or "")
    except ValueError:
        return _unavailable(f"{p} is not JSON")
    if not isinstance(doc, dict) or not isinstance(doc.get("agents"), list):
        return _unavailable(f"{p} has no agents list")
    t = _num(doc.get("t"))
    if t is None:
        return _unavailable(f"{p} is unstamped")
    age = float(now) - t
    if not age <= config.AGENT_STATE_STALE_S:
        return _unavailable(f"{p} is {round(age)} s old")
    return {"doc": doc}


def lane_rows(doc: dict, lanes: list) -> dict[str, dict[str, Any]]:
    """PURE. Each lane in `lanes`, in order: `{"state", "activity", "since", "voice"}` from its record,
    plus `idle_s` (whole seconds idle at the document's own time) when idle. `state` is `off` when its
    pane is down, else its activity in the views' words (`WORDS`). A lane the document doesn't name is
    `{"state": "unknown"}`."""
    by: dict[str, dict] = {}
    for a in doc.get("agents") or []:
        if isinstance(a, dict) and a.get("lane"):
            by.setdefault(str(a["lane"]), a)
    t = _num(doc.get("t"))
    out: dict[str, dict[str, Any]] = {}
    for name in lanes:
        a = by.get(name)
        if a is None:
            out[name] = {"state": "unknown"}
            continue
        state = WORDS.get(str(a.get("activity")), "unknown") if a.get("up") else "off"
        row: dict[str, Any] = {"state": state, "activity": a.get("activity"), "since": a.get("since"),
                               "voice": a.get("voice")}
        since = _num(a.get("since"))
        if state == "idle" and t is not None and since is not None:
            row["idle_s"] = int(max(0.0, t - since))
        out[name] = row
    return out


def snapshot(lanes: list, now: float | None = None, file: Path | None = None) -> dict[str, Any]:
    """`{"t", "lanes": lane_rows(...)}` for these lanes, or the unavailable error."""
    got = read(file, now)
    if "error" in got:
        return got
    doc = got["doc"]
    return {"t": doc.get("t"), "lanes": lane_rows(doc, lanes)}
