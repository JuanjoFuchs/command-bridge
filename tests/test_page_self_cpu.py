"""The page measures its own CPU and says so once a minute (`page_cpu`), so what the page costs with no TNI view open
is read from his real browser on his real GPU, not from a headless stand-in. What it counts is JavaScript time (its
frame callbacks, and long tasks), a floor on the page's cost: style, layout, paint and compositing are not in it. The
head's scripts run here in node in the page's own order, d3 included; the server handler is driven directly. Light:
no browser, no server."""
import asyncio
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from command_bridge import server

WEB = pathlib.Path(server.WEB_DIR)
INDEX = (WEB / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def head_scripts() -> list[dict]:
    """The head's scripts, in the order the page loads them: inline code, or a vendored file read from disk."""
    head = INDEX[:INDEX.index("</head>")]
    out = []
    for m in re.finditer(r"<script(?: src=\"([^\"]+)\")?>(.*?)</script>", head, re.S):
        if m.group(1):
            out.append({"name": m.group(1), "code": (WEB / m.group(1).lstrip("/")).read_text(encoding="utf-8")})
        else:
            out.append({"name": "inline", "code": m.group(2)})
    return out


def _node(body: str):
    """Run the head's scripts in page order in a node vm whose window queues frames the test fires by hand, then the
    test's own `body` in that same window."""
    runner = """
const vm = require("vm");
const [scripts, body] = JSON.parse(require("fs").readFileSync(0, "utf8"));
let clock = 0;
const frames = [], out = [];
// (a browser's long-task observer, faked: `longTasks([ms, ...])` delivers entries to whatever the page observes with)
class PerformanceObserver {
  constructor(cb) { this.cb = cb; }
  observe(opts) { if (opts && opts.type === "longtask") observers.push(this); }
}
PerformanceObserver.supportedEntryTypes = ["longtask"];
const observers = [];
const ctx = { performance: { now: () => clock }, setTimeout, clearTimeout, setInterval, clearInterval,
              console: { log: (s) => out.push(s) }, requestAnimationFrame: (cb) => frames.push(cb),
              PerformanceObserver, document: { visibilityState: "visible" } };
ctx.window = ctx; ctx.self = ctx;
ctx.longTasks = (ms) => { for (const o of observers) o.cb({ getEntries: () => ms.map((d) => ({ duration: d })) }); };
ctx.fire = (t) => { const due = frames.splice(0); for (const cb of due) cb(t); };
ctx.tick = (ms) => { clock += ms; };
ctx.setClock = (ms) => { clock = ms; };
vm.createContext(ctx);
for (const s of scripts) vm.runInContext(s.code, ctx, { filename: s.name });
vm.runInContext(body, ctx);
// (exit once written: a d3 timer keeps an interval that would hold node open)
process.stdout.write(out.join("\\n"), () => process.exit(0));
"""
    r = subprocess.run(["node", "-e", runner], input=json.dumps([head_scripts(), body]), capture_output=True,
                       text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_the_counter_loads_before_d3_in_the_head():
    names = [s["name"] for s in head_scripts()]
    counter = next(i for i, s in enumerate(head_scripts()) if "window.__cbSelfCpu = api" in s["code"])
    assert counter < names.index("/vendor/d3.min.js")


@needs_node
def test_a_d3_timer_frame_is_counted():
    # (d3 binds requestAnimationFrame when it loads: the fleet's force layout and every transition run on it)
    out = _node("const S = window.__cbSelfCpu;\n"
                "const t = d3.timer(() => { tick(4); t.stop(); });\n"
                "fire(16);\n"
                "console.log(JSON.stringify(S.acc));")
    # (d3 may ask twice for the frame a timer starts in, so callbacks are 1 or more; uncounted, all three are 0)
    assert out["frames"] == 1 and out["callbacks"] >= 1 and out["jsFrameMs"] == 4


@needs_node
def test_a_window_reports_per_second_and_the_colony_share():
    out = _node("const S = window.__cbSelfCpu; console.log(JSON.stringify([S.window({t0: 0, frames: 120,"
                " colonyFrames: 30, callbacks: 360, jsFrameMs: 240, longtasks: 2, longtaskMs: 180}, 60000),"
                " S.window({t0: 0, frames: 0, colonyFrames: 0, callbacks: 0, jsFrameMs: 0, longtasks: 0,"
                " longtaskMs: 0}, 60000)]))")
    assert out[0] == {"window_s": 60, "frames_per_s": 2, "js_frame_ms_per_s": 4, "callbacks_per_s": 6, "longtasks": 2,
                      "longtask_ms_per_s": 3, "colony_share": 0.25}
    assert out[1] is None, "a hidden page that drew nothing and ran nothing has nothing to say"


@needs_node
def test_the_wrapper_counts_frames_once_and_times_every_callback_in_them():
    out = _node(
        # two callbacks in one frame, each taking 3 ms of the page's clock, then one more frame with the colony showing
        "const S = window.__cbSelfCpu;\n"
        "window.requestAnimationFrame(() => tick(3)); window.requestAnimationFrame(() => tick(3));\n"
        "fire(16);\n"
        "S.colony = () => true; window.requestAnimationFrame(() => tick(1)); fire(32);\n"
        "console.log(JSON.stringify(S.acc));")
    assert out["frames"] == 2 and out["callbacks"] == 3 and out["jsFrameMs"] == 7 and out["colonyFrames"] == 1


@needs_node
def test_each_minute_reports_only_its_own_counts():
    # (minute one: 60 frames of 10 ms; minute two: 120 frames of 5 ms; each minute reports only its own)
    out = _node("const S = window.__cbSelfCpu; setClock(0); S.acc.t0 = 0;\n"
                "for (let i = 0; i < 60; i++) { window.requestAnimationFrame(() => tick(10)); fire(i + 1); }\n"
                "const first = S.tick(S.acc, 60000); setClock(60000);\n"
                "for (let i = 0; i < 120; i++) { window.requestAnimationFrame(() => tick(5)); fire(1000 + i); }\n"
                "const second = S.tick(S.acc, 120000);\n"
                "console.log(JSON.stringify([first, second, S.acc.frames, S.acc.t0]));")
    first, second, frames_after, t0_after = out
    assert first["frames_per_s"] == 1.0 and first["js_frame_ms_per_s"] == 10.0
    assert second["window_s"] == 60 and second["frames_per_s"] == 2.0 and second["js_frame_ms_per_s"] == 10.0
    assert frames_after == 0 and t0_after == 120000


@needs_node
def test_a_callback_that_throws_is_still_timed_and_still_throws():
    out = _node("const S = window.__cbSelfCpu;\n"
                "window.requestAnimationFrame(() => { tick(5); throw new Error('x'); });\n"
                "let threw = false; try { fire(16); } catch (_) { threw = true; }\n"
                "console.log(JSON.stringify({threw, ms: S.acc.jsFrameMs, n: S.acc.callbacks}));")
    assert out == {"threw": True, "ms": 5, "n": 1}


@needs_node
def test_each_minute_is_sent_with_its_own_counts_whether_it_showed_and_its_long_tasks():
    # minute one: 60 frames of 10 ms, page showing. Minute two: no frames, two long tasks of 100 ms, page hidden.
    # Minute three: nothing ran, so nothing is sent. The send is the head's own, started as the main script starts it.
    out = _node("const S = window.__cbSelfCpu; const sent = [], every = [];\n"
                "window.setInterval = (fn, ms) => { every.push([fn, ms]); return 1; };\n"
                "setClock(0); S.acc.t0 = 0;\n"
                "S.start((kind, v) => sent.push([kind, v]), false, 60000);\n"
                "const [minute, ms] = every[0];\n"
                "for (let i = 0; i < 60; i++) { window.requestAnimationFrame(() => tick(10)); fire(i + 1); }\n"
                "setClock(60000); minute();\n"
                "document.visibilityState = 'hidden'; longTasks([100, 100]);\n"
                "setClock(120000); minute();\n"
                "setClock(180000); minute();\n"
                "console.log(JSON.stringify({sent, ms, starts: every.length}));")
    assert out["ms"] == 60000 and out["starts"] == 1
    assert out["sent"] == [
        ["page_cpu", {"window_s": 60, "frames_per_s": 1, "js_frame_ms_per_s": 10, "callbacks_per_s": 1, "longtasks": 0,
                      "longtask_ms_per_s": 0, "colony_share": 0, "visible": True, "native": False}],
        ["page_cpu", {"window_s": 60, "frames_per_s": 0, "js_frame_ms_per_s": 0, "callbacks_per_s": 0, "longtasks": 2,
                      "longtask_ms_per_s": 3.3, "colony_share": 0, "visible": False, "native": False}]]


def test_the_page_reports_once_a_minute_only_with_a_shell_and_never_in_a_mock():
    i = INDEX.index('const tellServer = SH ? SH.tellServer')
    block = INDEX[i:i + 900]
    assert 'if (SH && SELF_CPU && !new URLSearchParams(location.search).has("mock"))' in block
    assert "SELF_CPU.start(tellServer, NATIVE, SELF_CPU_EVERY_MS);" in block
    assert "const SELF_CPU_EVERY_MS = 60000;" in INDEX
    # (the colony tab's code says when its view shows: the share that marks the minutes with TNI open)
    assert 'if (SELF_CPU) SELF_CPU.colony = () => colonyShown && F.mode === "colony";' in INDEX


class _Sock:
    pass


@pytest.fixture
def stamps(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    return got


def _send(value):
    state = server.TunnelState("t", token=None)
    asyncio.run(server._on_control(state, json.dumps({"type": "page_cpu", "value": value}),
                                   _Sock()))  # type: ignore[arg-type]


def test_the_server_stamps_the_window_with_what_it_can_trust(stamps):
    _send({"window_s": 60, "frames_per_s": 59.8, "js_frame_ms_per_s": 41.2, "callbacks_per_s": 180.1, "longtasks": 3,
           "longtask_ms_per_s": 4.5, "colony_share": 0, "visible": True, "native": False})
    [(stage, kw)] = [s for s in stamps if s[0] == "page_cpu"]
    assert kw["frames_per_s"] == 59.8 and kw["js_frame_ms_per_s"] == 41.2 and kw["longtasks"] == 3
    assert kw["colony_share"] == 0 and kw["visible"] is True and kw["native"] is False and kw["window_s"] == 60
    assert "client" in kw, "which socket said it, from the server's own record"


def test_page_text_never_lands_as_is(stamps):
    _send({"window_s": "a minute", "frames_per_s": -1, "js_frame_ms_per_s": 9e9, "longtasks": True,
           "colony_share": 2, "visible": "yes", "native": "yes", "callbacks_per_s": -5, "longtask_ms_per_s": "x"})
    [(_, kw)] = [s for s in stamps if s[0] == "page_cpu"]
    assert all(kw[k] is None for k in ("window_s", "frames_per_s", "js_frame_ms_per_s", "longtasks", "colony_share",
                                       "visible", "native", "callbacks_per_s", "longtask_ms_per_s"))
    _send("rm -rf")
    assert len([s for s in stamps if s[0] == "page_cpu"]) == 1, "a value that is no object stamps nothing"
