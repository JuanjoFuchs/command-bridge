"""The board's gatherer fetches, measured on an ISOLATED server: how many it makes, how many come back whole, how many
threads the server starts and how much CPU it spends, over a window with one page connected.

    python scripts/fetchcpu.py --root <a Command Bridge checkout> [--seconds 600] [--publish-s 5] [--old-gatherer]
                               [--port 8811] [--python <venv python>]

The board's push asks the gatherer for its entities document every 2 s while a page is open, and the gatherer publishes
a new one only when its stream moves. This runs the server from `--root` (so one checkout and another are compared on
the same stand-in), connects one headless page, and counts:
  - fetches: the board fetch's requests the stand-in got (urllib's), whole (200) or unchanged (304)
  - inside: counted by the server itself (status `loop_cost`, each Python thread as it ends): every ended thread, the
    board fetch's threads (`gatherer-fetch`) live and ended, and their CPU; a sample every 0.2 s from outside misses a
    thread that ends sooner, so that sampled count (threads_started_sampled) is only a floor
  - server_pid: the process of this run's tree that listens on the port
  - cpu_s: the server process's CPU in the window, and per minute
Real: a `serve` from `--root` on `--port` with a scratch COMMAND_BRIDGE_DIR, token `probe`, and a headless page.
Stood in: the gatherer, an in-process stand-in serving the recorded, scrubbed entities fixture
(tests/fixtures/gatherer-entities-v1.json), publishing a new seq every `--publish-s` seconds; it tags each one as the
TNI gatherer does ("<seq>-<t>") and answers 304 to that tag, or, `--old-gatherer`, knows no tags. Its /events answers
503, so the server's follower retries on its own timer, the same for any checkout. Never his live server on 8765, his
TNI or his gatherer: the server's environment drops every COMMAND_BRIDGE_* first, and the port must be this run's
own (colonyswitch's helpers). Needs a python with playwright. Prints one JSON report.
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser_low  # noqa: E402
from colonyswitch import SCRATCH_PORTS, port_busy, refusal, scratch_env, stop_tree, wait_up  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "gatherer-entities-v1.json")
TOKEN = "probe"
WARM_S = 20.0      # after the page connects, before the window: the first fetch, the ready, the first pushes


def tag_of(seq: int, t: float) -> str:
    """The TNI gatherer's tag for a snapshot: its seq and its time as JSON writes them."""
    return f'"{seq}-{json.dumps(t)}"'


class Stand:
    """The gatherer stand-in's state: the current snapshot, its tag, and every /entities answer counted by who asked."""

    def __init__(self, doc: dict, tags: bool) -> None:
        self.doc, self.tags = doc, tags
        self.lock = threading.Lock()
        self.counts: dict[str, int] = {}
        self.publish(int(doc.get("seq") or 0) + 1)

    def publish(self, seq: int) -> None:
        with self.lock:
            t = round(time.time(), 3)
            self.text = json.dumps({**self.doc, "seq": seq, "t": t})
            self.seq, self.tag = seq, tag_of(seq, t)

    def answer(self, agent: str, if_none_match: str | None) -> tuple[int, dict, bytes]:
        """(status, headers, body) for one GET /entities, counted as `<who>_<status>`: who is the board's fetch
        (Python's urllib) or anything else (the follower's aiohttp, the tab's proxy)."""
        who = "fetch" if "Python-urllib" in (agent or "") else "other"
        with self.lock:
            text, tag = self.text, self.tag
        if self.tags and if_none_match == tag:
            status, headers, body = 304, {"ETag": tag}, b""
        else:
            status, body = 200, text.encode()
            headers = {"Content-Type": "application/json", "Content-Length": str(len(body)), **({"ETag": tag} if self.tags else {})}
        with self.lock:
            key = f"{who}_{status}"
            self.counts[key] = self.counts.get(key, 0) + 1
        return status, headers, body

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return dict(self.counts)


def counts_between(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    """Each count's growth from `before` to `after`."""
    return {k: after.get(k, 0) - before.get(k, 0) for k in sorted(set(before) | set(after)) if after.get(k, 0) - before.get(k, 0)}


def per_minute(n: float, seconds: float) -> float:
    return round(n * 60.0 / seconds, 2) if seconds > 0 else 0.0


def serve_stand(stand: Stand) -> http.server.ThreadingHTTPServer:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] == "/entities":
                status, headers, body = stand.answer(self.headers.get("User-Agent", ""), self.headers.get("If-None-Match"))
            else:
                status, headers, body = 503, {"Content-Length": "0"}, b""
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002 (the base class's name)
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="stand-in-gatherer", daemon=True).start()
    return srv


def sample(pid: int, seconds: float, step: float = 0.2) -> dict:
    """The server process over `seconds`: its CPU, and the threads it started (seen in one sample, not the one before)."""
    import psutil
    p = psutil.Process(pid)
    seen = {t.id for t in p.threads()}
    started = 0
    c0, t0 = sum(p.cpu_times()[:2]), time.monotonic()
    while time.monotonic() - t0 < seconds:
        time.sleep(step)
        ids = {t.id for t in p.threads()}
        started += len(ids - seen)
        seen |= ids
    wall = time.monotonic() - t0
    return {"window_s": round(wall, 1), "cpu_s": round(sum(p.cpu_times()[:2]) - c0, 2), "threads_started": started}


def server_pid(launcher: int, port: int) -> int:
    """The process that runs the server: the one in the launcher's tree that listens on the port (the venv's python.exe
    is a launcher; its last child need not be the server). Raises when none of the tree listens there."""
    from colonyswitch import listeners, tree_pids
    held = listeners(port) & tree_pids(launcher)
    if len(held) != 1:
        raise RuntimeError(f"no single process of this run listens on port {port}: {sorted(held)}")
    return held.pop()


FETCH_GROUP = "gatherer-fetch"   # the board fetch's thread name (fleet._gatherer_worker, and the per-fetch thread before)


def fetch_threads(loop_cost: dict) -> dict:
    """From the server's own `loop_cost` (status): the board fetch's threads, live and ended, with their CPU, and every
    Python thread that has ended, counted inside the server as each ends (no sampling misses a short one). A group the
    table doesn't list (it lists the costliest 15) reads None, never 0."""
    live = {r.get("name"): r for r in loop_cost.get("threads") or []}
    ended = loop_cost.get("ended_threads") or {}
    gone = {r.get("name"): r for r in ended.get("by_name") or []}
    row, past = live.get(FETCH_GROUP), gone.get(FETCH_GROUP)
    return {"ended_n": ended.get("n"), "ended_cpu_s": ended.get("cpu_s"),
            "fetch_live_n": row.get("n") if row else None, "fetch_live_cpu_s": row.get("cpu_s") if row else None,
            "fetch_ended_n": past.get("n") if past else None, "fetch_ended_cpu_s": past.get("cpu_s") if past else None,
            "read_at": loop_cost.get("threads_read_at")}


def growth(a: dict, b: dict) -> dict:
    """Each count from `a` to `b`, for the window; None where either side couldn't say."""
    out = {}
    for k in ("ended_n", "ended_cpu_s", "fetch_live_cpu_s", "fetch_ended_n", "fetch_ended_cpu_s"):
        x, y = a.get(k), b.get(k)
        out[k] = round(y - x, 3) if isinstance(x, (int, float)) and isinstance(y, (int, float)) else None
    out["fetch_live_n"] = b.get("fetch_live_n")
    return out


def cost_growth(a: dict, b: dict) -> dict:
    """Each executor call's and each part's CPU over the window (loop_cost `top` and `parts`, by name), costliest first;
    and the process's, the main thread's and the uncharged CPU over it.

    loop_cost lists only its costliest rows (15) in `top` and `parts`, so a row missing from one read was outside that
    list then, NOT at zero: counted from 0, a call that climbed into the list would report its whole lifetime as the
    window's cost, and one pushed out would vanish. So growth is given only for rows BOTH reads hold, and the others are
    named in `<key>_outside_top` with the read that lacked them ("a" or "b"), never counted."""
    def table(lc: dict, key: str) -> dict:
        return {r.get("name"): (r.get("calls") or 0, r.get("cpu_s") or 0.0) for r in lc.get(key) or []}
    out: dict = {}
    for key in ("top", "parts"):
        ta, tb = table(a, key), table(b, key)
        rows = [{"name": n, "calls": c - ta[n][0], "cpu_s": round(s - ta[n][1], 3)} for n, (c, s) in tb.items() if n in ta]
        out[key] = sorted((r for r in rows if r["calls"] or r["cpu_s"]), key=lambda r: -r["cpu_s"])
        out[f"{key}_outside_top"] = sorted([{"name": n, "missing_in": "a"} for n in tb if n not in ta]
                                           + [{"name": n, "missing_in": "b"} for n in ta if n not in tb],
                                           key=lambda r: (r["missing_in"], str(r["name"])))
    for k in ("process_cpu_s", "main_thread_cpu_s", "charged_cpu_s", "uncharged_cpu_s", "outside_python_threads_cpu_s"):
        x, y = a.get(k), b.get(k)
        out[k] = round(y - x, 2) if isinstance(x, (int, float)) and isinstance(y, (int, float)) else None
    # every Python thread's CPU over the window by its group name, live (`threads`) and ended (`ended_threads.by_name`):
    # what the uncharged CPU was spent on
    def threads(lc: dict) -> dict:
        live = {r.get("name"): r.get("cpu_s") or 0.0 for r in lc.get("threads") or []}
        gone = {r.get("name"): r.get("cpu_s") or 0.0 for r in (lc.get("ended_threads") or {}).get("by_name") or []}
        return {n: live.get(n, 0.0) + gone.get(n, 0.0) for n in set(live) | set(gone)}
    ta, tb = threads(a), threads(b)
    rows = [{"name": n, "cpu_s": round(s - ta.get(n, 0.0), 3)} for n, s in tb.items()]
    out["threads"] = sorted((r for r in rows if r["cpu_s"]), key=lambda r: -r["cpu_s"])
    return out


def loop_cost_after(base: str, t: float, wait_s: float = 25.0) -> dict:
    """The server's `loop_cost` from a thread table read after `t` (the table is read at most every 15 s)."""
    end = time.monotonic() + wait_s
    while True:
        with urllib.request.urlopen(f"{base}/status?token={TOKEN}", timeout=5) as r:
            lc = (json.loads(r.read()) or {}).get("loop_cost") or {}
        if (lc.get("threads_read_at") or 0) >= t or time.monotonic() > end:
            return lc
        time.sleep(1.0)


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--root", required=True, help="the Command Bridge checkout whose server to run")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--port", type=int, default=SCRATCH_PORTS.start + 1)
    ap.add_argument("--seconds", type=float, default=600.0)
    ap.add_argument("--publish-s", type=float, default=5.0, help="the stand-in publishes a new snapshot this often")
    ap.add_argument("--old-gatherer", action="store_true", help="a stand-in that knows no tags (answers 200 always)")
    a = ap.parse_args()
    why = refusal(a.port, None)
    if why:
        print(json.dumps({"error": why}))
        return 2
    if port_busy(a.port):
        print(json.dumps({"error": f"port {a.port} already answers: this run would drive that server, not its own"}))
        return 2
    with open(FIXTURE, encoding="utf-8") as fh:
        stand = Stand(json.load(fh), tags=not a.old_gatherer)
    srv = serve_stand(stand)
    stop = threading.Event()

    def publisher():
        while not stop.wait(a.publish_s):
            stand.publish(stand.seq + 1)
    threading.Thread(target=publisher, name="stand-in-publisher", daemon=True).start()
    sdir = tempfile.mkdtemp(prefix="command-bridge-fetchcpu-")
    env = scratch_env(dict(os.environ), sdir, 0)
    env.pop("COMMAND_BRIDGE_TNI_URL", None)                      # no colony here: nothing asks TNI
    env["COMMAND_BRIDGE_GATHERER_URL"] = f"http://127.0.0.1:{srv.server_address[1]}"
    base = f"http://127.0.0.1:{a.port}"
    log = open(os.path.join(sdir, "serve.log"), "wb")
    server = subprocess.Popen([a.python, "-m", "command_bridge", "serve", "--port", str(a.port), "--token", TOKEN],
                              cwd=a.root, stdout=log, stderr=subprocess.STDOUT, env=env,
                              creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    report: dict = {}
    try:
        try:
            wait_up(base, server, a.port)
        except RuntimeError as exc:
            report = {"error": str(exc)}
            return finish(report, server.pid, stop, srv, log)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
            page = ctx.new_page()
            page.goto(f"{base}/?token={TOKEN}", wait_until="load")
            page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
            time.sleep(WARM_S)
            pid = server_pid(server.pid, a.port)
            raw0 = loop_cost_after(base, time.time())
            lc0 = fetch_threads(raw0)
            before = stand.snapshot()
            got = sample(pid, a.seconds)
            after = stand.snapshot()
            raw1 = loop_cost_after(base, time.time())
            lc1 = fetch_threads(raw1)
            connected = page.evaluate("() => !!(window.cbShell && window.cbShell.state.connected)")
            ctx.close()
            browser.close()
        counts = counts_between(before, after)
        fetches = counts.get("fetch_200", 0) + counts.get("fetch_304", 0)
        commit = subprocess.run(["git", "-C", a.root, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
        inside = growth(lc0, lc1)
        inside_s = (lc1["read_at"] or 0) - (lc0["read_at"] or 0)
        report = {"root": a.root, "commit": commit, "gatherer": "old (no tags)" if a.old_gatherer else "tags",
                  "publish_s": a.publish_s, "pages": 1, "page_connected_at_end": connected, "server_pid": pid, **got,
                  "cpu_s_per_min": per_minute(got["cpu_s"], got["window_s"]),
                  "threads_started_sampled_per_min": per_minute(got["threads_started"], got["window_s"]),
                  # counted inside the server as each thread ends (loop_cost), over its own window between two reads
                  # where the server's CPU went over the window, by function and by part (loop_cost's own tables)
                  "costs": cost_growth(raw0, raw1),
                  "inside": {**inside, "window_s": round(inside_s, 1),
                             "ended_threads_per_min": per_minute(inside["ended_n"] or 0, inside_s),
                             "fetch_threads_ended_per_min": (per_minute(inside["fetch_ended_n"], inside_s)
                                                             if inside["fetch_ended_n"] is not None else None)},
                  "fetches": fetches, "fetches_per_min": per_minute(fetches, got["window_s"]),
                  "fetch_whole": counts.get("fetch_200", 0), "fetch_unchanged": counts.get("fetch_304", 0),
                  "other_entities": {k: v for k, v in counts.items() if k.startswith("other")},
                  "published": int(got["window_s"] // a.publish_s), "session_dir": sdir}
    except Exception as exc:  # noqa: BLE001 — a failed run is reported, and its processes stopped, never left running
        report = {**report, "error": f"{type(exc).__name__}: {exc}"}
    return finish(report, server.pid, stop, srv, log)


def finish(report: dict, pid: int, stop: threading.Event, srv, log) -> int:
    """Stop everything this run started, print the report, and say how it ended: 0 only with no error at all."""
    stop.set()
    left = stop_tree(pid)
    srv.shutdown()
    srv.server_close()
    log.close()
    if left:
        report = {**report, "error": f"its own server's processes outlived the stop: {left}"}
    print(json.dumps(report))
    return 1 if "error" in report else 0


if __name__ == "__main__":
    sys.exit(main())
