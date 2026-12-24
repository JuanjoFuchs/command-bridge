"""Run a plant list against a pytest or vitest run: break the code one way at a time, see which tests fail, put the
file back.

Usage: python scripts/plants.py <plants.json> [--root <checkout>] [--timeout S] [--start N] -- <pytest command ...>
       python scripts/plants.py <plants.json> --root <a TNI checkout> -- npx vitest run <tests ...>
       python scripts/plants.py <plants.json> --root <checkout> --exit-code --fail-pattern "<regex>"
           [--setup "<build>" --built <file> ...] -- <any command>   (e.g. TNI: --setup "npm run build" --built
           web/app.js --fail-pattern "^FAIL" -- python scripts/pause_check.py; verdicts green, red, setup_failed,
           failed_unmatched, build_unchanged, timeout; with a setup, it runs once more after the last restore and the
           summary's `rebuilt` must match the base's build for a pass)

A plant may carry `"also": [{"find", "replace"}, ...]`: more edits to the same file, applied in order, each found once.

Each run's verdict goes to stderr as one JSON line the moment it lands ({"progress": "base" | <plant name>, ...}); the
full summary is stdout at the end. So a run stopped for a hold keeps what it has, and `--start N` picks it back up.

<plants.json> is the list the builders and mizar trade (regulus's _plants format): each entry {"name", "file", "find",
"replace"}, `file` relative to --root (default: the current directory); "\n" in find/replace means the file's own line
ends (a Windows checkout is CRLF). The command must be a pytest run (`python -m pytest ...` or `pytest ...`) or a
vitest run (`npx vitest run ...`): the runner adds `--junitxml` (pytest) or `--reporter=junit --outputFile` (vitest)
and reads the verdict from that report, never from the exit code. vitest reports a test file that never loaded as a
failure on a case named after the file: that reads `collection_error`, never red.

FIRST A BASE RUN, UNPLANTED: it must pass, with at least one test that RAN and passed, or nothing is planted
(`base_not_green`). A red, an exit 4 or 5, a timeout or an all-skipped run there would make every plant's verdict
meaningless (the verdict on bcc4fd9; and her all-skipped gap, the same day).

Then each plant ALONE: `find` must occur exactly once (else `not_applied`, never a guess); it is applied, the tests
run, and the file's ORIGINAL BYTES are written back in a `finally`, so it is safe on an uncommitted tree. Verdicts:
  red              one or more tests FAILED (named in `failed`): the plant was caught
  green            every test that ran passed, and at least one ran: the plant was not caught
  all_skipped      every test was skipped (or xfailed): nothing ran, so this says nothing either way
  collection_error the run could not collect (a syntax break, an import error): a broken file, not a caught fault
  test_error       tests errored in setup or teardown and none failed
  no_tests         pytest exit 5, nothing selected
  usage_error      pytest exit 4, a bad flag
  timeout          the run passed --timeout seconds
  no_report        anything else that left no report (exit code given)

Exit 0 when the base was green and every plant in the list applied and went red; 1 otherwise, including a partial run
from --start N > 1 even when all it ran went red (its summary says `partial` and lists `skipped`); 2 on bad input.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from typing import Any

_EXIT_VERDICT = {4: "usage_error", 5: "no_tests"}

_JOB = None   # the Windows job this runner and every process it starts belong to (kept open for its whole life)


def _end_tree_with_this_process() -> None:
    """ON WINDOWS, EVERY PROCESS THIS RUNNER STARTS ENDS WHEN IT DOES, however it ends. A runner stopped from outside (a
    hold, a harness stop) is ended with no chance to run a `finally`, and its test run lived on: from a venv the
    command is a launcher whose real interpreter keeps running pytest, asleep in a planted import, for as long as the
    plant makes it. A job object marked kill-on-close holds this process; its children join it as they start, and when
    the last handle closes (this process ending, by any means) Windows ends them all. Elsewhere nothing changes."""
    global _JOB
    if os.name != "nt" or _JOB is not None:
        return
    win = _run_job()
    if not win:
        return
    kernel32, wintypes, job = win
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    if kernel32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(kernel32.GetCurrentProcess())):
        _JOB = job
    else:
        kernel32.CloseHandle(wintypes.HANDLE(job))           # (nothing to hold: the runner goes on as before)


def _run_job():
    """A Windows job object marked kill-on-close for one run, or None (elsewhere, or when it can't be made)."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes",
                                                   "OtherBytes")]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info)):
        kernel32.CloseHandle(wintypes.HANDLE(job))
        return None
    return kernel32, wintypes, job


def _run_tree(args, *, cwd: str, timeout: float, shell: bool = False) -> subprocess.CompletedProcess:
    """ONE RUN, AND EVERYTHING IT STARTED ENDS WITH IT: a timeout, or the run ending with programs it started still up,
    stops them all, not only the process this runner started. `subprocess.run`'s timeout kills the direct child alone, so
    a check's own program under it (a model check's Java, a server a test started) lived on holding its threads, and a
    grandchild holding the output pipe kept the read waiting. On Windows the run is a job object of its own, marked
    kill-on-close and nested in the runner's; elsewhere a process group of its own. Raises subprocess.TimeoutExpired, as
    `subprocess.run` does, once the whole tree is gone."""
    import signal
    win = _run_job()
    # (its output to files, never pipes: a program the run started inherits a pipe and holds it open after the run ends,
    # so a read of the pipe would wait as long as that program lives)
    out_f = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    err_f = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    # (on Windows it starts suspended and runs only once it is in the job: started running, a program it starts in its
    # first milliseconds, before it joins, would be outside the job and outlive the run. Popen keeps no thread handle to
    # resume, so the whole process is resumed through its process handle)
    proc = subprocess.Popen(args, cwd=cwd, shell=shell, stdout=out_f, stderr=err_f, start_new_session=os.name != "nt",
                            creationflags=0x00000004 if win else 0)                 # CREATE_SUSPENDED
    if win:
        import ctypes
        kernel32, wintypes, job = win
        h = wintypes.HANDLE(int(proc._handle))  # type: ignore[attr-defined]  # (Windows only: Popen's process handle)
        kernel32.AssignProcessToJobObject(wintypes.HANDLE(job), h)
        ctypes.WinDLL("ntdll").NtResumeProcess(h)

    def end_tree() -> None:
        if win:
            kernel32, wintypes, job = win
            kernel32.TerminateJobObject(wintypes.HANDLE(job), 1)
        elif sys.platform != "win32":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    def read(f) -> str:
        f.seek(0)
        return f.read()

    try:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            end_tree()
            proc.kill()
            proc.wait()
            raise subprocess.TimeoutExpired(args, timeout) from None
        end_tree()                    # (what the run left running when it ended goes with it too)
        return subprocess.CompletedProcess(args, proc.returncode, read(out_f), read(err_f))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if win:
            kernel32, wintypes, job = win
            kernel32.CloseHandle(wintypes.HANDLE(job))
        out_f.close()
        err_f.close()


def _report(path: str) -> dict[str, Any] | None:
    """Tests, failures, errors and skips from a JUnit report: {tests, failed: [ids], errored: [ids], skipped: n,
    passed: n, collection: bool}. `passed` is what actually ran and passed: a skipped case (and an xfail, which pytest
    writes as skipped) is no evidence the code works."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    failed, errored, tests, skipped, collection = [], [], 0, 0, False
    for case in root.iter("testcase"):
        tests += 1
        cid = f"{case.get('classname', '')}::{case.get('name', '')}"
        err = case.find("error")
        if case.find("failure") is not None and case.get("name") and case.get("name") == case.get("classname"):
            # vitest writes a test FILE that never loaded (a missing module, a parse error) as a <failure> on a case
            # named after the file itself (probed): a broken file, not a caught fault, like pytest's
            # collection error. A real test case is never named its own file.
            collection = True
            errored.append(cid)
        elif case.find("failure") is not None:
            failed.append(cid)
        elif err is not None:
            # pytest writes a collection error as an <error> on a case with no name of a test in it
            if "collect" in (err.get("message") or "").lower() or not case.get("name"):
                collection = True
            errored.append(cid)
        elif case.find("skipped") is not None:
            skipped += 1
    for suite in root.iter("testsuite"):
        if int(suite.get("errors", "0") or 0) and not tests:
            collection = True
    return {"tests": tests, "failed": failed, "errored": errored, "skipped": skipped,
            "passed": tests - len(failed) - len(errored) - skipped, "collection": collection}


def runner_of(command: list[str]) -> str | None:
    """"pytest" or "vitest", from the first words of the command (`python -m pytest ...`, `npx vitest run ...`), or
    None for anything else."""
    head = [os.path.basename(part).lower() for part in command[:4]]
    if any("pytest" in part for part in head[:3]):
        return "pytest"
    if any(part in ("vitest", "vitest.cmd", "vitest.mjs") for part in head):
        return "vitest"
    return None


def report_args(runner: str, xml: str) -> list[str]:
    """The flags that make the runner write its JUnit report to `xml`."""
    return [f"--junitxml={xml}"] if runner == "pytest" else ["--reporter=junit", f"--outputFile={xml}"]


def run_tests(command: list[str], root: str, timeout: float) -> dict[str, Any]:
    """One pytest or vitest run with a JUnit report: {verdict, exit, tests, failed, errored, tail}. TNI's tests are
    vitest; their plants went by hand, undone by hand (procyon, permission-split and run-bands)."""
    runner = runner_of(command) or "pytest"
    fd, xml = tempfile.mkstemp(suffix=".xml", prefix="plants-")
    os.close(fd)
    os.remove(xml)                     # the runner writes it; a stale file must never read as this run's report
    try:
        try:
            # (shell on Windows for vitest: `npx` is a .cmd there, which CreateProcess won't start by itself)
            proc = _run_tree([*command, *report_args(runner, xml)], cwd=root, timeout=timeout,
                             shell=runner == "vitest" and sys.platform == "win32")
        except subprocess.TimeoutExpired:
            return {"verdict": "timeout", "exit": None, "tests": 0, "failed": [], "errored": [], "tail": []}
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-3:]
        out: dict[str, Any] = {"exit": proc.returncode, "tail": tail, "tests": 0, "failed": [], "errored": []}
        if runner == "pytest" and proc.returncode in _EXIT_VERDICT:
            return {**out, "verdict": _EXIT_VERDICT[proc.returncode]}
        rep = _report(xml)
        if rep is None:
            return {**out, "verdict": "collection_error" if runner == "pytest" and proc.returncode == 2
                    else "no_report"}
        out.update(tests=rep["tests"], failed=rep["failed"], errored=rep["errored"], skipped=rep["skipped"],
                   passed=rep["passed"])
        if rep["collection"] or (runner == "pytest" and proc.returncode == 2 and not rep["failed"]):
            verdict = "collection_error"
        elif rep["failed"]:
            verdict = "red"
        elif rep["errored"]:
            verdict = "test_error"
        elif rep["tests"] == 0:
            verdict = "no_tests"
        elif rep["passed"] < 1:
            # Everything skipped: pytest exits 0, and this used to read green, so an all-skipped BASE let every plant
            # look caught or not on no evidence at all (mizar). Green needs a test that ran and passed.
            verdict = "all_skipped"
        else:
            verdict = "green"
        return {**out, "verdict": verdict}
    finally:
        if os.path.exists(xml):
            os.remove(xml)


def built_digest(root: str, built: list[str]) -> str:
    """One sha256 over the files the setup builds (`--built`), in the order named; a missing file counts as missing."""
    import hashlib
    h = hashlib.sha256()
    for rel in built:
        h.update(rel.encode("utf-8") + b"\0")
        try:
            with open(os.path.join(root, rel), "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(b"<missing>")
        h.update(b"\0")
    return h.hexdigest()


def run_setup(setup: str, root: str, timeout: float, built: list[str]) -> dict[str, Any]:
    """The setup line (a build) once: {ok, exit, tail, seconds, digest}; `digest` is the built files' (built_digest)."""
    import time
    t0 = time.monotonic()
    try:
        s = _run_tree(setup, cwd=root, shell=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit": None, "tail": [], "seconds": timeout, "digest": None, "timeout": True}
    return {"ok": s.returncode == 0, "exit": s.returncode, "seconds": time.monotonic() - t0,
            "tail": ((s.stdout or "") + (s.stderr or "")).strip().splitlines()[-3:],
            "digest": built_digest(root, built) if s.returncode == 0 else None}


def run_exit_code(command: list[str], root: str, timeout: float, fail_pattern: str, setup: str | None = None,
                  built: list[str] | None = None) -> dict[str, Any]:
    """Any command as the check, for what isn't pytest or vitest (a browser check such as TNI's pause_check.py): its
    exit code is the verdict, 0 green, anything else red. `setup` (a shell line, a build) runs first, every run, since
    a plant in a built page means nothing until it is built; a setup that fails is `setup_failed`, never red, because a
    plant that breaks the build is a broken file, not a caught fault (collection_error's twin). The setup and the check
    share the one `timeout`. `fail_pattern` names the check's own failure lines, and is required: a nonzero exit with
    none of them is `failed_unmatched` (the check crashed), and a red lists the lines it matched in `failed`. With a
    setup, `digest` is what it built (`built`), so run() can tell a plant the build never took from one it did."""
    import re
    import time
    out: dict[str, Any] = {"exit": None, "tail": [], "tests": 0, "failed": [], "errored": []}
    t0 = time.monotonic()
    if setup:
        s = run_setup(setup, root, timeout, built or [])
        if s.get("timeout"):
            return {**out, "verdict": "timeout"}
        if not s["ok"]:
            return {**out, "exit": s["exit"], "tail": s["tail"], "verdict": "setup_failed"}
        out["digest"] = s["digest"]
    left = timeout - (time.monotonic() - t0)
    if left <= 0:
        return {**out, "verdict": "timeout"}
    try:
        proc = _run_tree(command, cwd=root, timeout=left)
    except subprocess.TimeoutExpired:
        return {**out, "verdict": "timeout"}
    lines = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    out.update(exit=proc.returncode, tail=lines[-3:], tests=1)
    if proc.returncode == 0:
        return {**out, "passed": 1, "verdict": "green"}
    matched = [ln for ln in lines if re.search(fail_pattern, ln)]
    if not matched:
        return {**out, "passed": 0, "verdict": "failed_unmatched"}
    return {**out, "passed": 0, "failed": matched, "verdict": "red"}


def drop_bytecode(path: str) -> list[str]:
    """Delete every cached .pyc of the source file at `path`; the ones it deleted.

    Python trusts a .pyc while its source keeps the same whole-second mtime and the same size, so a same-size plant
    written in the second the base run compiled ran the BASE's bytecode and read green (Claude cloud VM; any
    machine can hit it), and a restore can likewise run the plant's. So each planted file loses its bytecode before
    its run and again after the restore. Every cache of it goes: each interpreter's, and pytest's rewritten copy of a
    test file (`<stem>.cpython-311-pytest-9.1.1.pyc`), all beside the one importlib names, which follows
    PYTHONPYCACHEPREFIX when it is set. Only this file recompiles, not every import (the pre-read)."""
    import glob
    import importlib.util
    folder = os.path.dirname(importlib.util.cache_from_source(os.path.abspath(path)))
    stem = os.path.splitext(os.path.basename(path))[0]
    gone = []
    for pyc in glob.glob(os.path.join(glob.escape(folder), glob.escape(stem) + ".*.pyc")):
        try:
            os.remove(pyc)
            gone.append(pyc)
        except OSError:
            pass
    return gone


def _line_ends(text: str, s: str) -> str:
    return s.replace("\r\n", "\n").replace("\n", "\r\n") if "\r\n" in text else s


SIDECAR = ".plants-orig"
"""Each planted file's original bytes sit beside it under this suffix while its plant runs. A run killed mid-plant never
reaches its `finally` (a stopped self-plant run left scripts/plants.py planted), so the next run restores every
sidecar it finds before anything else."""


def recover(plants: list[dict[str, Any]], root: str) -> list[str]:
    """Put back any file a killed run left planted, from its sidecar; the files it restored."""
    done = []
    for rel in sorted({str(p.get("file") or "") for p in plants if p.get("file")}):
        side = os.path.join(root, rel) + SIDECAR
        if os.path.exists(side):
            with open(side, "rb") as f:
                original = f.read()
            with open(os.path.join(root, rel), "wb") as f:
                f.write(original)
            drop_bytecode(os.path.join(root, rel))  # the killed run may have compiled the plant
            os.remove(side)
            done.append(rel)
    return done


def _progress(what: str, res: dict[str, Any]) -> None:
    """One line on stderr per run as it lands, so a run stopped for a hold keeps the verdicts it has
    (the summary prints only at the end, and a stop at plant 4 lost the base and plants 1 to 3)."""
    print(json.dumps({"progress": what, "verdict": res.get("verdict"), "tests": res.get("tests"),
                      "failed": len(res.get("failed") or [])}), file=sys.stderr, flush=True)


def run(plants: list[dict[str, Any]], root: str, command: list[str], timeout: float = 600.0,
        start: int = 1, report=_progress, check=run_tests, finish=None) -> dict[str, Any]:
    """`check(command, root, timeout)` is one run's verdict: the pytest or vitest report (`run_tests`), or a command's
    exit code (`run_exit_code`, with its setup and failure pattern bound). A check that reports a build `digest` makes a
    plant whose build equals the base's `build_unchanged`, never green: the setup built nothing of it. `finish()` runs
    once after the last restore (the setup again, so the built files are the restored source's), as `rebuilt`.
    `start` (1-based) skips the plants before it, to pick a stopped run back up; the base always runs first.
    A run from start > 1 is PARTIAL: `partial` and `skipped` say so, and `all_red` covers only the plants it ran, so
    `full_pass` (what the exit code reads) is never true for it (the pre-read of d9fb330)."""
    if not 1 <= start <= max(len(plants), 1):
        # 0 would slice plants[-1:] and run only the LAST plant (mizar, same pre-read): never guess, refuse.
        raise ValueError(f"start {start} is outside 1..{len(plants)}")
    # EVERY PLANT'S FILE LIES UNDER --root, or nothing runs (procyon: a list naming absolute paths into
    # another agent's worktree was run against a copy, so the runner planted THAT worktree while the copy's tests ran,
    # and every plant read green). An absolute path, or a `..`, that leaves the root is refused before the base run.
    top = os.path.realpath(root)

    def inside(rel: str) -> bool:
        try:
            return os.path.commonpath([top, os.path.realpath(os.path.join(root, rel))]) == top
        except ValueError:                  # another drive on Windows: not under the root either
            return False
    outside = [str(p.get("file") or "") for p in plants if not inside(str(p.get("file") or ""))]
    if outside:
        raise ValueError(f"plant file(s) outside --root {root}: {', '.join(sorted(set(outside)))}; name each file "
                         f"relative to the checkout the tests run in")
    recovered = recover(plants, root)
    base = check(command, root, timeout)
    report("base", base)
    if base["verdict"] != "green" or base["tests"] < 1:
        return {"base": base, "plants": [], "all_red": False, "refused": "base_not_green", "recovered": recovered,
                "start": start, "partial": start > 1, "skipped": [], "full_pass": False}
    out = []
    for p in plants[start - 1:]:
        name, rel = str(p.get("name") or "?"), str(p.get("file") or "")
        path = os.path.join(root, rel)
        row: dict[str, Any] = {"name": name, "file": rel}
        try:
            with open(path, "rb") as f:
                original = f.read()
        except OSError as exc:
            out.append({**row, "verdict": "not_applied", "why": f"cannot read: {exc}"})
            report(name, out[-1])
            continue
        text = original.decode("utf-8")
        # (one fault can take two edits in one file, a declaration moved: `also` lists the rest, each applied to the
        # text the one before it left, and each must occur exactly once there too)
        planted, why = text, None
        edits: list[dict[str, Any]] = [p, *(p.get("also") or [])]
        for i, edit in enumerate(edits):
            find = _line_ends(text, str(edit.get("find") or ""))
            replace = _line_ends(text, str(edit.get("replace") or ""))
            n = planted.count(find) if find else 0
            if n != 1:
                why = f"find occurs {n} times, not once" + (f" (also[{i - 1}])" if i else "")
                break
            planted = planted.replace(find, replace, 1)
        if why:
            out.append({**row, "verdict": "not_applied", "why": why})
            report(name, out[-1])
            continue
        with open(path + SIDECAR, "wb") as f:      # first, so a kill from here on leaves a way back
            f.write(original)
        try:
            with open(path, "wb") as f:
                f.write(planted.encode("utf-8"))
            drop_bytecode(path)                    # the base's bytecode must never run in the plant's place
            res = check(command, root, timeout)
        finally:
            with open(path, "wb") as f:
                f.write(original)
            drop_bytecode(path)                    # nor the plant's in the original's, on the next run
            os.remove(path + SIDECAR)
        if res.get("digest") and res["digest"] == base.get("digest"):
            res = {**res, "verdict": "build_unchanged", "why": "the setup built the same files as for the base"}
        out.append({**row, **res})
        report(name, res)
    all_red = bool(out) and all(r["verdict"] == "red" for r in out)
    skipped = [str(p.get("name") or "?") for p in plants[:start - 1]]
    result = {"base": base, "plants": out, "all_red": all_red, "recovered": recovered, "start": start,
              "partial": bool(skipped), "skipped": skipped, "full_pass": all_red and not skipped}
    if finish is not None:
        # (the last plant's build would otherwise stay in the built files: built again from the restored source, and
        # it must match the base's build, or the run is no pass)
        rebuilt = finish()
        rebuilt["matches_base"] = bool(rebuilt.get("ok")) and rebuilt.get("digest") == base.get("digest")
        result["rebuilt"] = rebuilt
        result["full_pass"] = result["full_pass"] and rebuilt["matches_base"]
    return result


def main(argv: list[str] | None = None) -> int:
    if argv is None:                       # (the command line only: a test calling main() in-process keeps its own job)
        _end_tree_with_this_process()
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in argv:
        print(json.dumps({"error": "no command", "code": "no_command",
                          "remedy": "python scripts/plants.py <plants.json> -- python -m pytest <tests>"}))
        return 2
    cut = argv.index("--")
    command = argv[cut + 1:]
    ap = argparse.ArgumentParser()
    ap.add_argument("plants")
    ap.add_argument("--root", default=".")
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--start", type=int, default=1, help="1-based plant to start at (picks a stopped run back up)")
    ap.add_argument("--exit-code", action="store_true",
                    help="any command: its exit code is the verdict (0 green, else red); for checks that aren't pytest "
                         "or vitest")
    ap.add_argument("--setup", help="with --exit-code: a shell line run before every run (a build); failing is "
                                    "setup_failed, never red")
    ap.add_argument("--fail-pattern", help="with --exit-code, required: a regex for the check's own failure lines; a "
                                           "nonzero exit with none is failed_unmatched (a crash), never red")
    ap.add_argument("--built", action="append", default=[],
                    help="with --setup, required, repeatable: a file the setup builds (relative to --root); a plant "
                         "whose built files equal the base's is build_unchanged, never green")
    a = ap.parse_args(argv[:cut])
    if (a.setup or a.fail_pattern or a.built) and not a.exit_code:
        print(json.dumps({"error": "--setup, --fail-pattern and --built go with --exit-code", "code": "needs_exit_code",
                          "remedy": "add --exit-code"}))
        return 2
    if a.exit_code and not a.fail_pattern:
        # (without the check's own failure lines, any crash, a missing browser or a bad import, reads as a caught plant)
        print(json.dumps({"error": "--exit-code needs --fail-pattern", "code": "needs_fail_pattern",
                          "remedy": "--fail-pattern \"^FAIL\" (the line the check prints for a failed case)"}))
        return 2
    if bool(a.setup) != bool(a.built):
        # (a setup that builds nothing of the plant would read the base's build as the plant's: name what it builds)
        print(json.dumps({"error": "--setup and --built go together", "code": "needs_built",
                          "remedy": "--setup \"npm run build\" --built web/app.js"}))
        return 2
    if runner_of(command) is None and not a.exit_code:
        # (a pytest or vitest run reads its own report; anything else only by its exit code, which must be asked for:
        # a command that exits nonzero for any reason would otherwise read as a caught plant)
        print(json.dumps({"error": "the command must be a pytest or vitest run", "code": "not_pytest",
                          "remedy": "python scripts/plants.py <plants.json> -- python -m pytest <tests>, "
                                    "or -- npx vitest run <tests>, or --exit-code [--setup <build>] "
                                    "[--fail-pattern <regex>] -- <any command>"}))
        return 2
    with open(a.plants, encoding="utf-8") as f:
        plants = json.load(f)
    if not 1 <= a.start <= max(len(plants), 1):
        print(json.dumps({"error": f"--start {a.start} is outside the {len(plants)} plants", "code": "bad_start",
                          "remedy": f"--start 1..{len(plants)}"}))
        return 2
    def by_exit_code(command: list[str], root: str, timeout: float) -> dict[str, Any]:
        return run_exit_code(command, root, timeout, a.fail_pattern, setup=a.setup, built=a.built)
    result = run(plants, a.root, command, a.timeout, start=a.start,
                 check=by_exit_code if a.exit_code else run_tests,
                 finish=(lambda: run_setup(a.setup, a.root, a.timeout, a.built)) if a.setup else None)
    print(json.dumps(result, indent=1))
    return 0 if result["full_pass"] else 1   # a partial run (--start > 1) is never a pass, even all red


if __name__ == "__main__":
    sys.exit(main())
