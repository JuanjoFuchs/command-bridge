"""Spec 068: every FLEET_DIGEST_S each lead gets ONE digest of the lanes under it, each agent's state against its open asks.

JJ: *"we should have a script of some sort that keeps an eye on the agents
via their session logs or via herder and also on their tasks that they are supposed to be working on and give you
alerts every I don't know fifteen minutes thirty minutes"* · *"So that you can keep them busy."* · *"I would like that
to be more proactive and deterministic."*

DUMB like spec 058, whose facts it reuses: the state, when it began, a current hang or stall, all come from the 058
tracker and inputs; the asks come from a configured command (`COMMAND_BRIDGE_ASKS_CMD`, a task-list command),
run out of process. `digest` only joins the two and names the joins past a threshold. PURE but for `read_asks`.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import signal
import subprocess
from typing import Any

from . import alerts as alerts_mod
from . import config
from . import liaison as liaison_mod

OPEN = ("todo", "show", "waiting", "doing", "blocked", "scheduled")
"""An ask's states that are still open (the tasks command's board columns; a checked box reads `done`)."""
WORK = ("todo", "doing")
"""The states that mean work the agent could be doing now: `show` and `waiting` wait on him, `blocked` on others."""
FLAGS = ("idle_with_work", "busy_without_ask", "hung", "blocked", "stalled", "asks_without_agent")


def read_asks(argv: list[str] | None, timeout_s: float) -> tuple[list[dict] | None, str | None]:
    """(the open asks, None) or (None, why not). The command's stdout is one JSON object with `tasks: [{owner, state,
    task, asked, key}]`. Never raises: an unset, failing, slow or garbled source is a reason, and the digest still goes."""
    if not argv:
        return None, "no asks source (COMMAND_BRIDGE_ASKS_CMD unset)"
    try:
        code, out, err = _run_tree(argv, timeout_s)
    except subprocess.TimeoutExpired:
        return None, f"asks source timed out after {timeout_s:g} s"
    except OSError as exc:
        return None, f"asks source could not start: {exc}"
    if code != 0:
        return None, f"asks source exited {code}: {err.strip()[-160:]}"
    try:
        doc = json.loads(out)
    except ValueError:
        return None, "asks source printed no JSON"
    tasks = doc.get("tasks") if isinstance(doc, dict) else None
    if not isinstance(tasks, list):
        return None, "asks source JSON has no tasks list"
    # (`standing` too: not an open ask to count, but it exempts its owner from busy_without_ask)
    return [t for t in tasks if isinstance(t, dict) and t.get("owner") and t.get("state") in OPEN + ("standing",)], None


def _run_tree(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
    """Run `argv` and return (exit code, stdout, stderr), or raise TimeoutExpired with everything it started killed.

    THE TIMEOUT HOLDS FOR THE WHOLE TREE. `subprocess.run(timeout=)` kills only the child, then reads its pipes to the
    end with no limit, so a grandchild still holding stdout made a 5 s limit take 33 s, and the digest flag stayed set
    for all of it, so every later digest stopped. Here the command runs in a job object on Windows (kill-on-close, so
    terminating it ends every descendant, even one whose parent already exited) or in its own session elsewhere (the
    process group is killed); the pipes then close and the last read is bounded."""
    kw: dict[str, Any] = {}
    if os.name != "nt":
        kw["start_new_session"] = True
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, **kw)
    job = _job_for(proc) if os.name == "nt" else None
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_tree(proc, job)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass                                    # the pipes are abandoned rather than waited on
        raise
    finally:
        if job is not None:
            _close_job(job)                         # kill-on-close: anything left behind ends here too
    def dec(b: Any) -> str:                         # the pipes' bytes (no text mode), or None
        return (b or b"").decode("utf-8", errors="replace")
    return proc.returncode, dec(out), dec(err)


def _job_for(proc: subprocess.Popen) -> Any:
    """A kill-on-close job object holding `proc`, or None if Windows refuses (the child alone is then killed). A
    grandchild started before the assignment escapes it; the child would have to spawn within microseconds of
    starting for that, and an asks command parses its arguments first."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.OpenProcess.restype = wintypes.HANDLE
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class _Ext(ctypes.Structure):
        _fields_ = [("Basic", _Basic), ("Io", _Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    info = _Ext()
    info.Basic.LimitFlags = 0x2000                  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))  # Extended
    h = k32.OpenProcess(0x0001 | 0x0100, False, proc.pid)   # PROCESS_TERMINATE | PROCESS_SET_QUOTA
    ok = bool(h) and bool(k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(h)))
    if h:
        k32.CloseHandle(wintypes.HANDLE(h))
    if not ok:
        k32.CloseHandle(wintypes.HANDLE(job))
        return None
    return job


def _kill_tree(proc: subprocess.Popen, job: Any) -> None:
    """End the command and everything it started: the job on Windows, the process group elsewhere, the child always."""
    try:
        if job is not None:
            import ctypes
            ctypes.WinDLL("kernel32").TerminateJobObject(ctypes.c_void_p(job), 1)
        elif os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:                               # noqa: BLE001 — fall back to the one we know
        pass
    try:
        proc.kill()
    except Exception:                               # noqa: BLE001
        pass


def _close_job(job: Any) -> None:
    import ctypes
    ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(job))


def _chain(lane: str, liaisons: dict, teams: dict | None, lanes: list) -> list[str]:
    """Every lead above `lane`: its team leads that have a lane, nearest first, then the liaison that speaks for it."""
    parent = liaison_mod.team_parents(teams)
    out, node, seen = [], lane, {lane}
    while node in parent and parent[node] not in seen:
        node = parent[node]
        seen.add(node)
        if node in lanes:
            out.append(node)
    top = liaison_mod.liaison_for(liaisons, lane, teams)
    if top and top != lane and top not in out:
        out.append(top)
    return out


def _hhmm(epoch: float) -> str:
    return _dt.datetime.fromtimestamp(epoch).strftime("%H:%M")


def rows(lanes: list, inputs: dict, tracker: alerts_mod.Tracker, asks: list[dict] | None, liaisons: dict,
         teams: dict | None, now: float, th: dict) -> list[dict]:
    """One row per running lane (FR2), each with its flags (FR3)."""
    out = []
    for lane in lanes:
        inp = inputs.get(lane) or {}
        state = inp.get("state") if inp.get("state") in alerts_mod.EPISODE_STATES else "unknown"
        ep = tracker.episodes.get(lane)
        for_s = int(now - ep[1]) if ep and ep[0] == state else None
        hang_at = tracker.hangs.get(lane)
        hung = hang_at is not None and (lane, "lane_hung", hang_at) in tracker.fired
        stall = tracker.stalls.get(lane)
        stalled = stall is not None and now - stall[0] >= th["stall_s"]
        chain = _chain(lane, liaisons, teams, lanes)
        row: dict[str, Any] = {"lane": lane, "lead": chain[0] if chain else None, "state": state, "for_s": for_s,
                               "hung_s": int(now - hang_at) if hung and hang_at is not None else None,
                               "stalled": stall[1] if stalled and stall else None, "jobs": int(inp.get("jobs") or 0),
                               "_chain": chain}
        mine = [t for t in (asks or []) if t.get("owner") == lane]
        if asks is None:
            row["asks"] = None
        else:
            counts = {s: sum(1 for t in mine if t.get("state") == s) for s in OPEN}
            oldest = sorted((t for t in mine if t.get("state") in WORK), key=lambda t: str(t.get("asked") or ""))[:2]
            row["asks"] = {"by_state": {s: n for s, n in counts.items() if n},
                           "oldest": [{"task": str(t.get("task") or "")[:120], "asked": t.get("asked"),
                                       "key": t.get("key"), "state": t.get("state")} for t in oldest]}
        work = sum(1 for t in mine if t.get("state") in WORK)
        standing = any(t.get("state") == "standing" for t in mine)
        flags = []
        if asks is not None and state == "idle" and (for_s or 0) >= th["idle_s"] and work:
            flags.append("idle_with_work")
        if (asks is not None and state == "working" and (for_s or 0) >= th["unasked_s"] and not work
                and lane not in liaisons and not standing):
            flags.append("busy_without_ask")
        if hung:
            flags.append("hung")
        if state == "blocked" and (for_s or 0) >= th["blocked_s"]:
            flags.append("blocked")
        if stalled:
            flags.append("stalled")
        row["flags"] = flags
        out.append(row)
    return out


def _say(row: dict) -> str:
    """One flag line for `text`, e.g. `deneb idle 42m, 3 asks`."""
    lane, bits = row["lane"], []
    for f in row["flags"]:
        if f == "idle_with_work":
            n = sum(v for s, v in ((row.get("asks") or {}).get("by_state") or {}).items() if s in WORK)
            bits.append(f"idle {alerts_mod.human(row['for_s'] or 0)} with {n} ask(s)")
        elif f == "busy_without_ask":
            bits.append(f"working {alerts_mod.human(row['for_s'] or 0)} with no ask")
        elif f == "hung":
            bits.append(f"hung {alerts_mod.human(row['hung_s'] or 0)}")
        elif f == "blocked":
            bits.append(f"blocked {alerts_mod.human(row['for_s'] or 0)}")
        elif f == "stalled":
            bits.append("stalled")
    return f"{lane} " + ", ".join(bits)


def _next(row: dict, lead: str) -> str:
    lane = row["lane"]
    tips = {"idle_with_work": f"give {lane} its next ask: `command-bridge brief --lane {lane} \"[from {lead}] ...\"` "
                              f"(its asks: `<asks command> --owner {lane}`)",
            "busy_without_ask": f"ask {lane} what it is on (`command-bridge brief --lane {lane}`), and log an ask for it "
                                f"or stop it",
            "hung": f"read {lane}'s screen (`herdr pane read <its pane> --source recent --lines 30`), then nudge or "
                    f"interrupt it",
            "blocked": f"read what {lane} is asking (`herdr pane read <its pane> --source visible`) and answer it, or take "
                       f"it to him",
            "stalled": f"nudge {lane}: `herdr agent prompt <its pane> \"continue\"`"}
    return "; ".join(tips[f] for f in row["flags"] if f in tips)


def digest(lanes: list, inputs: dict, tracker: alerts_mod.Tracker, asks: list[dict] | None, asks_error: str | None,
           liaisons: dict, teams: dict | None, now: float, th: dict, previous: dict, *,
           live: set[str] | frozenset[str] | None) -> tuple[list[dict], dict]:
    """(one `fleet_digest` alert per lead with a lane under it, and per liaison always; the new `previous`).
    `previous` is {lead: {(lane, flag): digests in a row it has been carried}}; a digest WAKES (`wake: True`) when it
    carries a pair the lead's last digest did not, or one carried `th["renag_n"]` digests in a row (FR6). PURE.

    RUNNING (FR2) is a named lane with a live agent pane: `live`, the labels herdr lists now. A lane named once stays
    in the session's names after its agent has gone, so the names alone counted 11 running with only the liaison up.
    `live` is None when the pane list can't be trusted (unread, or too old): then every named lane is counted, and the
    digest says so rather than give that count as fact. Required, so a caller can't fall back to the names unseen."""
    if not liaisons:
        return [], {}
    named = list(lanes)
    lanes = named if live is None else [ln for ln in named if ln in live]
    all_rows = rows(lanes, inputs, tracker, asks, liaisons, teams, now, th)
    chained = [ln for ln in lanes if any(ln in r["_chain"] for r in all_rows)]
    leads = list(dict.fromkeys([*[ln for ln in named if ln in liaisons], *chained]))
    running = set(lanes)
    orphans: dict[str, int] = {}
    for t in asks or []:
        if t.get("state") in WORK and t.get("owner") not in running:
            orphans[str(t["owner"])] = orphans.get(str(t["owner"]), 0) + 1
    out, new_prev = [], {}
    for lead in leads:
        mine = [r for r in all_rows if lead in r["_chain"]]
        top = lead in liaisons
        carried = {(r["lane"], f) for r in mine for f in r["flags"]}
        if top and orphans:
            carried |= {(o, "asks_without_agent") for o in orphans}
        before = previous.get(lead) or {}
        counts = {k: (before.get(k) or 0) + 1 for k in carried}
        new_prev[lead] = counts
        # (a pair's first digest, n = 1, and every renag_n-th after it: 1, 3, 5... at the default 2)
        # ONE WAKE PER REASON: with the heartbeat on, it carries an idle lane, so this flag alone wakes
        # nobody here.
        wake = any((n - 1) % max(1, th["renag_n"]) == 0 for (_ln, f), n in counts.items()
                   if not (f == "idle_with_work" and th.get("heartbeat")))
        flagged = [r for r in mine if r["flags"]]
        bits = [_say(r) for r in flagged]
        if top and orphans:
            bits.append("asks with no agent: " + ", ".join(f"{o} ({n})" for o, n in sorted(orphans.items())))
        count = f"{len(mine)} running" if live is not None else f"{len(mine)} named (pane list unread)"
        text = (f"fleet {_hhmm(now)}: {count}, " + ("; ".join(bits) if bits else "nothing to act on")
                + (f" (asks unread: {asks_error})" if asks_error else ""))
        nxt = "; ".join(t for t in (_next(r, lead) for r in flagged) if t)
        if top and orphans:
            nxt = (nxt + "; " if nxt else "") + ("asks wait on agents that are not running: start one, or move the "
                                                 "asks (`<asks command> --owner <agent>`)")
        public_rows = [{k: v for k, v in r.items() if not k.startswith("_")} for r in mine]
        out.append({"kind": "fleet_digest", "lane": "fleet", "lead": lead, "state": "digest", "for_s": 0,
                    "since": alerts_mod._iso(now), "wake": wake, "rows": public_rows, "running_unknown": live is None,
                    "asks_without_agent": dict(sorted(orphans.items())) if top else {},
                    **({"asks_error": asks_error} if asks_error else {}),
                    "text": text, "next": nxt or "nothing to do", "_since": now})
    return out, new_prev


def thresholds() -> dict:
    """The digest's thresholds from config: 058's idle, blocked and stall limits, and 068's own two."""
    return {"idle_s": config.liaison_idle_s(), "blocked_s": config.liaison_blocked_s(),
            "stall_s": config.liaison_stall_s(), "unasked_s": config.fleet_unasked_s(),
            "renag_n": config.fleet_renag_n(), "heartbeat": config.heartbeat_s() > 0}
