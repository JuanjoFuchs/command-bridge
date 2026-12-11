"""How long a graceful stop takes on Linux with his page open, base vs branch (mizar's away runbook, step 5).

On Linux and macOS aiohttp's graceful shutdown waits on any handler still running, and can wait TWICE: in aiohttp
3.14.5 (`web_protocol.RequestHandler.shutdown`) each open connection gets up to `shutdown_timeout` (60 s under
`run_app`) for its handler to finish, then its handler is cancelled and gets up to `shutdown_timeout` again. The
connections are waited on together, so a handler that outlives its cancel holds the stop about 120 s. That fits the
base's 123.4 s (3432473), though which wait it was is read off the code, not measured; the run now
prints when each stream ended (`ws_end_s`, `ev_end_s`, seconds after the stop began), which says it next time. His
page holds two open: the voice socket (`/ws`) and the canvas stream (`/events`). The sockclose stack (cbf190e,
3d807ca, 7caca5b; merged in 61ea433) closes the sockets (`/ws` with 1001, GOING_AWAY) and ends the streams on
shutdown, so a stop with his page open returns in seconds instead of minutes. Windows never showed it, so this runs
under WSL.

For each commit: export it inside WSL (`git archive`, from the repo through /mnt), make a venv with the core
dependencies on the given python, then serve it on a spare port with a scratch COMMAND_BRIDGE_DIR and
COMMAND_BRIDGE_HOME. The voice is set to none, so a core-only install never refuses for a voice it can't have. A
stand-in page holds `/ws` and `/events` open (an aiohttp client, the same two handlers a browser holds, with no browser
in WSL). The stop starts only once the stand-in says it holds both. Then `command-bridge stop`, timing until the
server's own pid exits (not only its port). The stand-in prints when each stream ended and `/ws`'s close code, so a
PASS needs both still open when the stop began and the branch's `/ws` closed with 1001: a branch that dropped an idle
socket early for some other reason would also stop fast, and that is not the fix. Prints one JSON object: seconds
per commit and a verdict.

    python scripts/wsl_stop_timing.py --base 3432473 --branch 61ea433 [--python python3.10] [--port 8799] [--ci-floor]

`--ci-floor` also runs the CI floor tests on that python, in the branch's export (the release CI's Python 3.10 run).
HEAVY: two servers, one after the other, and venv installs. An away slot only. Never 8765. Everything lives in
/tmp/cb-stop-<commit> inside WSL; nothing on the Windows side is written.
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys

REPO_WSL = "/mnt/c/src/command-bridge"
TOKEN = "probe"
STOP_CAP_S = 150
"""Past aiohttp's two 60 s waits (about 120 s) with room to spare: a stop past it is reported, never waited out."""
FAST_S = 10.0
"""The branch's stop counts as fast under this; the base's should take one or two shutdown timeouts (60-120 s)."""
HOLD_WAIT_S = 10
"""How long the stand-in gets to say HOLDING before the run gives up, rather than start the stop while it connects."""
GOING_AWAY = 1001
"""The close code `_close_sockets_on_shutdown` sends on `/ws`: the branch's fast stop is the fix only with this."""
CI_FLOOR = ["tests/test_canvas_never_waits_on_a_cdn.py", "tests/test_remedies_are_real.py",
            "tests/test_declared_deps.py"]

HOLDER = r'''
import asyncio, sys, time
import aiohttp
async def main(port, token):
    base = f"http://127.0.0.1:{port}"
    async with aiohttp.ClientSession() as s:
        ws = await s.ws_connect(f"{base}/ws?token={token}")
        ev = await s.get(f"{base}/events?token={token}", timeout=aiohttp.ClientTimeout(total=None))
        print("HOLDING", ev.status, flush=True)
        async def drain_ws():
            try:
                async for _ in ws:
                    pass
            finally:
                print(f"WS_END={time.time():.3f} CODE={ws.close_code}", flush=True)
        async def drain_ev():
            try:
                async for _ in ev.content:
                    pass
            finally:
                print(f"EV_END={time.time():.3f}", flush=True)
        await asyncio.gather(drain_ws(), drain_ev(), return_exceptions=True)
asyncio.run(main(int(sys.argv[1]), sys.argv[2]))
'''


# --- pure: built and read here, tested without WSL (tests/test_wsl_stop_timing.py) ----------------------------------

def commit_ok(c: str) -> bool:
    """A commit-ish safe to put in a shell line: hex, a branch or tag name, nothing a shell reads."""
    return bool(re.fullmatch(r"[A-Za-z0-9._/-]{1,80}", c)) and ".." not in c


def bash_for(commit: str, python: str, port: int, ci_floor: bool = False) -> str:
    """The WSL bash script for one commit. Prints STOP_SECONDS=<s> (or STOP_TIMEOUT), and CI_FLOOR_EXIT=<n>."""
    if not commit_ok(commit) or port == 8765:
        raise ValueError(f"refusing commit {commit!r} / port {port}")
    d = f"/tmp/cb-stop-{commit.replace('/', '_')}"
    q = shlex.quote
    floor = (f"\n.venv/bin/pip -q install -e '.[dev]' >/dev/null && .venv/bin/python -m pytest -q -p no:cacheprovider "
             f"{' '.join(CI_FLOOR)} > ci_floor.txt 2>&1; echo CI_FLOOR_EXIT=$?") if ci_floor else ""
    return f"""set -u
D={q(d)}; rm -rf "$D"; mkdir -p "$D"
git -C {q(REPO_WSL)} archive {q(commit)} | tar -x -C "$D" || {{ echo EXPORT_FAILED; exit 2; }}
cd "$D"
{q(python)} -m venv .venv && .venv/bin/pip -q install -e . >/dev/null || {{ echo VENV_FAILED; exit 2; }}
echo AIOHTTP=$(.venv/bin/python -c 'import aiohttp; print(aiohttp.__version__)')
cat > holder.py <<'PYEOF'
{HOLDER.strip()}
PYEOF
export COMMAND_BRIDGE_DIR="$D/sessions" COMMAND_BRIDGE_HOME="$D/home" COMMAND_BRIDGE_TTS=none
.venv/bin/python -m command_bridge serve --port {port} --token {TOKEN} --no-wake-gate > serve.log 2>&1 &
SPID=$!
for i in $(seq 1 120); do curl -sf "http://127.0.0.1:{port}/health" >/dev/null && break; sleep 1; done
.venv/bin/python holder.py {port} {TOKEN} > holder.log 2>&1 &
HPID=$!
for i in $(seq 1 {HOLD_WAIT_S * 5}); do grep -q HOLDING holder.log && break; sleep 0.2; done
grep -q HOLDING holder.log || {{ echo HOLD_TIMEOUT; echo HELD=0; kill $HPID 2>/dev/null; kill -9 $SPID; exit 3; }}
T0=$(date +%s.%N)
echo T0=$T0
.venv/bin/python -m command_bridge stop > stop.json 2>&1
while kill -0 $SPID 2>/dev/null; do
  sleep 0.2
  if awk "BEGIN{{exit !($(date +%s.%N) - $T0 > {STOP_CAP_S})}}"; then echo STOP_TIMEOUT; kill -9 $SPID; break; fi
done
T1=$(date +%s.%N)
echo STOP_SECONDS=$(awk "BEGIN{{print $T1 - $T0}}")
sleep 0.5
kill $HPID 2>/dev/null; wait $HPID 2>/dev/null
grep -E '^(WS_END|EV_END)=' holder.log
echo HELD=1{floor}
"""


def parse(output: str) -> dict:
    """What one commit's run printed: stop seconds (None on a timeout), whether the page was really held, when each
    stream ended in seconds after the stop began (None: still open when the stand-in was killed) and `/ws`'s close
    code, the aiohttp that pip installed there (the hang's length, 60 or 120 s, depends on it), the CI floor exit
    (None if not run), and a failure tag if the export or venv failed."""
    def num(pat: str) -> float | None:
        got = re.search(pat, output, re.MULTILINE)
        return float(got.group(1)) if got else None
    m = num(r"^STOP_SECONDS=([0-9.]+)\s*$")
    t0, ws_end, ev_end = num(r"^T0=([0-9.]+)\s*$"), num(r"^WS_END=([0-9.]+)"), num(r"^EV_END=([0-9.]+)\s*$")
    code = re.search(r"^WS_END=[0-9.]+ CODE=(\d+)\s*$", output, re.MULTILINE)
    floor = re.search(r"^CI_FLOOR_EXIT=(\d+)\s*$", output, re.MULTILINE)
    failed = re.search(r"^(EXPORT_FAILED|VENV_FAILED)\s*$", output, re.MULTILINE)
    aio = re.search(r"^AIOHTTP=(\S+)\s*$", output, re.MULTILINE)
    # Unrounded: a rounding before the verdict's `< 0` would read an end just before T0 as -0.0, held (mizar).
    after = lambda end: None if end is None or t0 is None else end - t0  # noqa: E731
    return {"stop_s": None if "STOP_TIMEOUT" in output or m is None else round(m, 1),
            "held": "HELD=1" in output, "ws_end_s": after(ws_end), "ev_end_s": after(ev_end),
            "ws_code": int(code.group(1)) if code else None, "aiohttp": aio.group(1) if aio else None,
            "ci_floor_exit": int(floor.group(1)) if floor else None,
            "failed": failed.group(1) if failed else None}


def verdict(base: dict, branch: dict) -> str:
    """PASS: the page was held on both and both its streams were still open when each stop began, the branch stops
    fast and its `/ws` closed with GOING_AWAY (the fix, not some other drop), and the base waits at least one
    shutdown timeout (so the instrument fires). Anything else says which half failed."""
    if base.get("failed") or branch.get("failed"):
        return "ERROR: " + (base.get("failed") or branch.get("failed") or "")
    if not (base.get("held") and branch.get("held")):
        return "INVALID: the stand-in page never held its streams"
    for name, run_ in (("base", base), ("branch", branch)):
        early = [k for k in ("ws_end_s", "ev_end_s") if run_.get(k) is not None and run_[k] < 0]
        if early:
            return f"INVALID: on the {name}, {' and '.join(early)} ended before the stop began, so it held nothing"
    b, r = base.get("stop_s"), branch.get("stop_s")
    if r is None or r >= FAST_S:
        return f"FAIL: the branch's stop took {'over ' + str(STOP_CAP_S) if r is None else r} s"
    if b is not None and b < 30:
        return f"INVALID: the base also stopped in {b} s, so this run does not show the hang"
    if branch.get("ws_code") != GOING_AWAY or branch.get("ws_end_s") is None or branch.get("ev_end_s") is None:
        return (f"INVALID: the branch stopped fast, but /ws closed with {branch.get('ws_code')} (not {GOING_AWAY}) or a "
                "stream's end was never seen, so the fast stop is not shown to be the fix")
    return f"PASS: branch {r} s, base {'over ' + str(STOP_CAP_S) if b is None else b} s"


def run(commit: str, python: str, port: int, ci_floor: bool) -> dict:
    out = subprocess.run(["wsl.exe", "-e", "bash", "-lc", bash_for(commit, python, port, ci_floor)],
                         capture_output=True, text=True, timeout=1800, check=False)
    return {"commit": commit, **parse(out.stdout), "tail": out.stdout[-400:] + out.stderr[-400:]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Graceful-stop timing under WSL, base vs branch, with a page held open.")
    ap.add_argument("--base", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--python", default="python3.10")
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--ci-floor", action="store_true", help="also run the CI floor tests on that python (branch only)")
    a = ap.parse_args(argv)
    if not (commit_ok(a.base) and commit_ok(a.branch)) or a.port == 8765:
        print(json.dumps({"error": "a commit must be a plain name or hash, and never port 8765"}))
        return 2
    base = run(a.base, a.python, a.port, False)
    branch = run(a.branch, a.python, a.port, a.ci_floor)
    print(json.dumps({"base": base, "branch": branch, "verdict": verdict(base, branch)}, indent=2))
    return 0 if verdict(base, branch).startswith("PASS") else 1


if __name__ == "__main__":
    sys.exit(main())
