"""What his page spends its CPU on, measured on an isolated server over a scratch copy of a lane's canvas.

    <repo>/venv/Scripts/python scripts/pageprofile.py --session-dir <scratch folder> [--lane magnus] [--seconds 60]
        [--port 8797] [--settle 20] [--out <dir>] [--dom] [--level-noise] [--fake-transcript N] [--fake-turns N]

For a renderer of his page found busy with nothing on screen to explain it. The server can't see inside the page, so
this asks Chrome. By default: the top functions by self time (one CPU profile; site isolation is off so the canvas and
its live-frame iframes share the profiled process) and the page's own counters per second (script, layout and style
time, layouts, restyles, nodes, listeners), its socket messages and requests. --dom instead counts LIVE nodes per
container after a forced collection, at the start and the end, with a MutationObserver tally of what each container
added and removed. --level-noise feeds the shell's mic level room-noise values, as his live capture path does.
--fake-transcript N writes N MADE-UP turn rows as the scratch transcript; --fake-turns N pushes N made-up turns through
the page's own handler during the measure. It waits for the canvas's libraries and a settle before measuring: a canvas
that loads them late re-renders every frame when they arrive, which reads as growth.

🔴 IT NEVER REACHES HIS LIVE SERVER OR HIS DATA (every rule below has a test in tests/test_pageprofile.py):
  * It never runs the CLI's `stop`: the CLI finds its server through `<session>.server.json`, and with that file missing
    or copied from his folder it would reach the live server. The server it started is stopped by its pid, nothing else.
  * A scratch folder already holding any `*.server.json` is refused (a copy of his runtime file carries his port and
    token), and every other CLI call first checks the runtime file names this run's port and this run's server pid.
  * The live sessions folder is the MAIN checkout's, found through git from a worktree too, compared by real path (a
    junction or a link counts as inside it); if git can't name it, nothing runs.
  * A transcript in the scratch folder (main.jsonl, main.said.jsonl) without the made-up marker is refused: a rig never
    renders his real one. Port 8765 is refused.
  * THE COLONY IS NEVER LOADED: requests and WebSockets to /tni/ and to TNI's port 8790 (127.0.0.1, localhost, [::1]) are
    refused, because a headless WebGL colony pins the machine.
  * Chromium below normal, its GPU process included (browser_low). A HARD STOP kills the server and the browser after
    --seconds + --settle + 100 s whatever state the run is in, and every process it started is checked gone.

Prints one JSON report; exits 2 on a refusal, 1 on an error or a process left running.
"""
import argparse
import collections
import glob
import json
import os
import random
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(ROOT, "bin", "command-bridge-run.py")
TOKEN = "probe"
LIVE_PORT = 8765
MARK = ".fake"
METRICS = ("ScriptDuration", "TaskDuration", "LayoutDuration", "RecalcStyleDuration", "LayoutCount",
           "RecalcStyleCount", "Nodes", "JSEventListeners", "JSHeapUsedSize", "Frames", "Documents")
TNI_HOSTS = ("127.0.0.1", "localhost", "[::1]")


# ---- the refusals (pure, tested) ------------------------------------------------------------------------------------

def live_sessions_dir(root: str = ROOT) -> str | None:
    """The MAIN checkout's sessions folder, by real path (from a worktree too: its own sessions/ is empty), or None when
    git can't name the checkout, in which case nothing may run."""
    try:
        common = subprocess.run(["git", "-C", root, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not common:
        return None
    return os.path.normcase(os.path.realpath(os.path.join(os.path.dirname(common), "sessions")))


def preflight(sdir: str, lane: str, port: int, live_dir: str | None) -> str | None:
    """Why this run must not start, or None. Every check is about not reaching his live server or his data."""
    if live_dir is None:
        return "refused: git could not name the live sessions folder, so the scratch folder cannot be checked against it"
    real = os.path.normcase(os.path.realpath(sdir))
    if real == live_dir or real.startswith(live_dir + os.sep):
        return "refused: that is the live sessions folder (or inside it, through a link)"
    if port == LIVE_PORT:
        return f"refused: port {LIVE_PORT} is his live server"
    if not os.path.isdir(os.path.join(sdir, "main.canvas", lane)):
        return f"refused: no main.canvas/{lane} in {sdir}"
    runtime = glob.glob(os.path.join(sdir, "*.server.json"))
    if runtime:
        return (f"refused: {', '.join(os.path.basename(p) for p in runtime)} in the scratch folder: a copied runtime "
                "file carries his live port and token; delete it from the copy")
    for name in ("main.jsonl", "main.said.jsonl"):
        p = os.path.join(sdir, name)
        if os.path.exists(p) and not os.path.exists(p + MARK):
            return f"refused: {name} has no {MARK} marker, so it may be his real transcript; a rig never renders it"
    return None


def bind_children_to_me() -> bool:
    """Every process this one starts from now on dies with it, however it ends (Windows: a job object that kills its
    processes when its last handle closes, which is this process's exit, a kill included). A `finally` cannot cover a
    killed process: a test's timeout killed this script once and the server it had started kept running, holding its
    port. Returns whether the binding took (False off Windows, where the `finally` and the hard stop remain)."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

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
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return False
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):   # extended limits
        return False
    if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
        return False
    globals()["_JOB"] = job        # held for this process's life; its close at exit is what kills the rest
    return True


def port_in_use(port: int) -> bool:
    """Whether something already listens on the port. Checked before our server starts: when the port is taken our
    server exits at once, and a /health answer then comes from SOMEONE ELSE's server (another harness on 8797 did)."""
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def free_port() -> int:
    """A port nothing listens on now, from the OS: no fixed port another harness may also have chosen."""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def runtime_is_ours(sdir: str, port: int, pids: set[int]) -> bool:
    """Whether the scratch folder's runtime file names this run's server: its port, and a pid in the process tree this
    run started (the launcher runs the server as its child, and the file names the child). The CLI finds its server
    through this file, so a CLI call is made only when it is true."""
    try:
        with open(os.path.join(sdir, "main.server.json"), encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return False
    return rec.get("port") == port and rec.get("pid") in pids


# ---- made-up data ---------------------------------------------------------------------------------------------------

WORDS = ("amber river quiet lantern copper meadow signal harbor velvet orbit cedar pixel tundra marble echo saffron "
         "glacier ember willow cobalt prairie lattice summit ripple canyon falcon juniper nebula onyx tidal").split()


def fake_text(rng: random.Random, n_chars: int) -> str:
    out: list[str] = []
    while len(" ".join(out)) < n_chars:
        out.append(rng.choice(WORDS))
    return " ".join(out).capitalize() + "."


def write_fake_transcript(sdir: str, n: int, lane: str) -> int:
    """main.jsonl with n MADE-UP turn rows of the live file's shape (its keys; text around its 58-character median),
    and its marker. Refuses to overwrite a transcript it didn't write. Returns the bytes written."""
    path = os.path.join(sdir, "main.jsonl")
    if os.path.exists(path) and not os.path.exists(path + MARK):
        raise RuntimeError(f"{path} exists and is not a made-up one: refusing to overwrite it")
    rng = random.Random(7)
    t0 = time.time() - n * 30
    with open(path, "w", encoding="utf-8") as f:
        for i in range(n):
            text = fake_text(rng, max(8, int(rng.gauss(58, 30))))
            ts = t0 + i * 30
            f.write(json.dumps({"id": i, "session": "main", "t_start": ts, "t_end": ts + 3, "text": text,
                                "addressed": rng.random() < 0.6, "reason": "voice:0.70", "final": True,
                                "wall": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts)), "lane": lane,
                                "heard_via": "laptop_browser", "near": None, "raw": text, "corrected": []}) + "\n")
    open(path + MARK, "w").close()
    return os.path.getsize(path)


def fake_lanes(n: int) -> list[str]:
    return [f"fleet{i:02d}" for i in range(1, n + 1)]


def fake_board(n_lanes: int, n_files: int, n_active: int, epoch: float, seed: int = 11) -> dict:
    """A MADE-UP fleet board in `lane_activity`'s `lanes` shape: n_files files spread over the lanes and over
    made-up repos, n_active of them touched in the last few seconds (live edges), the rest aged up to ~6 h."""
    rng = random.Random(seed)
    lanes = fake_lanes(n_lanes)
    repos = [f"made-up-repo-{r}" for r in range(max(3, n_lanes // 2))]
    out: dict = {ln: {"counts": {"read": 0, "edit": 0, "write": 0, "bash": 0, "search": 0, "commits": 0},
                      "files": {}} for ln in lanes}
    for j in range(n_files):
        ln, repo = lanes[j % len(lanes)], repos[j % len(repos)]
        edit, read = rng.randint(0, 9), rng.randint(0, 6)
        age = rng.uniform(0.5, 5.0) if j < n_active else rng.uniform(60, 21600)
        rel = f"src/{rng.choice(WORDS)}/{rng.choice(WORDS)}-{j}.md"
        out[ln]["files"][f"D:/dev/{repo}/{rel}"] = {
            "read": read, "edit": edit, "write": int(edit == 0), "t": epoch - age, "repo": repo, "in_repo": True,
            "dirty": j % 3 == 0, "rel": rel}
        c = out[ln]["counts"]
        c["read"] += read
        c["edit"] += edit
    for ln in lanes:
        out[ln]["files_touched"] = len(out[ln]["files"])
        out[ln]["last_activity_epoch"] = max([f["t"] for f in out[ln]["files"].values()] or [epoch - 3600])
    return out


def swap_fleet(msg, board_at):
    """A server message with its fleet board replaced by `board_at(server_epoch)`; anything else unchanged. The isolated
    server's own board is empty (no registry), so the page would draw no fleet; its pushes are swapped as they pass,
    each with ages taken from that push's own clock."""
    if not isinstance(msg, str) or "lane_activity" not in msg:
        return msg
    try:
        o = json.loads(msg)
    except ValueError:
        return msg
    if o.get("type") == "lane_activity":
        o["lanes"] = board_at(float(o.get("server_epoch") or time.time()))
    elif isinstance(o.get("lane_activity"), dict):
        la = o["lane_activity"]
        la["lanes"] = board_at(float(la.get("server_epoch") or time.time()))
    else:
        return msg
    return json.dumps(o)


# ---- what is measured -----------------------------------------------------------------------------------------------

DOM_COUNT = """() => {
  const key = (el) => { for (let e = el; e && e.nodeType === 1; e = e.parentElement) if (e.id) return '#' + e.id;
                        return el && el.tagName ? el.tagName.toLowerCase() : '?'; };
  const out = {};
  for (const e of document.querySelectorAll('*')) { const k = key(e.parentElement || e); out[k] = (out[k] || 0) + 1; }
  return out;
}"""
DOM_WATCH = """() => {
  const key = (el) => { for (let e = el; e && e.nodeType === 1; e = e.parentElement) if (e.id) return '#' + e.id;
                        return el && el.tagName ? el.tagName.toLowerCase() : '?'; };
  window.__ppDom = { added: {}, removed: {} };
  new MutationObserver((ms) => { for (const m of ms) { const k = key(m.target);
    if (m.addedNodes.length) window.__ppDom.added[k] = (window.__ppDom.added[k] || 0) + m.addedNodes.length;
    if (m.removedNodes.length) window.__ppDom.removed[k] = (window.__ppDom.removed[k] || 0) + m.removedNodes.length; }
  }).observe(document, { subtree: true, childList: true });
}"""
LEVEL_NOISE = """() => {
  const s = window.cbShell && window.cbShell.state;
  if (!s) return "no cbShell.state";
  s.running = true; s.channelOpen = true;
  setInterval(() => { s.levelTarget = 0.03 + Math.random() * 0.17; }, 40);
  return "feeding";
}"""
FAKE_TURNS = """([n, gap, lane, words]) => {
  const d = window.__voiceTunnel;
  if (!d || !d.deliver) return "no diag.deliver";
  let i = 0;
  const t = setInterval(() => {
    if (i >= n) { clearInterval(t); return; }
    const text = Array.from({length: 9}, (_, k) => words[(i * 7 + k * 3) % words.length]).join(" ");
    d.deliver({type: "turn", id: 900000 + i, text, addressed: true, lane, final: true});
    i++;
  }, gap);
  return "pushing " + n + " every " + gap + " ms";
}"""
LIBS_IN = "() => !!(window.CB_CANVAS_UP && window.mermaid && window.vegaEmbed && window.marked)"


def dom_counts(page) -> dict:
    """{frame url: {container: live nodes}} for every frame that answers (a sandboxed one may not)."""
    out = {}
    for f in page.frames:
        try:
            out[f.url.split("?")[0][-50:] or "about:blank"] = f.evaluate(DOM_COUNT)
        except Exception:  # noqa: BLE001 — a frame gone or refusing: left out, not guessed
            pass
    return out


def dom_diff(a: dict, b: dict, top: int = 15) -> list[dict]:
    """Containers whose live node count changed, biggest change first."""
    rows = []
    for fu in set(a) | set(b):
        for k in set(a.get(fu, {})) | set(b.get(fu, {})):
            d = b.get(fu, {}).get(k, 0) - a.get(fu, {}).get(k, 0)
            if d:
                rows.append({"frame": fu, "container": k, "start": a.get(fu, {}).get(k, 0), "change": d})
    return sorted(rows, key=lambda r: -abs(r["change"]))[:top]


def renderer_private_mb(browser_pids: list[int]) -> float | None:
    """Private memory of the browser's renderer processes, MB (what Task Manager shows for a tab); None off Windows."""
    import psutil
    total, seen = 0, False
    for bp in browser_pids:
        try:
            kids = psutil.Process(bp).children(recursive=True)
        except psutil.Error:
            continue
        for k in kids:
            try:
                if "--type=renderer" in " ".join(k.cmdline()):
                    total += getattr(k.memory_info(), "private", 0)
                    seen = True
            except psutil.Error:
                pass
    return round(total / 2**20, 1) if seen else None


def memory_report(page, cdp, started: list[int], top: int = 12) -> dict:
    """After the measure (a forced collection would touch the CPU numbers): the JS heap after a collection, the live
    DOM node count, the renderer's private memory, and the containers holding the most elements, every frame."""
    try:
        cdp.send("HeapProfiler.enable")
        cdp.send("HeapProfiler.collectGarbage")
    except Exception:  # noqa: BLE001 — a heap number without the collection is still a number; say so
        pass
    m = {x["name"]: x["value"] for x in cdp.send("Performance.getMetrics")["metrics"]}
    holders = []
    for fu, counts in dom_counts(page).items():
        for k, n in counts.items():
            holders.append({"frame": fu, "container": k, "elements": n})
    holders.sort(key=lambda r: -r["elements"])
    return {"js_heap_used_mb": round(m.get("JSHeapUsedSize", 0) / 2**20, 1),
            "js_heap_total_mb": round(m.get("JSHeapTotalSize", 0) / 2**20, 1),
            "dom_nodes": int(m.get("Nodes", 0)), "elements": sum(h["elements"] for h in holders),
            "renderer_private_mb": renderer_private_mb(started), "top_holders": holders[:top]}


def self_times(profile: dict, top: int = 25) -> list[dict]:
    """The CPU profile's functions by self time, ms: each sample charges the node it landed on for its time delta."""
    nodes = {n["id"]: n for n in profile.get("nodes", [])}
    ms: collections.Counter = collections.Counter()
    for nid, dt in zip(profile.get("samples", []), profile.get("timeDeltas", []), strict=False):
        n = nodes.get(nid)
        if n is None:
            continue
        cf = n.get("callFrame", {})
        url = cf.get("url", "").split("?")[0].rsplit("/", 1)[-1]
        ms[(cf.get("functionName") or "(anonymous)", url, cf.get("lineNumber", -1) + 1)] += dt / 1000.0
    total = sum(ms.values()) or 1.0
    return [{"function": f, "file": u, "line": ln, "ms": round(v, 1), "pct": round(100 * v / total, 1)}
            for (f, u, ln), v in ms.most_common(top)]


def block_colony(ctx, blocked: collections.Counter) -> None:
    """Refuse every request AND WebSocket to the colony: /tni/ on any host, and TNI's port on every local name."""
    def abort(route):
        blocked[route.request.url.split("?")[0][:80]] += 1
        route.abort()

    def refuse_ws(ws):
        blocked[ws.url.split("?")[0][:80]] += 1
        ws.close()
    ctx.route("**/tni/**", abort)
    ctx.route_web_socket("**/tni/**", refuse_ws)
    for host in TNI_HOSTS:
        ctx.route(f"**://{host}:8790/**", abort)
        ctx.route_web_socket(f"ws://{host}:8790/**", refuse_ws)


def scenario_of(a: Any) -> str:
    """The run's name in the baseline: --scenario, else its flags (lane, fleet, turns, noise, seconds, mode). PURE."""
    if getattr(a, "scenario", ""):
        return a.scenario
    return (f"fleet={a.fake_fleet or '-'} turns={a.fake_turns} transcript={a.fake_transcript} "
            f"noise={int(bool(a.level_noise))} s={a.seconds} {'dom' if a.dom else 'cpu'}")


def baseline_numbers(report: dict) -> dict:
    """The numbers tracked against the baseline: CPU, frame times, the JS heap's slope, and the heap's growth. PURE."""
    ps, ft, hd = report.get("per_second") or {}, report.get("frame_times") or {}, report.get("heap_diff") or {}
    return {"task_s_per_s": ps.get("TaskDuration"), "script_s_per_s": ps.get("ScriptDuration"),
            "frame_p50_ms": ft.get("p50_ms"), "frame_p95_ms": ft.get("p95_ms"), "frames": ft.get("frames"),
            "js_heap_mb_per_min": report.get("js_heap_mb_per_min"),
            "heap_grew_bytes": hd.get("self_size_bytes") if hd else None}


def baseline_report(a: Any, report: dict, path: str | None = None) -> dict:
    """This run against the baseline for its scenario (never a failure), and accepted as the new one on
    --update-baseline. The baseline holds this rig's made-up-data numbers only."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import soakmeasure
    path = path or soakmeasure.BASELINE
    nums, scen, cpu = baseline_numbers(report), scenario_of(a), report.get("machine_cpu_pct_during")
    out = soakmeasure.compare(nums, "pageprofile", scen, cpu, soakmeasure.load_baseline(path))
    if getattr(a, "update_baseline", False):
        soakmeasure.update_baseline(nums, "pageprofile", scen, cpu, time.strftime("%Y-%m-%dT%H:%M:%S"), path)
        out["updated"] = True
    return out


# ---- the run --------------------------------------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session-dir", required=True, help="a scratch folder holding main.canvas/<lane> (never the live one)")
    ap.add_argument("--lane", default="magnus")
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--port", type=int, default=0, help="the isolated server's port (default: a free one)")
    ap.add_argument("--out", default="")
    ap.add_argument("--settle", type=int, default=20, help="seconds after the libraries are in, before measuring")
    ap.add_argument("--dom", action="store_true", help="count live nodes per container instead of a CPU profile")
    ap.add_argument("--level-noise", action="store_true", help="feed the mic level room-noise values every 40 ms")
    ap.add_argument("--fake-transcript", type=int, default=0, help="write this many MADE-UP turn rows first")
    ap.add_argument("--fake-turns", type=int, default=0, help="push this many made-up turns during the measure")
    ap.add_argument("--fake-fleet", default="", help="LANES,FILES[,ACTIVE]: a made-up fleet board swapped into the "
                    "server's pushes (ACTIVE files touched in the last seconds; default 0, a fleet at rest)")
    ap.add_argument("--cpu-gate", type=float, default=0, help="refuse to start while total CPU (a 3 s read) is at or "
                    "over this percent: he is working on this machine")
    ap.add_argument("--heap-diff", action="store_true", help="a heap snapshot at the measure's start and end, the JS "
                    "heap each minute, and what grew between them by name (soakmeasure; heapsummary.diff)")
    ap.add_argument("--scenario", default="", help="this run's name in the baseline (default: from its flags)")
    ap.add_argument("--update-baseline", action="store_true", help="accept this run's numbers as the baseline for its "
                    "scenario (scripts/perf_baseline.json: rig numbers only)")
    a = ap.parse_args()
    if a.cpu_gate:
        import psutil as _ps
        busy = _ps.cpu_percent(interval=3)
        if busy >= a.cpu_gate:
            print(json.dumps({"error": f"refused: total CPU {busy:.0f} pct, at or over the {a.cpu_gate:g} pct gate"}))
            return 2
    fleet_spec = [int(x) for x in a.fake_fleet.split(",")] if a.fake_fleet else []
    if fleet_spec and not (2 <= len(fleet_spec) <= 3 and fleet_spec[0] > 0 and fleet_spec[1] >= 0):
        print(json.dumps({"error": "refused: --fake-fleet is LANES,FILES[,ACTIVE]"}))
        return 2
    sdir = os.path.abspath(a.session_dir)
    a.port = a.port or free_port()
    why = preflight(sdir, a.lane, a.port, live_sessions_dir())
    if not why and port_in_use(a.port):
        why = f"refused: port {a.port} is already in use, so a /health answer would come from another server"
    if why:
        print(json.dumps({"error": why}))
        return 2
    bound = bind_children_to_me()            # before the server and the browser: they die with this process

    import psutil
    from playwright.sync_api import sync_playwright
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import browser_low  # noqa: E402
    import harness_voice
    import heapsummary  # noqa: E402
    import soakmeasure  # noqa: E402

    out = a.out or sdir
    os.makedirs(out, exist_ok=True)
    env = dict(os.environ, COMMAND_BRIDGE_DIR=sdir, **harness_voice.env(),
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"), COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H="0")
    base = f"http://127.0.0.1:{a.port}"
    started: list[int] = []
    server = None
    stop = threading.Event()

    def kill_all() -> None:
        for pid in started:
            try:
                p = psutil.Process(pid)
                for c in p.children(recursive=True):
                    c.kill()
                p.kill()
            except psutil.Error:
                pass

    def hard_stop() -> None:
        if not stop.wait(a.seconds + a.settle + 100):
            print(json.dumps({"error": "hard stop: killed the run"}), flush=True)
            kill_all()
            os._exit(3)
    threading.Thread(target=hard_stop, daemon=True).start()

    def family() -> set[int]:
        """The server this run started and every process under it."""
        if server is None:
            return set()
        try:
            return {server.pid} | {c.pid for c in psutil.Process(server.pid).children(recursive=True)}
        except psutil.Error:
            return {server.pid}

    def cli(*args: str) -> str:
        # ONLY AT OUR SERVER: the CLI finds its server through the runtime file, so it is checked first, every call.
        # The server answers /health a moment before it writes that file, so the first call waits up to 10 s for it.
        t0 = time.time()
        while server is not None and not runtime_is_ours(sdir, a.port, family()) and time.time() - t0 < 10:
            time.sleep(0.25)
        if server is None or not runtime_is_ours(sdir, a.port, family()):
            raise RuntimeError("the scratch runtime file does not name this run's server: no CLI call made")
        return subprocess.run([sys.executable, RUN, *args], capture_output=True, text=True, env=env, timeout=60).stdout

    report: dict = {"lane": a.lane, "seconds": a.seconds, "port": a.port, "children_die_with_run": bound}
    try:
        if a.fake_transcript:
            report["fake_transcript_bytes"] = write_fake_transcript(sdir, a.fake_transcript, a.lane)
        log = open(os.path.join(sdir, "serve.log"), "ab")
        server = subprocess.Popen([sys.executable, RUN, "serve", "--port", str(a.port), "--token", TOKEN],
                                  stdout=log, stderr=subprocess.STDOUT, env=env)
        started.append(server.pid)
        psutil.Process(server.pid).nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
        for _ in range(120):
            if server.poll() is not None:
                break                                        # ours is gone: whatever answers now is not ours
            try:
                urllib.request.urlopen(f"{base}/health", timeout=2)
                break
            except Exception:  # noqa: BLE001 — not up yet
                time.sleep(0.5)
        # OURS, AND STILL RUNNING: a /health answer proves only that SOMETHING listens on the port
        if server.poll() is not None:
            raise RuntimeError(f"the isolated server exited (port {a.port} taken?): see {sdir}/serve.log")
        cli("lane", "add", a.lane)
        if fleet_spec:
            for ln in fake_lanes(fleet_spec[0]):             # its agents exist as lanes, so the page draws their cards
                cli("lane", "add", ln)
        cli("lane", "switch", a.lane)
        with sync_playwright() as p:
            b = browser_low.launch(p, args=["--disable-site-isolation-trials",
                                            "--disable-features=IsolateOrigins,site-per-process"])
            started.extend(r["pid"] for r in browser_low.priorities() if r["type"] == "browser")
            ctx = b.new_context(viewport={"width": 1440, "height": 900})
            ctx.add_init_script(soakmeasure.FRAME_TIMES)     # the page's own frames, timed (never a loop of ours)
            blocked: collections.Counter = collections.Counter()
            block_colony(ctx, blocked)
            if fleet_spec:
                lanes_n, files_n, active_n = (fleet_spec + [0])[:3]
                swapped = collections.Counter()

                def board_at(epoch: float) -> dict:
                    swapped["pushes"] += 1
                    return fake_board(lanes_n, files_n, active_n, epoch)

                def via_ours(ws):                            # ONLY OUR SERVER'S /ws: the route is on its own port
                    srv = ws.connect_to_server()
                    srv.on_message(lambda m: ws.send(swap_fleet(m, board_at)))
                ctx.route_web_socket(f"ws://127.0.0.1:{a.port}/ws**", via_ours)
                report["fake_fleet"] = {"lanes": lanes_n, "files": files_n, "active": active_n, "swapped": swapped}
            page = ctx.new_page()
            frames: collections.Counter = collections.Counter()

            def on_ws(ws):
                u = ws.url.split("?")[0][-40:]
                ws.on("framereceived", lambda _f: frames.update([("in", u)]))
                ws.on("framesent", lambda _f: frames.update([("out", u)]))
            page.on("websocket", on_ws)
            requests: collections.Counter = collections.Counter()
            page.on("request", lambda r: requests.update([r.url.split("?")[0][-60:]]))
            page.goto(f"{base}/?token={TOKEN}", wait_until="load")
            cli("canvas", "open", "--lane", a.lane)
            libs_at = None
            t0 = time.time()
            while time.time() - t0 < 60:
                cf = next((f for f in page.frames if f.url.split("?")[0].endswith("/canvas")), None)
                try:
                    if cf and cf.evaluate(LIBS_IN):
                        libs_at = round(time.time() - t0, 1)
                        break
                except Exception:  # noqa: BLE001 — the frame still navigating
                    pass
                page.wait_for_timeout(1000)
            report["libs_ready_s"] = libs_at
            if libs_at is None:
                raise RuntimeError("the canvas never had its libraries within 60 s: nothing measured")
            page.wait_for_timeout(a.settle * 1000)
            cdp = ctx.new_cdp_session(page)
            cdp.send("Performance.enable")
            if a.level_noise:
                report["level_noise"] = page.evaluate(LEVEL_NOISE)
                page.wait_for_timeout(2000)
            if a.fake_turns:
                gap_ms = max(50, int(a.seconds * 1000 / a.fake_turns))
                report["fake_turns"] = page.evaluate(FAKE_TURNS, [a.fake_turns, gap_ms, a.lane, list(WORDS)])
            frames.clear()
            requests.clear()
            heap_at: list[tuple[float, float]] = []
            if a.heap_diff:                                  # before the CPU window: a snapshot collects garbage first
                report["heap_before_bytes"] = soakmeasure.heap_snapshot(cdp, os.path.join(out, "before.heapsnapshot"))
            soakmeasure.read_frames(page)                    # the frames before the measure are not its own
            c0: dict = {}
            if a.dom:
                cdp.send("HeapProfiler.enable")
                cdp.send("HeapProfiler.collectGarbage")
                c0 = dom_counts(page)
                for f in page.frames:
                    try:
                        f.evaluate(DOM_WATCH)
                    except Exception:  # noqa: BLE001
                        pass
            else:
                cdp.send("Profiler.enable")
                cdp.send("Profiler.setSamplingInterval", {"interval": 1000})
                cdp.send("Profiler.start")
            m0 = {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}
            psutil.cpu_percent(interval=None)                # starts the machine-wide CPU window
            heap_at.append((0.0, m0.get("JSHeapUsedSize", 0) / 2**20))
            left = a.seconds
            while left > 0:                                  # the JS heap each minute, for its slope (no collection)
                step = min(60, left)
                page.wait_for_timeout(step * 1000)
                left -= step
                mm = {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}
                heap_at.append(((a.seconds - left) / 60, mm.get("JSHeapUsedSize", 0) / 2**20))
            report["machine_cpu_pct_during"] = psutil.cpu_percent(interval=None)
            m1 = {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}
            report["per_second"] = {k: round((m1.get(k, 0) - m0.get(k, 0)) / a.seconds, 3) for k in METRICS}
            report["frame_times"] = soakmeasure.read_frames(page)
            report["js_heap_mb_by_min"] = [[round(x, 2), round(y, 1)] for x, y in heap_at]
            report["js_heap_mb_per_min"] = soakmeasure.slope(heap_at)
            report["socket_messages"] = {f"{d} {u}": n for (d, u), n in frames.most_common(10)}
            report["requests"] = dict(requests.most_common(15))
            if a.dom:
                cdp.send("HeapProfiler.collectGarbage")
                c1 = dom_counts(page)
                churn = {}
                for f in page.frames:
                    try:
                        w = f.evaluate("() => window.__ppDom || null")
                    except Exception:  # noqa: BLE001
                        w = None
                    if w and (w["added"] or w["removed"]):
                        add, rem = dict(w["added"]), dict(w["removed"])
                        churn[f.url.split("?")[0][-50:] or "about:blank"] = {
                            k: [add.get(k, 0), rem.get(k, 0)]
                            for k in sorted(set(add) | set(rem), key=lambda k: -(add.get(k, 0) + rem.get(k, 0)))[:10]}
                report.update({"live_nodes": {"start": sum(sum(v.values()) for v in c0.values()),
                                              "end": sum(sum(v.values()) for v in c1.values())},
                               "changed_containers": dom_diff(c0, c1), "churn_added_removed": churn})
            else:
                prof = cdp.send("Profiler.stop")["profile"]
                path = os.path.join(out, "profile.cpuprofile")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(prof, f)
                report.update({"top_self_ms": self_times(prof), "profile": path})
            report["memory"] = memory_report(page, cdp, started)
            if a.heap_diff:                                  # what grew over the measure, by name (allowlisted)
                after = os.path.join(out, "after.heapsnapshot")
                report["heap_after_bytes"] = soakmeasure.heap_snapshot(cdp, after)
                report["heap_diff"] = heapsummary.diff(os.path.join(out, "before.heapsnapshot"), after, 15)
            report.update({"frames_on_page": len(page.frames), "blocked_colony": dict(blocked)})
            report["baseline"] = baseline_report(a, report)
            b.close()
    except Exception as exc:  # noqa: BLE001 — the report says what broke; the cleanup below runs either way
        report["error"] = str(exc)[:300]
    finally:
        # STOPPED BY ITS PID, NEVER BY THE CLI: `stop` finds its server through a file, and that file could name his.
        if server is not None:
            ours = family()                                  # read before it goes: the file names the child
            started.extend(p for p in ours if p not in started)
            try:
                server.terminate()
                server.wait(timeout=20)
            except (subprocess.TimeoutExpired, OSError):
                pass
            if runtime_is_ours(sdir, a.port, ours):
                os.remove(os.path.join(sdir, "main.server.json"))   # ours, so the next run's preflight passes
        kill_all()
        stop.set()
        time.sleep(1)
        report["left_running"] = [pid for pid in started if psutil.pid_exists(pid)
                                  and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE]
    print(json.dumps(report, indent=1))
    return 1 if report.get("error") or report["left_running"] else 0


if __name__ == "__main__":
    sys.exit(main())
