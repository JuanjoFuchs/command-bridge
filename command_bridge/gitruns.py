"""Every git process the server starts, counted by subcommand, with the rate over the last minute (status `git_calls`).

The fleet's dirty-dot poll once ran `git status` across every repo several times a second; a pathspec and a floor cut
it, and nothing showed the rate afterwards, so the fix could only be argued, not read. Each call site now starts git
through `run`, which counts it (by the subcommand after `-C <dir>`) and keeps the last minute's start times, bounded.
The counts are the herdr counter's shape (`herdr_calls`): since the server started, plus `per_min`.

GIT ANSWERS FROM THE FOLDER'S FILES AND STARTS NOTHING THE FOLDER NAMES. `run` holds the rule for every call: the settings
and the environment below, and only the subcommands reviewed for it (`READS`). No other module starts git
(tests/test_git_calls.py).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Any

RECENT_MAX = 4096          # start times kept for the per-minute rate: more than any sane minute, bounded either way
_LOCK = threading.Lock()
CALLS: dict[str, Any] = {"since": time.time(), "counts": {}, "recent": deque(maxlen=RECENT_MAX), "cpu_s": {},
                         "by_root": {}}


CREATE_SUSPENDED = 0x00000004


class _Job:
    """A Windows job object around one started process and EVERY process it starts, for their CPU together.

    The server's own CPU never counts a git it starts, so the board's git looked free in loop_cost while about 80 git
    processes ran in five minutes. And git.exe on Windows is a launcher: it starts the real git as its child, so the
    process's own times were about 5 % of the run (0.047 s against 0.953 s on one git log). A job's accounting covers
    every process ever in it, descendants and any other launcher included. The process starts suspended, joins the job,
    then runs, so nothing it starts can escape. Other systems: no job, and the CPU stays unmeasured (None, never 0)."""

    def __init__(self) -> None:
        self.handle = None
        if sys.platform != "win32":
            return
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        self.handle = k32.CreateJobObjectW(None, None) or None

    def flags(self) -> int:
        return CREATE_SUSPENDED if self.handle else 0

    def adopt(self, proc: subprocess.Popen) -> None:
        """Put the suspended process in the job and let it run. A process that can't join still runs, unmeasured."""
        if not self.handle:
            return
        import ctypes
        h = ctypes.c_void_p(int(proc._handle))  # type: ignore[attr-defined]
        if not ctypes.windll.kernel32.AssignProcessToJobObject(ctypes.c_void_p(self.handle), h):
            self.close()
        ctypes.windll.ntdll.NtResumeProcess(h)

    def cpu_s(self) -> float | None:
        """User + kernel CPU of every process the job has held (JobObjectBasicAccountingInformation)."""
        if not self.handle:
            return None
        import ctypes

        class _Acct(ctypes.Structure):
            _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                        ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                        ("TotalPageFaultCount", ctypes.c_ulong), ("TotalProcesses", ctypes.c_ulong),
                        ("ActiveProcesses", ctypes.c_ulong), ("TotalTerminatedProcesses", ctypes.c_ulong)]
        acct = _Acct()
        if not ctypes.windll.kernel32.QueryInformationJobObject(ctypes.c_void_p(self.handle), 1, ctypes.byref(acct),
                                                                ctypes.sizeof(acct), None):
            return None
        return (acct.TotalUserTime + acct.TotalKernelTime) / 1e7      # 100 ns ticks

    def kill(self) -> None:
        """End every process in the job (a timed-out launcher's child included)."""
        if self.handle:
            import ctypes
            ctypes.windll.kernel32.TerminateJobObject(ctypes.c_void_p(self.handle), 1)

    def close(self) -> None:
        if self.handle:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self.handle))
            self.handle = None


def subcommand(args: list[str]) -> str:
    """git's subcommand in an argument list: the first word after `git` and any `-C <dir>` / `-c <k=v>` pairs. PURE."""
    i = 1
    while i < len(args) and args[i] in ("-C", "-c"):
        i += 2
    return str(args[i]) if i < len(args) else "(none)"


ROOTS_MAX = 300
"""Repositories counted by name; past it, the rest are counted under "(other)", so the table stays bounded."""
ROOTS_SHOWN = 20
"""The busiest repositories `snapshot` lists."""


def root_of(args: list[str]) -> str:
    """The repository a git runs in: the last `-C <dir>` before its subcommand, else "(cwd)". PURE."""
    root, i = "(cwd)", 1
    while i + 1 < len(args) and args[i] in ("-C", "-c"):
        if args[i] == "-C":
            root = str(args[i + 1])
        i += 2
    return root


def note(args: list[str], now: float | None = None) -> None:
    sub = subcommand(args)
    root = root_of(args)
    with _LOCK:
        CALLS["counts"][sub] = CALLS["counts"].get(sub, 0) + 1
        CALLS["recent"].append(time.time() if now is None else now)
        # WHICH REPOSITORY RAN IT: a rise in `git status` a minute cannot be placed from totals alone.
        by_root = CALLS["by_root"]
        if root not in by_root and len(by_root) >= ROOTS_MAX:
            root = "(other)"
        row = by_root.setdefault(root, {})
        row[sub] = row.get(sub, 0) + 1


READS: dict[str, tuple[str, ...]] = {
    "config": (), "ls-files": (), "rev-parse": (),
    "status": ("--ignore-submodules=dirty",),
    "diff": ("--no-ext-diff", "--no-textconv", "--submodule=short", "--ignore-submodules=dirty"),
}
"""The subcommands `run` takes, each with the flags it always gets. A submodule moved to another commit counts; it is never
entered. A new subcommand is reviewed before it is added here."""
FILTERED = frozenset({"status", "diff"})       # those that compare a file's text: asked with `filters_off`
SETTINGS = (("core.fsmonitor", "false"), ("core.hooksPath", "/dev/null"), ("safe.bareRepository", "explicit"))
"""Given to every git as `-c`."""
HEEDED = "commandbridge.heeded"
"""Names nothing in git: set in the environment, and read back from there (`heeded`)."""


NOT_ASKED = "git was not asked: this repository has filter settings of its own that can't be turned off here"


def _env(args: list[str], base: Any = None) -> dict[str, str]:
    """The environment every git here gets: none of the caller's own GIT_*, no fetch, no prompt, no write to the index,
    and no looking past the repository the folder is in."""
    env = {k: v for k, v in (os.environ if base is None else base).items() if not k.upper().startswith("GIT_")}
    env.update(GIT_ALLOW_PROTOCOL="none", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    root = root_of(args)
    at = os.path.realpath("." if root == "(cwd)" else root)      # (as git sees it: a link's own parent is elsewhere)
    while not os.path.lexists(os.path.join(at, ".git")) and os.path.dirname(at) != at:
        at = os.path.dirname(at)
    if os.path.dirname(at) != at:
        env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(at)
    return _set(env, [(HEEDED, "1")])


def _set(env: dict[str, str], pairs: Any) -> dict[str, str]:
    """`env` with more git settings, for names that may hold a `=`. PURE."""
    n = int(env.get("GIT_CONFIG_COUNT", "0"))
    out = dict(env)
    for k, v in pairs:
        out[f"GIT_CONFIG_KEY_{n}"], out[f"GIT_CONFIG_VALUE_{n}"] = k, v
        n += 1
    out["GIT_CONFIG_COUNT"] = str(n)
    return out


def heeded(listed: str) -> bool:
    """Did this git take the settings given to it in its environment? HEEDED comes back in the listing, by git's own scope
    for them. PURE."""
    parts = listed.split("\0")
    return ("command", HEEDED) in zip(parts[::2], parts[1::2], strict=False)


def lfs_extended(listed: str) -> bool:
    """Does the repository have Git LFS extensions of its own? Then it is not asked about. PURE."""
    parts = listed.split("\0")
    return any(scope not in ("system", "global") and key.lower().startswith("lfs.extension.")
               for scope, key in zip(parts[::2], parts[1::2], strict=False))


def filters_off(listed: str) -> list[tuple[str, str]]:
    """The settings that empty each filter the repository itself names, from `git config --show-scope -z --name-only`. A
    filter only the user's own settings name stays on: they installed it (Git LFS), and without it every file it stores
    in another form reads changed. `required` is lifted with it. PURE."""
    parts, names = listed.split("\0"), {}
    for scope, key in zip(parts[::2], parts[1::2], strict=False):
        bits = key.split(".")
        if scope not in ("system", "global") and bits[0] == "filter" and len(bits) > 2:
            names[".".join(bits[1:-1])] = True
    return [(f"filter.{n}.{k}", v) for n in names for k, v in (("clean", ""), ("process", ""), ("required", "false"))]


def _flags(args: list[str]) -> list[str]:
    """`args` with SETTINGS before its subcommand and the subcommand's own flags (READS) right after it. PURE."""
    i = 1
    while i < len(args) and args[i] in ("-C", "-c"):
        i += 2
    fixed = [x for k, v in SETTINGS for x in ("-c", f"{k}={v}")]
    return [*args[:i], *fixed, args[i], *READS[subcommand(args)], *args[i + 1:]]


def run(args: list[str], *, timeout: float | None = None, env: Any = None, **kw: Any) -> subprocess.CompletedProcess:
    """subprocess.run for a git that only reads (the module's rule), counted. A subcommand not in READS is refused. When
    the repository's filters can't be listed or turned off, git is not asked, and that is the answer (NOT_ASKED)."""
    sub = subcommand(args)
    if args[0] != "git" or sub not in READS:
        raise ValueError(f"git {sub} has not been reviewed: see gitruns.READS")
    env = _env(args, env)
    if sub in FILTERED:
        at = [] if root_of(args) == "(cwd)" else ["-C", root_of(args)]
        ours = "|".join((r"^filter\.", r"^lfs\.", f"^{re.escape(HEEDED)}$"))
        named = counted(_flags(["git", *at, "config", "--show-scope", "-z", "--name-only", "--get-regexp", ours]),
                        timeout=timeout, env=env, **{**kw, "capture_output": True, "check": False})
        listed = named.stdout if isinstance(named.stdout, str) else named.stdout.decode("utf-8", "surrogateescape")
        off = filters_off(listed)
        if (named.returncode not in (0, 1)      # (1: nothing to list, on an old git)
                or lfs_extended(listed) or (off and not heeded(listed))):
            why = named.stderr or (NOT_ASKED if isinstance(named.stdout, str) else NOT_ASKED.encode())
            done = subprocess.CompletedProcess(args, named.returncode or 128, named.stdout[:0], why)
            if kw.get("check"):
                done.check_returncode()
            return done
        env = _set(env, off)
    done = counted(_flags(args), timeout=timeout, env=env, **kw)
    done.args = args
    return done


def counted(args: list[str], *, capture_output: bool = False, timeout: float | None = None, input: Any = None,
        check: bool = False, **kw: Any) -> subprocess.CompletedProcess:
    """subprocess.run, counted, with the child's own CPU added to its subcommand's `cpu_s`. Counted before it starts,
    so a git that hangs or fails still shows. subprocess.run's own steps, since it closes the process before its CPU
    can be read: start, communicate within the timeout (killed and reaped past it), read the CPU, then the result."""
    note(args)
    if capture_output:
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    if input is not None:
        kw["stdin"] = subprocess.PIPE
    job = _Job()
    try:
        with subprocess.Popen(args, creationflags=kw.pop("creationflags", 0) | job.flags(), **kw) as proc:
            job.adopt(proc)
            try:
                out, err = proc.communicate(input, timeout=timeout)
            except subprocess.TimeoutExpired:
                job.kill()              # (the whole tree: killing the launcher alone left the real git running)
                proc.kill()
                proc.communicate()      # (reaped, its pipes drained, before the timeout goes up)
                raise
            except BaseException:
                job.kill()
                proc.kill()
                raise
    finally:
        # (read after a kill too: the slowest gits, the ones that time out, are the ones that must count)
        cpu = job.cpu_s()
        job.close()
        if cpu is not None:
            sub = subcommand(args)
            with _LOCK:
                CALLS["cpu_s"][sub] = CALLS["cpu_s"].get(sub, 0.0) + cpu
    done = subprocess.CompletedProcess(args, proc.returncode, out, err)
    if check:
        done.check_returncode()
    return done


def snapshot(now: float | None = None) -> dict[str, Any]:
    """{since, counts, per_min, cpu_s}: per_min is the git processes started in the last 60 s (capped at RECENT_MAX);
    cpu_s, by subcommand, the CPU those processes and every process they started spent since the server started (_Job)."""
    t = time.time() if now is None else now
    with _LOCK:
        recent = [x for x in CALLS["recent"] if t - x <= 60.0]
        busiest = sorted(CALLS["by_root"].items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))[:ROOTS_SHOWN]
        return {"since": CALLS["since"], "counts": dict(CALLS["counts"]), "per_min": len(recent),
                "cpu_s": {k: round(v, 3) for k, v in CALLS["cpu_s"].items()},
                "by_root": [{"root": r, "counts": dict(c)} for r, c in busiest]}


def reset(now: float | None = None) -> None:
    """A fresh count (tests)."""
    with _LOCK:
        CALLS.update(since=time.time() if now is None else now, counts={}, recent=deque(maxlen=RECENT_MAX), cpu_s={},
                     by_root={})
