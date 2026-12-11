"""command_bridge.agent_state — what every agent is doing, read from the gatherer's file.

Tokens Not Included spec 002 FR11/FR12. JJ: *"I would like Command Bridge to also
leverage that agent state file."* The standalone gatherer (`tni-agents`) owns the rule of working,
idle, waiting and delegating (listeners, background jobs, herdr's word, the session logs) and writes
one document to `~/.agent-state/agents.json` about once a second. Command Bridge only reads it: its
`/fleet/state`, the page's cards and the lead alerts all take their state from here, so they cannot
disagree with each other or with TNI. One writer (TC5): nothing in this repo writes that file.

When the file is missing or older than `AGENT_STATE_STALE_S`, the state is UNAVAILABLE, said so, and
never derived here instead; a serving Command Bridge then starts the gatherer (a second start while
one runs exits at once on the gatherer's side, which holds its port as the lock).

STDLIB ONLY, like `fleet`.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import config

CODE = "agent_state_unavailable"

# The gatherer's four activity words -> the words Command Bridge's views already speak (`working`,
# `idle`, `blocked`, plus `off` for a pane that is down). Delegating is working: its sub-agents are
# doing the lane's work. Waiting is herdr's `blocked`, stopped on a prompt only he can answer.
WORDS = {"working": "working", "delegating": "working", "waiting": "blocked", "idle": "idle"}

# A serve turns this on (server.run); a test that builds the app never spawns anything.
AUTOSTART = {"on": False, "last": 0.0, "pid": None}


def path() -> Path:
    """The gatherer's file: fixed by the gatherer (TC4), so not a setting here. On an isolated run
    (`config.isolated`) it is the scratch dir's own, never his live one in his home (vela)."""
    if config.isolated():
        return Path(config.session_dir()) / ".agent-state" / "agents.json"
    return Path.home() / ".agent-state" / "agents.json"


def _num(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _unavailable(why: str) -> dict[str, Any]:
    cmd = config.agents_cmd()
    remedy = (f"start the gatherer: `{cmd}` (COMMAND_BRIDGE_AGENTS_CMD); a serving Command Bridge "
              f"starts it itself" if cmd else
              "install Tokens Not Included's `tni-agents`, or set COMMAND_BRIDGE_AGENTS_CMD to the "
              "command that starts it")
    return {"error": f"agent state unavailable: {why}", "code": CODE, "remedy": remedy}


def read(file: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """`{"doc": <agent-state document>}`, or the unavailable error (`error`, `code`, `remedy`). Never
    raises. A refused open (the gatherer's rename in flight) is retried before it counts."""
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
    """`{"t", "lanes": lane_rows(...)}` for these lanes, or the unavailable error. On a serve, an
    unavailable read also starts the gatherer (rate-limited, `start_gatherer`)."""
    got = read(file, now)
    if "error" in got:
        if AUTOSTART["on"]:
            start_gatherer(now)
        return got
    doc = got["doc"]
    return {"t": doc.get("t"), "lanes": lane_rows(doc, lanes)}


def detached() -> dict[str, Any]:
    """Popen options for a program that outlives this server: no console (so no window on Windows), its own
    process group, nothing inherited. The gatherer's start and the companion's (companion.py) share them."""
    kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                          "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kw["start_new_session"] = True
    return kw


def start_gatherer(now: float | None = None,
                   popen: Callable[..., Any] = subprocess.Popen) -> dict[str, Any]:
    """Start the gatherer, detached so it outlives this server and TNI keeps its agent state. At most
    once per `AGENT_STATE_RESTART_S`. Returns `{"started": pid}`, `{"skipped": reason}` or an error."""
    now = time.time() if now is None else now
    if now - AUTOSTART["last"] < config.AGENT_STATE_RESTART_S:
        return {"skipped": "started recently"}
    AUTOSTART["last"] = now
    argv = config.agents_argv()
    if not argv:
        return {"error": "no gatherer to start", "code": "no_gatherer",
                "remedy": "set COMMAND_BRIDGE_AGENTS_CMD to the command that starts `tni-agents`"}
    try:
        proc = popen(argv, **detached())
    except OSError as exc:
        return {"error": f"can't start the gatherer: {exc}", "code": "gatherer_start_failed",
                "remedy": "check COMMAND_BRIDGE_AGENTS_CMD (`command-bridge config get "
                          "COMMAND_BRIDGE_AGENTS_CMD`)"}
    AUTOSTART["pid"] = getattr(proc, "pid", None)
    return {"started": AUTOSTART["pid"], "argv": argv}
