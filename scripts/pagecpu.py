"""PAGE CPU: how much CPU the Command Bridge page costs while it sits open, and which part of it pays.

JJ's Chrome task manager: the Command Bridge tab at 100-109% of a core and 2.07 GB with only a
markdown frame up (TNI was drawing inside the tab too, through the /tni/ proxy, so that core was both). vela:
"measure the CB page cost with no TNI view open, in an away window, then profile if it is still high."

    python scripts/pagecpu.py [--mock meeting] [--seconds 20] [--warm 5] [--variants baseline,no-glass,...]
    python scripts/pagecpu.py --url http://127.0.0.1:8799/?token=probe   (an isolated serve, a frame loaded)

Each VARIANT reloads the page with one suspect switched off (an init script and a stylesheet injected before the
page's own code), waits `--warm` seconds, then measures over `--seconds`:
  main_thread   the renderer's main-thread busy share (CDP Performance.getMetrics: TaskDuration over wall time),
                split into script, style recalc and layout
  processes     the CPU every Chromium process used (psutil, renderer and GPU included: a backdrop blur is rastered
                outside the main thread), as a share of one core
The suspects (read from web/index.html and web/shell.html, unmeasured until this runs):
  no-level      drop the every-frame write of `--level` on the document root (paint(): the orb reads it)
  no-glass      backdrop-filter off everywhere (the glass bars blur whatever changes under them)
  no-css-anim   CSS animations off (a busy lane's pulse, the scan sweep, the brief blink)
  all-off       all three
One JSON object out. ⚠ Headless Chromium composites in software, so the GPU share here is not his GPU's.

SAFE DURING A LIVE SESSION by default: with `--mock` (the default) the page is served by a plain http.server on an
ephemeral port and no command-bridge server is started or contacted (the lanestrip.py pattern). `--url` reads what you
point it at: point it only at an isolated serve. Still a browser run: it waits for the lead's go like any other.
"""
from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import socketserver
import sys
import threading
import time
from typing import Any

import browser_low

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(REPO, "command_bridge", "web")
LIVE_PORT = 8765

# The page's socket and fetches, stubbed so a mock page never reaches a server (lanestrip.py's STUB).
STUB = """
window.WebSocket = function () { this.readyState = 0; this.send = function () {}; this.close = function () {}; };
window.fetch = function () { return Promise.resolve({ ok: true, json: () => Promise.resolve({}) }); };
window.EventSource = function () { this.close = function () {}; this.addEventListener = function () {}; };
"""

NO_LEVEL = """
(() => {
  const set = CSSStyleDeclaration.prototype.setProperty;
  CSSStyleDeclaration.prototype.setProperty = function (name, ...rest) {
    if (name === "--level") return;          // the suspect: a root custom property rewritten every frame
    return set.call(this, name, ...rest);
  };
})();
"""
NO_GLASS = "*, *::before, *::after { backdrop-filter: none !important; -webkit-backdrop-filter: none !important; }"
NO_CSS_ANIM = "*, *::before, *::after { animation: none !important; }"

# --profile: count every frame callback and timer the page fires, by the callback's name, from the moment the window
# opens (`__pcReset`). The callback's own name, else the first line of its source, so an anonymous arrow still reads.
COUNTERS = """
(() => {
  const c = window.__pc = { raf: {}, interval: {}, timeout: {} };
  const key = (fn) => (fn && (fn.name || String(fn).split("\\n")[0].slice(0, 80))) || "?";
  const bump = (kind, fn) => { const k = key(fn); c[kind][k] = (c[kind][k] || 0) + 1; };
  const raf = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = (fn) => raf((t) => { bump("raf", fn); return fn(t); });
  const si = window.setInterval.bind(window), st = window.setTimeout.bind(window);
  window.setInterval = (fn, ms, ...a) => si(typeof fn === "function" ? (...x) => { bump("interval", fn); return fn(...x); } : fn, ms, ...a);
  window.setTimeout = (fn, ms, ...a) => st(typeof fn === "function" ? (...x) => { bump("timeout", fn); return fn(...x); } : fn, ms, ...a);
  window.__pcReset = () => { c.raf = {}; c.interval = {}; c.timeout = {}; };
})();
"""
# Every animation running at the end of the window: CSS animations and transitions, and the element they run on.
ANIMATIONS = """
() => document.getAnimations().filter(a => a.playState === "running").map(a => {
  const t = a.effect && a.effect.target;
  const who = t ? (t.id ? "#" + t.id : (t.tagName || "").toLowerCase() + (t.classList && t.classList.length ? "." + [...t.classList].slice(0, 3).join(".") : "")) : "?";
  return { name: a.animationName || a.transitionProperty || a.constructor.name, target: who,
           infinite: !!(a.effect && a.effect.getTiming && a.effect.getTiming().iterations === Infinity) };
})
"""


def profile_top(profile: dict, n: int = 15) -> dict[str, Any]:
    """A CDP Profiler profile reduced to where the samples fell: {total_ms, by_kind (idle, program, gc, js), top: the n
    JS functions by self time, [{fn, where, ms}]}. Self time is each sample's following time delta, credited to the
    node it landed on. PURE."""
    nodes = {nd["id"]: nd for nd in profile.get("nodes") or []}
    samples, deltas = profile.get("samples") or [], profile.get("timeDeltas") or []
    self_us: dict[int, float] = {}
    for i, nid in enumerate(samples):
        dt = deltas[i + 1] if i + 1 < len(deltas) else 0
        self_us[nid] = self_us.get(nid, 0.0) + max(0, dt)
    special = {"(idle)": "idle", "(program)": "program", "(garbage collector)": "gc", "(root)": "program"}
    by_kind = {"idle": 0.0, "program": 0.0, "gc": 0.0, "js": 0.0}
    fns: dict[tuple[str, str], float] = {}
    for nid, us in self_us.items():
        cf = (nodes.get(nid) or {}).get("callFrame") or {}
        name = cf.get("functionName") or "(anonymous)"
        kind = special.get(name)
        if kind:
            by_kind[kind] += us
            continue
        by_kind["js"] += us
        url = (cf.get("url") or "").rsplit("/", 1)[-1].split("?")[0] or "?"
        where = f"{url}:{int(cf.get('lineNumber', -1)) + 1}"
        fns[(name, where)] = fns.get((name, where), 0.0) + us
    top = sorted(fns.items(), key=lambda kv: -kv[1])[:n]
    return {"total_ms": round(sum(self_us.values()) / 1000, 1),
            "by_kind": {k: round(v / 1000, 1) for k, v in by_kind.items()},
            "top": [{"fn": f, "where": w, "ms": round(us / 1000, 1)} for (f, w), us in top]}


def per_second(counts: dict[str, int], seconds: float, n: int = 12) -> list[dict[str, Any]]:
    """{callback: fires} as the n busiest, per second. PURE."""
    if seconds <= 0:
        raise ValueError("seconds must be positive")
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:n]
    return [{"fn": k, "per_s": round(v / seconds, 1)} for k, v in top]


VARIANTS: dict[str, dict[str, list[str]]] = {
    "baseline": {"js": [], "css": []},
    "no-level": {"js": [NO_LEVEL], "css": []},
    "no-glass": {"js": [], "css": [NO_GLASS]},
    "no-css-anim": {"js": [], "css": [NO_CSS_ANIM]},
    "all-off": {"js": [NO_LEVEL], "css": [NO_GLASS, NO_CSS_ANIM]},
}


def metric(metrics: list[dict], name: str) -> float:
    """One value out of CDP Performance.getMetrics' `metrics` list (0.0 when absent)."""
    return next((float(m.get("value") or 0) for m in metrics if m.get("name") == name), 0.0)


def main_thread_share(m0: list[dict], m1: list[dict], wall_s: float) -> dict[str, float]:
    """The renderer main thread's busy share between two getMetrics samples `wall_s` apart, and its split. PURE."""
    if wall_s <= 0:
        raise ValueError("wall_s must be positive")
    d = {k: max(0.0, metric(m1, k) - metric(m0, k))
         for k in ("TaskDuration", "ScriptDuration", "RecalcStyleDuration", "LayoutDuration")}
    return {"busy": round(d["TaskDuration"] / wall_s, 3), "script": round(d["ScriptDuration"] / wall_s, 3),
            "style": round(d["RecalcStyleDuration"] / wall_s, 3), "layout": round(d["LayoutDuration"] / wall_s, 3)}


def process_share(cpu0: dict[int, float], cpu1: dict[int, float], wall_s: float) -> float:
    """Cores' worth of CPU the browser's processes used between two samples ({pid: user+system s}); a process born
    in between counts from 0, one gone counts what it had. PURE."""
    if wall_s <= 0:
        raise ValueError("wall_s must be positive")
    used = sum(max(0.0, cpu1.get(p, 0.0) - cpu0.get(p, 0.0)) for p in cpu1)
    return round(used / wall_s, 3)


def browser_cpu(ps: Any, root_pid: int | None) -> dict[int, float]:
    """{pid: cpu seconds} for the browser process and everything under it."""
    if not root_pid:
        return {}
    try:
        root = ps.Process(root_pid)
        procs = [root, *root.children(recursive=True)]
    except Exception:                                     # noqa: BLE001 — gone: nothing to count
        return {}
    out = {}
    for p in procs:
        try:
            t = p.cpu_times()
            out[p.pid] = float(t.user + t.system)
        except Exception:                                 # noqa: BLE001
            pass
    return out


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:   # noqa: A002 — the base class's own name
        pass


def serve(root: str) -> tuple[socketserver.TCPServer, int]:
    httpd = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=root))
    port = httpd.server_address[1]
    if port == LIVE_PORT:
        raise SystemExit("the OS handed out the live server's port; refusing to bind it")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def measure(browser: Any, url: str, variant: dict[str, list[str]], warm_s: float, seconds: float, mock: bool,
            ps: Any, browser_pid: int | None, profile: bool = False) -> dict[str, Any]:
    ctx = browser.new_context(viewport={"width": 1600, "height": 900})
    try:
        page = ctx.new_page()
        if mock:
            page.add_init_script(STUB)
        if profile:
            page.add_init_script(COUNTERS)
        for js in variant["js"]:
            page.add_init_script(js)
        page.goto(url, wait_until="load")
        for css in variant["css"]:
            page.add_style_tag(content=css)
        cdp = ctx.new_cdp_session(page)
        cdp.send("Performance.enable")
        time.sleep(warm_s)
        if profile:
            cdp.send("Profiler.enable")
            cdp.send("Profiler.setSamplingInterval", {"interval": 500})
            page.evaluate("window.__pcReset && window.__pcReset()")
            cdp.send("Profiler.start")
        m0, c0, t0 = cdp.send("Performance.getMetrics")["metrics"], browser_cpu(ps, browser_pid), time.monotonic()
        time.sleep(seconds)
        m1, c1, t1 = cdp.send("Performance.getMetrics")["metrics"], browser_cpu(ps, browser_pid), time.monotonic()
        out = {"main_thread": main_thread_share(m0, m1, t1 - t0), "processes": process_share(c0, c1, t1 - t0),
               "js_heap_mb": round(metric(m1, "JSHeapUsedSize") / 2**20, 1), "nodes": int(metric(m1, "Nodes"))}
        if profile:
            prof = cdp.send("Profiler.stop")["profile"]
            counts = page.evaluate("window.__pc || {raf: {}, interval: {}, timeout: {}}")
            out["profile"] = {"js": profile_top(prof),
                              **{k: per_second(counts.get(k) or {}, t1 - t0) for k in ("raf", "interval", "timeout")},
                              "animations": page.evaluate(ANIMATIONS)}
        return out
    finally:
        ctx.close()


def _get_json(url: str) -> dict | None:
    """GET `url` as JSON, no proxy, a short deadline; None when it doesn't answer with JSON."""
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=3) as r:
            doc = json.loads(r.read())
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def live_session_dirs() -> list[str]:
    """Where a live server's runtime files are: this checkout's sessions/ and the MAIN checkout's (his server runs from
    the main checkout, and this script is usually run from a worktree, whose sessions/ is its own)."""
    import subprocess
    dirs = [os.path.join(REPO, "sessions")]
    try:
        common = subprocess.run(["git", "-C", REPO, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
        if common:
            dirs.append(os.path.join(os.path.dirname(common), "sessions"))
    except Exception:
        pass
    return list(dict.fromkeys(os.path.normcase(os.path.abspath(d)) for d in dirs))


def live_runtimes(dirs: list[str]) -> list[dict]:
    """Every runtime file (`<session>.server.json`) in `dirs`: where a server listens and its token."""
    out = []
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if n.endswith(".server.json"):
                try:
                    with open(os.path.join(d, n), encoding="utf-8") as fh:
                        rt = json.load(fh)
                except (OSError, ValueError):
                    continue
                if isinstance(rt, dict):
                    out.append(rt)
    return out


def live_reason(url: str, runtimes: list[dict], get=_get_json) -> str | None:
    """Why `url` must not be measured, or None when it is shown to be another server. HIS LIVE SERVER IS KNOWN BY WHAT
    IT IS, NEVER BY ITS ADDRESS: his https front, `localhost` or a LAN address reach it as well as 127.0.0.1:8765. So
    the URL's token is checked against every live runtime file's, and the URL's own /health against the live server's
    `server_id` (/health names its server only to a direct local caller); a server that can't be identified is refused
    too, because "can't tell" is not "not his", and so is any URL when no runtime file was found at all."""
    from urllib.parse import parse_qs, urlsplit
    if not runtimes:
        # FAILS CLOSED: with no runtime file there is nothing to tell his server from another (an export with no .git,
        # sessions/ somewhere else), and a server that names itself would pass as not his
        return "no live runtime file was found, so it can't be told apart from his live server (pass --live-sessions)"
    parts = urlsplit(url)
    token = (parse_qs(parts.query).get("token") or [None])[0]
    for rt in runtimes:
        if token and token == rt.get("token"):
            return f"its token is his live server's ({rt.get('session')} session)"
    health = get(f"{parts.scheme}://{parts.netloc}/health")
    if health is None:
        return "it doesn't answer /health, so it can't be told apart from his live server"
    sid = health.get("server_id")
    if not sid:
        return "its /health doesn't say which server it is (not a direct local answer: his https front answers so)"
    for rt in runtimes:
        host = rt.get("host") if rt.get("host") not in (None, "", "0.0.0.0", "::") else "127.0.0.1"
        live = get(f"http://{host}:{rt.get('port')}/health")
        if live and live.get("server_id") == sid:
            return f"it is his live server (the same server_id as the {rt.get('session')} session's)"
    return None


ISOLATED_PORTS = range(8811, 8820)   # the rigs' Command Bridge ports; never his live 8765
ISOLATED_TOKEN = "probe"


HEALTH_TRIES, HEALTH_GAP_S = 120, 0.5   # how long the isolated serve has to answer /health: about a minute


def stop_isolated(proc, timeout_s: float = 20.0) -> None:
    """Stop the isolated serve: terminate (the venv launcher takes its child with it, measured), then kill whatever
    outlives the wait."""
    import subprocess
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def start_isolated(port: int, python: str = sys.executable, lanes: tuple[str, ...] = ("magnus", "worker"),
                   popen=None, opener=None, sleep=time.sleep) -> tuple:
    """A Command Bridge `serve` of this checkout on `port` (ISOLATED_PORTS only): a scratch COMMAND_BRIDGE_DIR, no
    voice, no .env, TNI pointed at a closed port so no TNI view can open, token `probe`, `lanes` added. The page it
    serves is the real one, with its real server behind it: (process, session dir, page url). tnitab's pattern.
    It never returns or raises with the serve still running: a /health that never answers, or any lane add that fails,
    stops the serve and raises, so the next rig on the port neither fails to bind nor measures this one.
    (`popen`, `opener`, `sleep`: the process start, the HTTP call and the wait, a test's in place of the real ones.)"""
    import subprocess
    import tempfile
    import urllib.request
    popen = popen or subprocess.Popen
    opener = opener or urllib.request.urlopen
    if port not in ISOLATED_PORTS:
        raise ValueError(f"port {port} is not a rig port ({ISOLATED_PORTS.start}-{ISOLATED_PORTS.stop - 1})")
    sdir = tempfile.mkdtemp(prefix="command-bridge-pagecpu-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=sdir, COMMAND_BRIDGE_TTS="none",
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"),
               COMMAND_BRIDGE_TNI_URL="http://127.0.0.1:9")            # (discard port: nothing answers, no TNI view)
    log = open(os.path.join(sdir, "serve.log"), "wb")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = popen([python, "-m", "command_bridge", "serve", "--port", str(port), "--token", ISOLATED_TOKEN],
                 cwd=root, stdout=log, stderr=subprocess.STDOUT, env=env)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(HEALTH_TRIES):
            try:
                opener(f"{base}/health", timeout=2)
                break
            except Exception:  # noqa: BLE001 — not up yet
                if proc.poll() is not None:
                    raise RuntimeError(f"the isolated serve exited ({proc.returncode}); see {sdir}/serve.log") from None
                sleep(HEALTH_GAP_S)
        else:
            raise RuntimeError(f"the isolated serve never answered {base}/health in {HEALTH_TRIES * HEALTH_GAP_S:g} s; "
                               f"see {sdir}/serve.log")
        for lane in lanes:
            req = urllib.request.Request(f"{base}/lane?token={ISOLATED_TOKEN}",
                                         data=json.dumps({"action": "add", "name": lane}).encode(),
                                         headers={"Content-Type": "application/json"})
            opener(req, timeout=10)
    except BaseException:
        stop_isolated(proc)
        log.close()
        raise
    return proc, sdir, f"{base}/?token={ISOLATED_TOKEN}"


class Briefer:
    """Briefs posted to a server's /brief every `every_s` while it runs (the page drawing a lane's briefs as they
    come), each a made-up line to `lane`; `sent` and `failed` count them."""

    def __init__(self, base: str, every_s: float, lane: str = "worker", token: str = ISOLATED_TOKEN) -> None:
        self.base, self.every_s, self.lane, self.token = base, every_s, lane, token
        self.sent = self.failed = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="pagecpu-briefer", daemon=True)

    def _run(self) -> None:
        import urllib.request
        n = 0
        while not self._stop.wait(self.every_s):
            n += 1
            body = json.dumps({"text": f"[from rig] made-up brief {n}: a line of progress to draw", "lane": self.lane})
            req = urllib.request.Request(f"{self.base}/brief?token={self.token}", data=body.encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=10).read()
                self.sent += 1
            except Exception:  # noqa: BLE001 — counted, the run goes on
                self.failed += 1

    def start(self) -> Briefer:
        self._thread.start()
        return self

    def stop(self) -> dict[str, float]:
        self._stop.set()
        self._thread.join(15)
        return {"every_s": self.every_s, "sent": self.sent, "failed": self.failed}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--mock", default="meeting", help="a ?mock= scenario, served statically (default meeting)")
    ap.add_argument("--url", default=None, help="measure this URL instead (an ISOLATED serve only)")
    ap.add_argument("--live-sessions", default=None,
                    help="the folder his live server writes its runtime file in (default: this checkout's sessions/ "
                         "and the main checkout's, found through git); with --url, no runtime file found refuses")
    ap.add_argument("--web", default=WEB, help="the web folder to serve with --mock (another worktree's, to compare a fix "
                                               "against this one; default this checkout's command_bridge/web)")
    ap.add_argument("--seconds", type=float, default=20.0)
    ap.add_argument("--warm", type=float, default=5.0)
    ap.add_argument("--variants", default=",".join(VARIANTS), help="comma-separated, from: " + ", ".join(VARIANTS))
    ap.add_argument("--profile", action="store_true", help="also say what ran: JS self time by function, frame "
                    "callbacks and timers per second by callback, and the animations still running")
    ap.add_argument("--serve-isolated", type=int, default=None, metavar="PORT",
                    help="start this checkout's Command Bridge on PORT (8811-8819; scratch dir, no voice, no TNI) and "
                         "measure its real page, the server behind it; stopped at the end")
    ap.add_argument("--briefs-every", type=float, default=None, metavar="S",
                    help="with --serve-isolated: post a made-up brief to a lane every S seconds while measuring")
    a = ap.parse_args(argv)
    if a.briefs_every is not None and a.serve_isolated is None:
        ap.error("--briefs-every needs --serve-isolated (it briefs the server it started, never another)")
    if a.serve_isolated is not None and (a.url or a.serve_isolated not in ISOLATED_PORTS):
        ap.error(f"--serve-isolated takes a port in {ISOLATED_PORTS.start}-{ISOLATED_PORTS.stop - 1}, and no --url")
    names = [v.strip() for v in a.variants.split(",") if v.strip()]
    unknown = [v for v in names if v not in VARIANTS]
    if unknown:
        ap.error(f"unknown variant(s): {', '.join(unknown)}")
    if a.url and f":{LIVE_PORT}" in a.url:
        ap.error(f"refusing port {LIVE_PORT}: that is his live server; point --url at an isolated serve")
    if a.url:
        dirs = [a.live_sessions] if a.live_sessions else live_session_dirs()
        why = live_reason(a.url, live_runtimes(dirs))
        if why:
            ap.error(f"refusing --url: {why}; point it at an isolated serve")
    import psutil
    from playwright.sync_api import sync_playwright

    if not a.url and a.serve_isolated is None and not os.path.isfile(os.path.join(a.web, "index.html")):
        ap.error(f"no index.html in --web {a.web}")
    httpd, url, isolated, briefer = None, a.url, None, None
    out: dict[str, Any] = {}
    # (everything it starts is inside the try, so the finally stops whatever got started, whatever fails after it)
    try:
        if a.serve_isolated is not None:
            isolated = start_isolated(a.serve_isolated)
            url = isolated[2]
            if a.briefs_every:
                briefer = Briefer(f"http://127.0.0.1:{a.serve_isolated}", a.briefs_every).start()
        if not url:
            httpd, port = serve(a.web)
            url = f"http://127.0.0.1:{port}/?mock={a.mock}"
        out.update({"url": url, "web": None if (a.url or isolated) else os.path.abspath(a.web),
                    "seconds": a.seconds, "warm": a.warm, "variants": {},
                    **({"isolated": {"port": a.serve_isolated, "session_dir": isolated[1]}} if isolated else {})})
        with sync_playwright() as pw:
            browser = browser_low.launch(pw)
            try:
                pid = getattr(getattr(browser, "_impl_obj", None), "_browser_process_pid", None)
                if not pid:   # (playwright keeps no public pid: the newest chrome child of this process)
                    kids = [p for p in psutil.Process().children(recursive=True) if "chrom" in p.name().lower()]
                    pid = min(kids, key=lambda p: p.create_time()).pid if kids else None
                for name in names:
                    out["variants"][name] = measure(browser, url, VARIANTS[name], a.warm, a.seconds,
                                                    not (a.url or isolated), psutil, pid, profile=a.profile)
            finally:
                browser.close()
    finally:
        if httpd:
            httpd.shutdown()
        if briefer:
            out["briefs"] = briefer.stop()
        if isolated:
            stop_isolated(isolated[0])
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
