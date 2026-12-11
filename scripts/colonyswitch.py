"""How long the colony tab takes to show a world, switched to cold and warm, on an ISOLATED server.

    python scripts/colonyswitch.py --tni-web <tni checkout>/web [--tni-fixture eleven-in-one-repo] [--cold 10] [--warm 10]
    python scripts/colonyswitch.py --tni-url http://127.0.0.1:<port> ...    # a scratch TNI server on its own port

JJ: "why does the colony take so long to render? Initially, when I switched tabs ... in the phone and
in the computer." The page already measures every switch and stamps it `colony_switch` in the timing log (world_ms, the
first world fetched; boot_ms, TNI's view mounted; ready_ms, agents drawn and painted; fresh_ms, a world drawn after the
tab showed; and how it ended). This harness makes the switches and reads those stamps; it times nothing itself, so the
numbers are the page's own, the same ones a live switch writes.

COLD is a new UI page each time (a new browser context), so the frame is built on the switch, as after a reload or a
phone's discarded tab. WARM is the same page switching to `tree` and back, so the kept frame comes back. OPENED is a
new UI page whose kept layout is already `colony`, the way he mostly meets the colony: the page opens onto it, and
what he waits is the page's age when the switch reads ready (`open_ms`, from the stamp's doc_age_s, the live counter
for it), not only the switch's own ready_ms, which starts whenever the page gets round to building the frame.

Real: a `serve` on `--port` (8810; 8810 to 8819 only) with a scratch COMMAND_BRIDGE_DIR and token `probe`, and TNI's real page through
`/tni/`. The TNI behind it: tnitab's scratch one (`--tni-web`: a built web/ and a generated world), or a TNI server
started on its own port (`--tni-url`), never his live one on 8790. Never the live server on 8765. Needs a python with
playwright. Prints one JSON report: p50 and p90 of each mark, cold and warm, and every switch's stamp.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser_low  # noqa: E402
import tnitab  # noqa: E402

MARKS = ("world_ms", "boot_ms", "ready_ms", "fresh_ms")
LIVE_TNI_PORT, LIVE_CB_PORT = 8790, 8765
SCRATCH_PORTS = range(8810, 8820)
"""The ports a Command Bridge scratch server may take. TNI's tests own 8788 to 8799 (its slow tier 8796 and 8797, e2e
8791, 8798 and 8799): a scratch server there broke a TNI slow run."""
STAMP_WAIT_S = 75          # a switch stamps by itself within the page's 60 s cap; a little over it


def percentile(values: list[float], q: float) -> float | None:
    """The q-th percentile (0-100) by linear interpolation between ranks; None for no values."""
    xs = sorted(values)
    if not xs:
        return None
    k = (len(xs) - 1) * q / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 1)


def summarize(stamps: list[dict]) -> dict:
    """Each kind (cold, warm): how many switches, how each ended, and p50 and p90 of every mark among those that have it."""
    out: dict = {}
    for kind, cold in (("cold", True), ("warm", False)):
        rows = [s for s in stamps if s.get("cold") is cold]
        outcomes: dict[str, int] = {}
        for s in rows:
            outcomes[str(s.get("outcome"))] = outcomes.get(str(s.get("outcome")), 0) + 1
        marks = {}
        for m in MARKS:
            vals = [s[m] for s in rows if isinstance(s.get(m), (int, float))]
            marks[m] = {"n": len(vals), "p50": percentile(vals, 50), "p90": percentile(vals, 90)}
        out[kind] = {"switches": len(rows), "outcomes": outcomes, **marks}
    return out


def open_ms(stamp: dict) -> float | None:
    """The page's age when an opened switch stamped, in ms: its doc_age_s, the live counter for open-to-ready."""
    age = stamp.get("doc_age_s")
    return round(age * 1000) if isinstance(age, (int, float)) and not isinstance(age, bool) else None


def summarize_opened(stamps: list[dict]) -> dict:
    """The opened set: how each ended, and p50 and p90 of open_ms and ready_ms among the ones that read ready."""
    ready = [s for s in stamps if s.get("outcome") == "ready"]
    outcomes: dict[str, int] = {}
    for s in stamps:
        outcomes[str(s.get("outcome"))] = outcomes.get(str(s.get("outcome")), 0) + 1
    opens = [v for v in (open_ms(s) for s in ready) if v is not None]
    readies = [s["ready_ms"] for s in ready if isinstance(s.get("ready_ms"), (int, float))]
    return {"switches": len(stamps), "outcomes": outcomes,
            "open_ms": {"n": len(opens), "p50": percentile(opens, 50), "p90": percentile(opens, 90)},
            "ready_ms": {"n": len(readies), "p50": percentile(readies, 50), "p90": percentile(readies, 90)}}


def read_stamps(session_dir: str) -> list[dict]:
    """Every `colony_switch` stamp in the scratch server's timing logs, oldest first."""
    rows: list[dict] = []
    for p in sorted(glob.glob(os.path.join(session_dir, "*.timing.jsonl"))):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("stage") == "colony_switch":
                    rows.append(r)
    return rows


def refusal(port: int, tni_url: str | None) -> str | None:
    """Why this run must not start, or None: never the live server's port, never his live TNI. The TNI's port is read
    from the parsed URL, so a path or a trailing part after it never hides 8790 (a suffix match did)."""
    if port == LIVE_CB_PORT:
        return f"refusing the live server's port {LIVE_CB_PORT}"
    if port not in SCRATCH_PORTS:
        return (f"refusing port {port}: a Command Bridge scratch server takes {SCRATCH_PORTS.start} to "
                f"{SCRATCH_PORTS.stop - 1} only (TNI's tests own 8788 to 8799)")
    if tni_url:
        try:
            tni_port = urllib.parse.urlsplit(tni_url).port
        except ValueError:
            return f"refusing a TNI URL whose port can't be read: {tni_url}"
        if tni_port == LIVE_TNI_PORT:
            return f"refusing his live TNI on {LIVE_TNI_PORT}: start a TNI of its own on another port"
    return None


def port_busy(port: int, host: str = "127.0.0.1") -> bool:
    """True when something already answers on `port`: this run would drive that server, not its own, so it refuses."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def scratch_env(base: dict, sdir: str, relay_port: int) -> dict:
    """The server's environment: every COMMAND_BRIDGE_* the shell had is dropped first, so none of them (a registry, a
    herdr, a gatherer, a session dir) can point this run at his live data; then only this run's own settings."""
    env = {k: v for k, v in base.items() if not k.upper().startswith("COMMAND_BRIDGE_")}
    env.update(COMMAND_BRIDGE_DIR=sdir, COMMAND_BRIDGE_TTS="none",
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"),
               COMMAND_BRIDGE_TNI_URL=f"http://127.0.0.1:{relay_port}")
    return env


def tree_pids(pid: int) -> set[int]:
    """`pid` and every process under it, as they are now (empty when it is gone)."""
    import psutil
    try:
        root = psutil.Process(pid)
        return {pid} | {c.pid for c in root.children(recursive=True)}
    except psutil.NoSuchProcess:
        return set()


def listeners(port: int) -> set[int]:
    """Every process listening on TCP `port`, from the system's own table."""
    import psutil
    return {c.pid for c in psutil.net_connections(kind="tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port and c.pid}


def port_owner(port: int, ours: set[int], held: set[int]) -> str:
    """Who listens on the port: "ours" when every listener is in this run's tree and one is, "foreign" when any other
    process does (it would answer /health in our place), "none" while nobody listens yet. Pure."""
    if held - ours:
        return "foreign"
    return "ours" if held & ours else "none"


def wait_up(base: str, server, port: int, timeout_s: float = 60.0, opener=urllib.request.urlopen, sleep=time.sleep,
            owner=None) -> None:
    """Return once THIS run's server answers /health and holds the port; raise if it exited first, never answered, or
    another process listens there, so the run never goes on to drive whatever else holds the port. A /health answer
    alone can't say whose it is: a server that took the port between port_busy and this one's bind answers too."""
    owner = owner or (lambda: port_owner(port, tree_pids(server.pid), listeners(port)))
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        code = server.poll()
        if code is not None:
            raise RuntimeError(f"its own server exited with code {code} before it answered /health")
        who = owner()
        if who == "foreign":
            raise RuntimeError(f"another process listens on port {port}: this run would drive it, not its own server")
        try:
            opener(f"{base}/health", timeout=2)
            if server.poll() is None and who == "ours":
                return
        except Exception:  # noqa: BLE001 — not up yet
            pass
        sleep(0.5)
    raise RuntimeError(f"its own server never answered {base}/health in {timeout_s:g} s")


def stop_tree(pid: int, timeout_s: float = 20.0) -> list[int]:
    """Stop `pid` and everything under it: the venv's python.exe is a launcher, so the real server is its child and
    lives on holding the port if only the launcher dies. Children first, then the root; whatever outlives the wait is
    killed. Returns the pids still alive after that (none, when it worked)."""
    import psutil
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return []
    procs = root.children(recursive=True) + [root]
    for p in procs:
        try:
            p.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(procs, timeout=timeout_s)
    for p in alive:
        try:
            p.kill()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(alive, timeout=5)
    return [p.pid for p in alive]


def wait_stamp(session_dir: str, before: int) -> dict | None:
    end = time.monotonic() + STAMP_WAIT_S
    while time.monotonic() < end:
        rows = read_stamps(session_dir)
        if len(rows) > before:
            return rows[-1]
        time.sleep(0.25)
    return None


LAYOUT_KEY = "command-bridge.repoLayout"   # the page's kept layout (index.html REPO_LAYOUT_KEY)


def open_ui(browser, base: str, layout: str | None = None):
    """A new UI page; with `layout`, that layout is already kept in its storage before any of its scripts run."""
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
    if layout:
        ctx.add_init_script(f"try {{ localStorage.setItem({json.dumps(LAYOUT_KEY)}, {json.dumps(layout)}); }} catch (_) {{}}")
    page = ctx.new_page()
    page.goto(f"{base}/?token={tnitab.TOKEN}", wait_until="load")
    page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=30000)
    ui = next(f for f in page.frames if "/ui" in f.url)
    ui.wait_for_function("() => document.body.classList.contains('fleet')", timeout=30000)
    return ctx, ui


def pick(ui, mode: str) -> None:
    ui.evaluate(f"() => document.querySelector('#repolayout button[data-mode={mode}]').click()")


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--port", type=int, default=SCRATCH_PORTS.start)
    ap.add_argument("--tni-web", default=None)
    ap.add_argument("--tni-fixture", default="eleven-in-one-repo")
    ap.add_argument("--tni-url", default=None, help="a TNI server of its own, e.g. http://127.0.0.1:8781")
    ap.add_argument("--cold", type=int, default=10)
    ap.add_argument("--warm", type=int, default=10)
    ap.add_argument("--opened", type=int, default=10, help="new pages that open onto the colony as their kept layout")
    ap.add_argument("--away-s", type=float, default=2.0, help="how long a warm switch stays on `tree` before coming back")
    a = ap.parse_args()
    why = refusal(a.port, a.tni_url)
    if why:
        print(json.dumps({"error": why}))
        return 2
    if port_busy(a.port):
        print(json.dumps({"error": f"port {a.port} already answers: this run would drive that server, not its own"}))
        return 2
    source = tnitab.tni_source(a.tni_web, a.tni_fixture, a.tni_url)
    base = f"http://127.0.0.1:{a.port}"
    relay = tnitab.Relay(source)
    relay.start()
    sdir = tempfile.mkdtemp(prefix="command-bridge-colonyswitch-")
    env = scratch_env(dict(os.environ), sdir, relay.port)
    log = open(os.path.join(sdir, "serve.log"), "wb")
    server = subprocess.Popen([a.python, "-m", "command_bridge", "serve", "--port", str(a.port), "--token", tnitab.TOKEN],
                              cwd=tnitab.ROOT, stdout=log, stderr=subprocess.STDOUT, env=env,
                              creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    sessions = sdir                                  # (COMMAND_BRIDGE_DIR is where its timing logs go: config.session_dir)
    missed: list[str] = []
    opened: list[dict] = []
    left: list[int] = []
    try:
        wait_up(base, server, a.port)
    except RuntimeError as exc:                         # its own server never came up: nothing is driven on that port
        left = stop_tree(server.pid)
        relay.stop()
        log.close()
        print(json.dumps({"error": str(exc), "outlived_stop": left, "session_dir": sdir}))
        return 1
    try:
        urllib.request.urlopen(urllib.request.Request(f"{base}/lane?token={tnitab.TOKEN}", data=b'{"action":"add","name":"magnus"}',
                                                      headers={"Content-Type": "application/json"}), timeout=10)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            for i in range(a.cold):
                ctx, ui = open_ui(browser, base)
                before = len(read_stamps(sessions))
                pick(ui, "colony")
                if wait_stamp(sessions, before) is None:
                    missed.append(f"cold {i + 1}")
                ctx.close()
            ctx, ui = open_ui(browser, base)
            before = len(read_stamps(sessions))
            pick(ui, "colony")                          # (the frame's own first switch is cold: built, not counted as warm)
            wait_stamp(sessions, before)
            for i in range(a.warm):
                pick(ui, "tree")
                time.sleep(a.away_s)
                before = len(read_stamps(sessions))
                pick(ui, "colony")
                if wait_stamp(sessions, before) is None:
                    missed.append(f"warm {i + 1}")
            ctx.close()
            for i in range(a.opened):                   # the page opens onto the colony: no pick, its own boot switches
                before = len(read_stamps(sessions))
                ctx, ui = open_ui(browser, base, layout="colony")
                stamp = wait_stamp(sessions, before)
                if stamp is None:
                    missed.append(f"opened {i + 1}")
                else:
                    opened.append(stamp)
                ctx.close()
            browser.close()
    finally:
        left = stop_tree(server.pid)                  # the launcher AND the real server under it, never only the launcher
        relay.stop()
        log.close()
    if left:
        print(json.dumps({"error": f"its own server's processes outlived the stop: {left}", "session_dir": sdir}))
        return 1
    # the opened set's stamps are its own, kept apart so the cold set stays the switches made by a pick
    seen = {(s.get("mono"), s.get("wall")) for s in opened}
    stamps = [s for s in read_stamps(sessions) if (s.get("mono"), s.get("wall")) not in seen]
    # (the warm set's own first switch was cold, on the page the warm switches then reuse: it is a cold switch like the rest)
    keys = ("cold", "outcome", *MARKS, "doc_age_s", "rebuilt", "tni_reloads")
    print(json.dumps({"tni": source.get("live") or f"scratch {a.tni_fixture}",
                      "summary": {**summarize(stamps), "opened": summarize_opened(opened)},
                      "missed": missed, "stamps": [{k: s.get(k) for k in keys} for s in stamps],
                      "opened": [{k: s.get(k) for k in keys} for s in opened], "session_dir": sdir}))
    return 0 if not missed else 1


if __name__ == "__main__":
    sys.exit(main())
