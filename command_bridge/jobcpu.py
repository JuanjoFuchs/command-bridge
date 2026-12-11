"""command_bridge.jobcpu — which process a lane's background job is, and how much CPU it has used since.

The hang alarm (alerts.py `_hangs`) gives a lane with a background job of its own an hour, because a long test run or
render is quiet by design (vela). That let the hang through: a script waiting with no limit on a
save, 40 minutes, silent from its start. What tells a quiet job from a hung one is CPU: a test run or a render burns it,
a script blocked on a wait uses none (vela).

The job records (TNI's agent-state file) carry no pid and, by TNI's rule, no command text: only the command's name, the
script it ran (`target`), and when the call started (`t`). The harness starts a background job through a shell of its
own, so the job is not under the agent's process tree either. So a job is FOUND: a process created within
`JOB_MATCH_SLACK_S` of the call whose command line names both the command and its target, the topmost such process if
several nest (the harness's bash and the bash it runs); its tree is that process and everything under it. Two separate
matches is AMBIGUOUS, and nothing is judged on a guess. `match` and `tree_cpu` are pure; `snapshot` and `cpu_of` read the machine.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable
from typing import Any

from . import config

_QUOTES = re.compile(r"[\"'\\]")
_SPACE = re.compile(r"\s+")


def _norm(s: str) -> str:
    """A command line as text to search: no quotes or backslashes (the harness wraps and escapes), one space, lower."""
    return _SPACE.sub(" ", _QUOTES.sub("", s or "").replace("/", " ")).strip().lower()


def _needles(job: dict[str, Any]) -> list[str]:
    """What a job's process command line must contain: its command's name and, when it ran a script, the script's name."""
    out = []
    command = str(job.get("command") or "").strip()
    if command:
        out.append(_norm(os.path.basename(command.replace("\\", "/"))))
    target = str(job.get("target") or "").strip()
    if target:
        out.append(_norm(os.path.basename(target.replace("\\", "/"))))
    return [n for n in out if n]


def match(job: dict[str, Any], procs: Iterable[dict[str, Any]],
          slack_s: float = config.JOB_MATCH_SLACK_S) -> dict[str, Any]:
    """{state: "matched", root, pids} for exactly one process tree; {state: "unmatched"} for none; {state: "ambiguous",
    roots} for more than one; {state: "unknown"} when the job record can't be matched at all (no time, no command: an
    older TNI)."""
    table = list(procs)
    needles = _needles(job)
    t = job.get("t")
    if not needles or not isinstance(t, (int, float)):
        return {"state": "unknown"}
    cands = [p for p in table if isinstance(p.get("created"), (int, float)) and abs(p["created"] - t) <= slack_s
             and all(n in _norm(str(p.get("cmdline") or "")) for n in needles)]
    pids = {p["pid"] for p in cands}
    roots = sorted(p["pid"] for p in cands if p.get("ppid") not in pids)
    if not roots:
        return {"state": "unmatched"}
    if len(roots) > 1:
        return {"state": "ambiguous", "roots": roots}
    return {"state": "matched", "root": roots[0], "pids": sorted(_tree(roots[0], table))}


def _tree(root: int, table: list[dict[str, Any]]) -> set[int]:
    kids: dict[int, list[int]] = {}
    for p in table:
        kids.setdefault(p.get("ppid"), []).append(p["pid"])   # type: ignore[arg-type]
    out, todo = set(), [root]
    while todo:
        pid = todo.pop()
        if pid in out:
            continue
        out.add(pid)
        todo.extend(kids.get(pid, []))
    return out


def tree_cpu(pids: Iterable[int], procs: Iterable[dict[str, Any]]) -> float:
    """CPU seconds (user + system) used so far by the processes `pids` still alive in `procs`."""
    want = set(pids)
    return round(sum(float(p.get("cpu_s") or 0.0) for p in procs if p["pid"] in want), 3)


def snapshot(jobs: Iterable[dict[str, Any]], slack_s: float = config.JOB_MATCH_SLACK_S) -> list[dict[str, Any]]:
    """The process table `match` needs for these jobs, read as little as it can be: {pid, created} for every process;
    `ppid` only for one created since the earliest job (less the slack), since a job's tree is that process and its
    descendants, all born after it; `cmdline` only for one created within the slack of some job, the only ones `match`
    can pick. No CPU: `cpu_of` reads it for the matched tree alone. One that ends mid-read is skipped.

    🔴 NEVER EVERY PROCESS'S CPU OR PPID (measured on 680776d): reading cpu_times, ppid and cmdline
    for all ~540 processes took 4.6 s of CPU per alert tick (every ~20 s, half the idle server's CPU), because for the
    ~200 processes psutil cannot open, cpu_times falls back to a whole-system query, about 18 ms each.

    A process's parent and command line never change for its life, so each is read once per (pid, create time) and kept
    (`_SEEN`) while the process lives: every tick read them again for every process born since the job, about 0.2 s
    of the tick's CPU while a job ran, the denied ones about 25 ms each (procyon, his machine). A pid reused by a new
    process has another create time, so it is read afresh; a gone process is dropped."""
    import psutil
    times = [float(j["t"]) for j in jobs if isinstance(j, dict) and isinstance(j.get("t"), (int, float))]
    if not times:
        return []
    earliest = min(times) - slack_s
    out = []
    alive: set[tuple[int, float]] = set()
    parents: dict[int, int] | None = None
    for p in psutil.process_iter(["create_time"]):
        try:
            created = p.info.get("create_time")
            row: dict[str, Any] = {"pid": p.pid, "created": created}
            if isinstance(created, (int, float)) and created >= earliest:
                key = (p.pid, created)
                alive.add(key)
                seen = _SEEN.setdefault(key, {})
                if "ppid" not in seen:
                    if parents is None:
                        parents = _parent_map(psutil)
                    seen["ppid"] = parents[p.pid] if p.pid in parents else _read(p.ppid, psutil)
                row["ppid"] = seen["ppid"]
                if any(abs(created - t) <= slack_s for t in times):
                    if "cmdline" not in seen:
                        seen["cmdline"] = " ".join(_read(p.cmdline, psutil) or [])
                    row["cmdline"] = seen["cmdline"]
            out.append(row)
        except (psutil.NoSuchProcess, OSError, KeyError):
            continue
    for key in [k for k in _SEEN if k not in alive]:
        del _SEEN[key]
    return out


_SEEN: dict[tuple[int, float], dict[str, Any]] = {}
"""(pid, create time) -> its `ppid` and `cmdline` as first read: neither changes while the process lives."""


def _parent_map(psutil: Any) -> dict[int, int]:
    """{pid: parent pid} for the whole machine in one read, or {} where psutil has none (then each is read alone).
    On Windows psutil's own `ppid()` builds this whole map for every single call, about 25 ms each: one map per
    table read, not one per new process (procyon, profiled on his machine). psutil keeps it in its platform module."""
    try:
        return dict(psutil._psplatform.ppid_map())
    except Exception:                                    # noqa: BLE001 -- not this platform's, or not this psutil's
        return {}


def _read(getter: Any, psutil: Any) -> Any:
    """A process attribute, or None when it is denied (the row stays, as process_iter's ad_value kept it)."""
    try:
        return getter()
    except psutil.AccessDenied:
        return None


def cpu_of(rows: Iterable[dict[str, Any]]) -> dict[int, float]:
    """CPU seconds (user + system) of each process in `rows` ({pid, created}) still alive as the same process: a pid
    reused since the table was read (another create time) or gone is left out; one whose CPU is denied reads 0.0, as the
    whole-table read gave it."""
    import psutil
    out: dict[int, float] = {}
    for r in rows:
        try:
            p = psutil.Process(r["pid"])
            if r.get("created") is not None and abs(p.create_time() - float(r["created"])) > 0.01:
                continue
            cpu = _read(p.cpu_times, psutil)
            out[r["pid"]] = float(cpu.user + cpu.system) if cpu else 0.0
        except (psutil.NoSuchProcess, OSError):
            continue
    return out
