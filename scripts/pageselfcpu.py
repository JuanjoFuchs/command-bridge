"""The page's own CPU counter (page_cpu), on a real page against an isolated server.

The unit tests (tests/test_page_self_cpu.py) run the head script's pure parts in node. What they cannot show is the
page as it loads: two wrappers on requestAnimationFrame, the CPU counter in the head script and the animation-loop
counter (countRaf) in the main script, and the one-minute send reaching the server. Four checks:

    A  both wrappers are installed on the UI page (window.__cbSelfCpu, window.__cbRafCounted)
    B  stacked, a frame callback still runs exactly once per request (none dropped, none doubled), and every one of
       them is timed by the CPU counter
    C  d3's own timer, which binds requestAnimationFrame when d3 loads, is counted: the counter is in place before d3
    D  the server stamps page_cpu once a minute: the next two records after the wait starts come 55 to 65 s apart,
       each with frames, the JavaScript frame time, visible true and native false

The counter's window restarts in place every minute (api.tick), so B and C each read it only inside one window: the
window's start (acc.t0) must be the same before and after, or the check says it could not measure rather than read a
reset as a count.

ISOLATED: its own COMMAND_BRIDGE_DIR, port 8812 by default (8810 to 8819 only, so never 8765 nor TNI's tests' ports), token `selfcpu`, the zero-install voice. It
refuses a port something already holds, and counts the server as up only when its OWN dir's runtime file names that
port and a pid this run started. It never calls herdr (an isolated serve names none). On the way out it stops its
server through `stop` with its own dir, then every process it started, by pid, the venv launcher's child included.
One headless Chromium, below normal, for about 2.5 minutes.

    <venv python> scripts/pageselfcpu.py [--port 8812] [--wait-s 150]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import browser_low
import harness_voice
import psutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "selfcpu"
RUNTIME_SUFFIX = ".server.json"     # cli.RUNTIME_SUFFIX: where `serve` records its host, port and pid
fails: list[str] = []


def check(ok: bool, label: str, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail != "" else ""))
    if not ok:
        fails.append(label)


SCRATCH_PORTS = range(8810, 8820)
"""The ports a Command Bridge scratch server may take; TNI's tests own 8788 to 8799, and a scratch server there broke a
TNI slow run."""


def port_refused(port: int) -> str | None:
    """Why this run must not take `port`, or None: only the scratch range, so never the live 8765 nor TNI's ports."""
    if port not in SCRATCH_PORTS:
        return f"port {port}: a Command Bridge scratch server takes {SCRATCH_PORTS.start} to {SCRATCH_PORTS.stop - 1} only"
    return None


def port_busy(port: int) -> bool:
    """Something already answers on 127.0.0.1:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) == 0


def tree(pid: int) -> list[psutil.Process]:
    """The process and every descendant (the venv's python.exe is a launcher; the server is its child)."""
    try:
        p = psutil.Process(pid)
        return [p, *p.children(recursive=True)]
    except psutil.Error:
        return []


def own_server_up(cb_dir: str, port: int, launcher: int) -> bool:
    """Up means: THIS run's dir holds a runtime file for `port`, its pid is one this run started, and it listens."""
    ours = {p.pid for p in tree(launcher)}
    for path in glob.glob(os.path.join(cb_dir, "**", f"*{RUNTIME_SUFFIX}"), recursive=True):
        try:
            with open(path, encoding="utf-8") as f:
                rt = json.load(f)
        except (OSError, ValueError):
            continue
        if rt.get("port") == port and rt.get("pid") in ours and port_busy(port):
            return True
    return False


def page_cpu_records(cb_dir: str) -> list[dict]:
    """Every page_cpu stamp in the isolated server's timing logs, oldest first."""
    out: list[dict] = []
    for path in glob.glob(os.path.join(cb_dir, "**", "*.timing.jsonl"), recursive=True):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if '"page_cpu"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("stage") == "page_cpu":
                    out.append(r)
    return sorted(out, key=lambda r: float(r.get("mono") or 0))


# One window of the counter: `probe` runs in the page and resolves to its own numbers; the counter's readings are taken
# before and after, and the window is valid only if the counter did not restart in between.
def window_js(probe: str) -> str:
    return """async () => {
  const acc = window.__cbSelfCpu.acc, t0 = acc.t0, cb0 = acc.callbacks, ms0 = acc.jsFrameMs;
  const got = await (PROBE)();
  return { ...got, reset: acc.t0 !== t0, timed: acc.callbacks - cb0, timed_ms: Math.round(acc.jsFrameMs - ms0) };
}""".replace("PROBE", probe)

B_N = 30   # frame callbacks PROBE_B asks for, stacked; the check expects exactly this many asked and run


def b_ok(got: dict) -> bool:
    """Check B: every callback PROBE_B asked for ran exactly once. Its count is PROBE_B's own N, never a second literal
    (one that read N + 1 failed every perfect page)."""
    return got.get("ran") == got.get("asked") == B_N


PROBE_B = """() => new Promise((done) => {
  const N = B_N; let ran = 0, asked = 0;
  function stackedProbe() { ran++; if (asked < N) { asked++; requestAnimationFrame(stackedProbe); } }
  asked++; requestAnimationFrame(stackedProbe);
  setTimeout(() => done({ asked, ran }), 2500);
})""".replace("B_N", str(B_N))

# Each tick busies itself for 8 ms, so the counter's JS frame time grows by at least that per tick only if d3's frames
# pass through it; the page's other loops are far too cheap to make it up.
PROBE_C = """() => new Promise((done) => {
  let ticks = 0, busy = 0;
  const t = d3.timer(() => {
    ticks++; const a = performance.now(); while (performance.now() - a < 8) {} busy += performance.now() - a;
  });
  setTimeout(() => { t.stop(); done({ ticks, busy_ms: Math.round(busy) }); }, 1000);
})"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=SCRATCH_PORTS.start + 2)
    ap.add_argument("--wait-s", type=float, default=150.0, help="how long D waits for two new records at most")
    a = ap.parse_args()
    why = port_refused(a.port)
    if why:
        raise SystemExit(f"refusing {why}")
    if port_busy(a.port):
        raise SystemExit(f"port {a.port} is already in use: pick a free one with --port (never 8765)")
    base = f"http://127.0.0.1:{a.port}"
    cb_dir = tempfile.mkdtemp(prefix="command-bridge-selfcpu-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=cb_dir, **harness_voice.env())
    server = subprocess.Popen([sys.executable, f"{ROOT}/bin/command-bridge-run.py", "serve", "--port", str(a.port),
                               "--token", TOKEN], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    started: dict[int, psutil.Process] = {p.pid: p for p in tree(server.pid)}
    print(f"isolated server launcher pid {server.pid}, dir {cb_dir}, port {a.port}")
    try:
        deadline = time.time() + 90
        while not own_server_up(cb_dir, a.port, server.pid):
            started.update({p.pid: p for p in tree(server.pid)})
            if server.poll() is not None:
                raise SystemExit(f"the server exited before it was up (code {server.returncode})")
            if time.time() > deadline:
                raise SystemExit("the server was not up within 90 s")
            time.sleep(0.3)
        started.update({p.pid: p for p in tree(server.pid)})

        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p)
            try:
                page = browser.new_page()
                page.goto(f"{base}/?token={TOKEN}", wait_until="load")
                deadline = time.time() + 20
                ui = None
                while ui is None and time.time() < deadline:
                    ui = next((f for f in page.frames if "/ui" in f.url), None)
                    if ui is None:
                        time.sleep(0.2)
                if ui is None:
                    raise SystemExit("no /ui frame in the shell")
                ui.wait_for_function("() => !!window.__cbSelfCpu && typeof d3 !== 'undefined'", timeout=20000)

                # A: both wrappers on the page that the shell loaded.
                got = ui.evaluate("() => ({ cpu: !!window.__cbSelfCpu, counted: window.__cbRafCounted === true,"
                                  " shell: window.parent !== window })")
                check(got["cpu"] and got["counted"], "A  both requestAnimationFrame wrappers are installed", got)
                check(got["shell"], "A  the UI page runs inside the shell (so the minute's send has a server)", got)

                # B: stacked, each callback runs once per request, and each is timed.
                got = ui.evaluate(window_js(PROBE_B))
                if got["reset"]:
                    check(False, "B  measured inside one counter window (the minute restarted mid-check)", got)
                else:
                    check(b_ok(got), "B  every frame callback ran exactly once", got)
                    check(got["timed"] >= got["ran"], "B  and the CPU counter timed each one", got)

                # C: d3's timer binds requestAnimationFrame at load; it is counted only if the wrapper came first.
                got = ui.evaluate(window_js(PROBE_C))
                if got["reset"]:
                    check(False, "C  measured inside one counter window (the minute restarted mid-check)", got)
                else:
                    check(got["ticks"] > 0 and got["timed_ms"] >= got["busy_ms"],
                          "C  d3's timer frames are counted (the counter loads before d3)", got)

                # D: keep frames coming, so each minute has something to say, and take the next two records the
                # server stamps from here: whatever arrived before the wait (a slow load included) is not counted.
                ui.evaluate("() => { (function keepFrames() { requestAnimationFrame(keepFrames); })(); }")
                n0 = len(page_cpu_records(cb_dir))
                print(f"   {n0} page_cpu record(s) before the wait; waiting up to {a.wait_s:.0f} s for two more ...")
                deadline = time.time() + a.wait_s
                recs: list[dict] = []
                while time.time() < deadline:
                    recs = page_cpu_records(cb_dir)[n0:]
                    if len(recs) >= 2:
                        break
                    page.wait_for_timeout(1000)
                check(len(recs) >= 2, "D  two new page_cpu records within the wait", f"{len(recs)} records")
                if len(recs) >= 2:
                    gap = float(recs[1]["mono"]) - float(recs[0]["mono"])
                    check(55 <= gap <= 65, "D  one a minute: the two are about 60 s apart", f"{gap:.1f} s")
                for i, r in enumerate(recs[:2]):
                    ok = (isinstance(r.get("frames_per_s"), (int, float)) and r["frames_per_s"] > 0
                          and isinstance(r.get("js_frame_ms_per_s"), (int, float))
                          and r.get("visible") is True and r.get("native") is False)
                    check(ok, f"D  record {i + 1} carries frames, JS frame time, visible and native",
                          {k: r.get(k) for k in ("window_s", "frames_per_s", "js_frame_ms_per_s", "callbacks_per_s",
                                                 "longtasks", "colony_share", "visible", "native")})
                page.close()
            finally:
                browser.close()
    finally:
        # `stop` with THIS run's COMMAND_BRIDGE_DIR, so it reaches this server and never his live one; then every
        # process this run started, by pid, descendants included: if the server never wrote its runtime file, `stop`
        # finds nothing and the venv launcher's child would otherwise outlive it.
        try:
            subprocess.run([sys.executable, f"{ROOT}/bin/command-bridge-run.py", "stop"], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=150, check=False)
        except subprocess.TimeoutExpired:
            pass
        started.update({p.pid: p for p in tree(server.pid)})
        procs = list(started.values())
        for p in procs:
            try:
                p.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(procs, timeout=15)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
        shutil.rmtree(cb_dir, ignore_errors=True)

    print()
    print("ALL PASS" if not fails else f"{len(fails)} FAILURES: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
