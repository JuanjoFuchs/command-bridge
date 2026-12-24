"""The full test suite, one file at a time in a few workers, that gives the machine back while somebody talks.

    python scripts/suite.py --out <folder> [tests/test_x.py ...] [--workers 4] [--limit 1200] [--python <python>]

With files named, only those run, one at a time unless --workers says more; a single one runs while somebody talks too.

A run interrupted by speech, by low memory or by --limit keeps what it finished: the same command, with the same --out on
the same commit, goes on with the rest. A file that was cut off runs again from its start. A commit or a changed file since
then starts over, since a result belongs to the code it ran on; one changed during the run stops it. --out is a folder
outside the repository, so the logs are never taken for changed code. Muted, with the conversation on, is not talking.

Prints one JSON object. `tests` counts passed, failed and skipped; `skipped_because` counts the reasons. A file where
nothing ran is never called passed: it is in `not_proven` with its reason, or in `other_system` when every test in it is
only for another one. The logs and reports stay in --out; what the tests wrote to their temporary folders is deleted, but
for a file that failed: `tmp_kept` says where that is. Exit 0: every file ran and none failed. 1: a file failed. 3: none
failed, some are not proven. 4: stopped early, run it again to go on.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOW_MEMORY_GB = 3.0
NO_TESTS = 5        # pytest's exit code for a file with nothing to run
OTHER_SYSTEM = {"win32": r"\bPOSIX\b|\bLinux\b|\bubuntu\b|\bmacOS\b|\bWindows has no\b",
                "darwin": r"\bWindows\b|\bLinux\b|\bubuntu\b"}.get(sys.platform, r"\bWindows\b|\bmacOS\b")
"""How a skip's reason says the test is for another system than this one. Any other reason is something missing here."""
CORPUS = "COMMAND_BRIDGE_VOICE_CORPUS"


def talking() -> bool:
    """Can the running server hear somebody? No server is nobody; a server too busy to answer counts as somebody, since
    this run may be what keeps it busy."""
    try:
        out = subprocess.run(["command-bridge", "status"], capture_output=True, text=True, timeout=20).stdout
        d = json.loads(out)
    except subprocess.TimeoutExpired:
        return True
    except (OSError, ValueError):
        return False
    return bool(d.get("channel_open") and not d.get("muted"))   # closed, no page or app sends any audio


def low_memory() -> bool:
    try:
        lines = Path("/proc/meminfo").read_text().splitlines()
    except OSError:
        return False
    free = next((int(line.split()[1]) for line in lines if line.startswith("MemAvailable")), None)
    return free is not None and free / 1048576 < LOW_MEMORY_GB


def code_id(root: Path) -> str:
    """What the results belong to: the commit, and what is changed or new beside it."""
    def git(*args: str) -> bytes:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True).stdout
    new = git("ls-files", "--others", "--exclude-standard").decode().split("\n")
    h = hashlib.sha256(git("rev-parse", "HEAD") + git("diff", "HEAD"))
    for name in filter(None, new):
        h.update(name.encode() + (root / name).read_bytes())
    return h.hexdigest()


def count(report: Path) -> dict:
    """One file's {passed, failed, skipped, reasons} from pytest's own XML report."""
    n: dict = {"passed": 0, "failed": 0, "skipped": 0, "reasons": Counter()}
    for case in ET.parse(report).getroot().iter("testcase"):
        skip = case.find("skipped")
        if case.find("failure") is not None or case.find("error") is not None:
            n["failed"] += 1
        elif skip is not None:
            n["skipped"] += 1
            why = skip.get("message") or ""
            if why == "collection skipped":     # (the whole file: its reason is the last item of the text)
                why = re.sub(r"""^.*?, \d+, ['"](?:Skipped: )?|['"]\)$""", "", (skip.text or "").strip(), flags=re.S)
            n["reasons"][why or "no reason given"] += 1
        else:
            n["passed"] += 1
    return n


def summary(done: dict[str, int], counts: dict[str, dict]) -> dict:
    """What the finished files prove. PURE."""
    failed = sorted(f for f, code in done.items() if code not in (0, NO_TESTS) or counts[f]["failed"])
    unproven, elsewhere, because = {}, {}, Counter()
    for f in sorted(done):
        n = counts[f]
        because.update(n["reasons"])
        if n["passed"] or f in failed:
            continue
        reasons = list(n["reasons"]) or ["nothing says a test ran in it"]
        other = all(re.search(OTHER_SYSTEM, r) and CORPUS not in r for r in reasons)
        (elsewhere if other else unproven)[f] = "; ".join(reasons)
    return {"tests": {k: sum(counts[f][k] for f in done) for k in ("passed", "failed", "skipped")}, "failed": failed,
            "not_proven": unproven, "other_system": elsewhere, "skipped_because": dict(because.most_common())}


def stop(p: subprocess.Popen) -> None:
    """The file's test process and everything it started."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            return
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            continue


def run(files: list[str], done: dict[str, int], *, workers: int, start, save, why_stop, same_code=lambda: True,
        poll_s: float = 0.2, check_s: float = 3.0) -> str | None:
    """Run each file not in `done`; returns why it stopped, or None when every file ran. A result is kept only while
    `same_code` holds."""
    todo = [f for f in files if f not in done]
    live: dict[str, subprocess.Popen] = {}
    checked = float("-inf")
    try:
        while todo or live:
            if time.monotonic() - checked >= check_s:
                checked = time.monotonic()
                why = why_stop()
                if why:
                    return why
            while todo and len(live) < workers:
                name = todo.pop(0)
                live[name] = start(name)
            for name, p in list(live.items()):
                if p.poll() is not None:
                    if not same_code():
                        return "the code changed"
                    done[name] = p.returncode
                    del live[name]
                    save(done)
            time.sleep(poll_s)
        return None
    finally:
        for p in live.values():
            stop(p)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("files", nargs="*", help="test files, from the repository's folder; none: all of them")
    ap.add_argument("--workers", type=int, help="files at once (default 4, or 1 with files named)")
    ap.add_argument("--limit", type=float, default=1200, help="seconds before it stops, to be gone on with later")
    ap.add_argument("--python", default=sys.executable)
    a = ap.parse_args()
    if a.out.resolve().is_relative_to(ROOT):
        ap.error("--out must be outside the repository")
    a.out.mkdir(parents=True, exist_ok=True)
    state, code = a.out / "state.json", code_id(ROOT)
    old = json.loads(state.read_text()) if state.exists() else {}
    files = sorted((str(p.relative_to(ROOT)) for p in (ROOT / "tests").rglob("test_*.py")),
                   key=lambda f: -(ROOT / f).stat().st_size)
    if a.files:
        named = [os.path.normpath(f) for f in a.files]
        unknown = [f for f in named if f not in files]
        if unknown:
            ap.error(f"not a test file of this repository: {', '.join(unknown)}")
        files = list(dict.fromkeys(named))

    def report(name: str) -> Path:
        return a.out / f"{name.replace('/', '_').removesuffix('.py')}.xml"

    # A result with no report (a crash, or a run by an older script) can't say what ran, so that file runs again.
    kept = {f: c for f, c in (old.get("done", {}) if old.get("code") == code else {}).items() if report(f).exists()}
    before = sum(f in kept for f in files)
    done = dict(kept)
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMMAND_BRIDGE_")}
    env["PYTHONPATH"] = str(ROOT)

    def start(name: str) -> subprocess.Popen:
        slug = report(name).stem
        report(name).unlink(missing_ok=True)
        with open(a.out / f"{slug}.log", "w") as log:
            return subprocess.Popen(["nice", "-n", "10", a.python, "-m", "pytest", "-p", "no:cacheprovider",
                                     f"--junitxml={report(name)}", f"--basetemp={a.out / 'tmp' / slug}", name], cwd=ROOT, env=env, stdout=log,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)

    def save(d: dict[str, int]) -> None:
        tmp = state.with_suffix(".tmp")
        tmp.write_text(json.dumps({"code": code, "done": d}))
        tmp.replace(state)
        clear(d)

    def tmp_of(name: str) -> Path:
        return a.out / "tmp" / report(name).stem

    def clear(d: dict[str, int]) -> None:
        """Delete what the green files' tests left in their own temporary folders: about 180 MB a full run, and /tmp can
        be held in memory. A file that failed keeps its folder, to be looked at."""
        for f, code_ in d.items():
            if code_ in (0, NO_TESTS):
                shutil.rmtree(tmp_of(f), ignore_errors=True)

    (a.out / "tmp").mkdir(exist_ok=True)
    t0 = time.monotonic()

    def why_stop() -> str | None:
        return ("somebody is talking" if len(files) > 1 and talking() else "memory is low" if low_memory()
                else "the time limit" if time.monotonic() - t0 > a.limit else None)

    why = run(files, done, workers=a.workers or (1 if a.files else 4), start=start, save=save, why_stop=why_stop,
              same_code=lambda: code_id(ROOT) == code)
    ours = {f: done[f] for f in files if f in done}
    clear(done)
    for f in set(files) - set(done):                     # cut off: it runs again from its start, with a new folder
        shutil.rmtree(tmp_of(f), ignore_errors=True)
    tmp_kept = [str(tmp_of(f)) for f in ours if tmp_of(f).exists()]
    if not any((a.out / "tmp").iterdir()):
        (a.out / "tmp").rmdir()
    none = {"passed": 0, "failed": 0, "skipped": 0, "reasons": {}}
    got = summary(ours, {f: count(report(f)) if report(f).exists() else none for f in ours})
    print(json.dumps({"stopped": why, "files": len(files), "ran_before": before, "ran": len(ours), **got,
                      "seconds": round(time.monotonic() - t0), "logs": str(a.out),
                      **({"tmp_kept": tmp_kept} if tmp_kept else {})}, indent=1))
    return 4 if why else 1 if got["failed"] else 3 if got["not_proven"] else 0


if __name__ == "__main__":
    # A plain kill ends the way Ctrl-C does, so the test processes, each in a session of its own, are stopped too.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    sys.exit(main())
