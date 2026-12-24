"""The screenshot harness — the parts that need no browser.

The picture itself (full-page, viewport, lane) is verified live against a running server, because
a screenshot is only meaningful against a real render. What is unit-testable — and what actually
regressed things before — is the parsing and the failure paths: a `shot` that crashes instead of
returning a remedy takes the agent's whole turn with it.
"""
import argparse
from pathlib import Path

from command_bridge import cli, shot


def test_parse_viewport_reads_wxh():
    assert shot.parse_viewport("390x844") == (390, 844)
    assert shot.parse_viewport("1280X800") == (1280, 800)   # case-insensitive on the x


def test_parse_viewport_falls_back_on_garbage():
    # A bad size is still a picture — the wrong size beats no shot, so it defaults rather than raises.
    assert shot.parse_viewport("nonsense") == (390, 844)
    assert shot.parse_viewport("") == (390, 844)


def _args(**kw):
    base = {"session": "no-such-session", "out": "x.png", "viewport": "390x844",
            "lane": "", "url": "", "settle": 4000}
    base.update(kw)
    return argparse.Namespace(**base)


def test_shot_without_a_server_returns_a_remedy_not_a_crash():
    """AC-4: with no running server and no --url, shot names how to start one — and it never
    launches a browser to discover the server is absent."""
    out = cli.cmd_shot(_args())
    assert out.get("code") == "no_server"
    assert "serve" in out.get("remedy", "")
    assert "error" in out


def _no_playwright(monkeypatch):
    import sys
    for name in ("playwright", "playwright.sync_api"):
        monkeypatch.setitem(sys.modules, name, None)       # what an install without it does: the import raises


def test_without_playwright_the_remedy_fits_the_install_it_runs_from(monkeypatch, tmp_path):
    """The installed command has no Playwright, and `pip install -e .[dev]` said nothing about where: an agent pointed
    PYTHONPATH at another environment's copy instead. Each kind of install gets the one line that fixes itself."""
    import sys
    _no_playwright(monkeypatch)
    python = str(tmp_path / "command-bridge" / "bin" / "python")
    prefix = tmp_path / "command-bridge"
    prefix.mkdir()
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", python)
    browser = f" && {python} -m playwright install chromium"

    def remedy():
        got = shot.capture("http://127.0.0.1:1/", tmp_path / "x.png")
        assert got["code"] == "no_playwright" and str(prefix) in got["error"]
        return got["remedy"]

    assert remedy() == f"{python} -m pip install playwright" + browser
    (prefix / "uv-receipt.toml").write_text("")
    assert remedy() == f"uv pip install --python {python} playwright" + browser
    (prefix / "uv-receipt.toml").unlink()
    (prefix / "pipx_metadata.json").write_text("{}")
    assert remedy() == "pipx inject command-bridge playwright" + browser


def test_without_a_browser_the_remedy_uses_this_installs_own_playwright(monkeypatch, tmp_path):
    import sys
    _fake_playwright(monkeypatch)

    def no_browser(p, **kw):
        raise RuntimeError("Executable doesn't exist")
    monkeypatch.setattr(shot.browser_low, "launch", no_browser)
    # a path with a space is quoted so that cmd takes it too; one without is left bare
    for python, pasted in ((r"C:\my apps\python.exe", r'"C:\my apps\python.exe"'), (r"C:\cb\python.exe",) * 2):
        monkeypatch.setattr(sys, "executable", python)
        got = shot.capture("http://127.0.0.1:1/", tmp_path / "x.png")
        assert got["code"] == "no_browser"
        assert got["remedy"] == f"{pasted} -m playwright install chromium"


def test_the_page_load_outlasts_the_settle_it_asks_the_page_to_hold():
    """`?shot=<settle>` makes the canvas page hold its load event for up to one settle window, and its
    `?look`/`?point` polls run to two (canvas/page.py, the `/settle` hold). A fixed 8 s goto could never
    see `--settle 8000` load, and reported a live server as down (regulus, 390x844)."""
    for settle in (500, 4000, 8000, 9000, 20000):
        assert shot.load_timeout_ms(settle) >= 2 * settle + 5000, settle


def _serve(status):
    """A local HTTP server answering every GET with `status`, on a free port; returns (base url, stop)."""
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (the base class's name)
            self.send_response(status)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002 (the base class's name); quiet
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}", srv.shutdown


def test_a_server_that_answers_is_never_called_unreachable():
    """A page that did not load in time, from a server that answers (any status: a wrong token is still a
    server), is `page_slow`, whose remedy is about the page; only silence is `page_unreachable`, whose remedy
    is to start one. The old shape told an agent to `serve` a server that was already up."""
    for status in (200, 401, 404):
        base, stop = _serve(status)
        try:
            assert shot.server_answers(base + "/canvas?token=x&shot=9000") is True, status
        finally:
            stop()
    assert shot.server_answers("http://127.0.0.1:1/?token=x") is False
    slow = shot.load_failure(True, "http://h/canvas?shot=9000", 26000)
    down = shot.load_failure(False, "http://h/canvas?shot=9000", 26000)
    assert slow["code"] == "page_slow" and "serve" not in slow["remedy"] and "26000" in slow["error"]
    assert down["code"] == "page_unreachable" and "serve" in down["remedy"]


def test_the_shutter_waits_for_the_pinned_lane_on_screen():
    """The capture fired a fixed pause after load, so a narrow page still connecting was shot as "Connecting
    to the canvas…" on lane main (regulus). The page now stamps the lane it shows once the
    stream's first sync has applied the pin, and the shutter waits for that stamp."""
    assert shot.ready_selector("regulus") == 'html[data-shot-lane="regulus"]'
    assert shot.ready_selector("") == "html[data-shot-lane]"
    from pathlib import Path
    src = (Path(cli.__file__).parent / "canvas" / "page.py").read_text(encoding="utf-8")
    sync = src[src.index('es.addEventListener("sync"'):]
    sync = sync[:sync.index("\n  });")]
    assert "if (SHOT !== null) document.documentElement.dataset.shotLane = live;" in sync
    assert sync.index("useLane(want)") < sync.index("dataset.shotLane")   # stamped after the pin applies


class _FakePage:
    """A page that records what capture() asked of it, in order. `goto_fails` makes the load time out;
    `stamped` is whether the canvas ever shows the pinned lane (the ready selector attaches)."""

    def __init__(self, log, goto_fails, stamped, comes_true=True, last="true"):
        self.log, self.goto_fails, self.stamped = log, goto_fails, stamped
        self.comes_true, self.last = comes_true, last

    def wait_for_function(self, js, **kw):
        self.log.append(("wait_for_function", js, kw.get("timeout")))
        if not self.comes_true:
            raise TimeoutError("Timeout exceeded while waiting for function")

    def goto(self, url, **kw):
        self.log.append(("goto", kw.get("timeout")))
        if self.goto_fails:
            raise TimeoutError("Timeout exceeded while loading")

    def wait_for_selector(self, selector, **kw):
        self.log.append(("wait_for_selector", selector))
        if selector.startswith("html[data-shot-lane") and not self.stamped:
            raise TimeoutError("waiting for " + selector)

    def wait_for_timeout(self, ms):
        self.log.append(("wait_for_timeout", ms))

    def screenshot(self, path, **kw):
        self.log.append(("screenshot",))
        Path(path).write_bytes(b"\x89PNG fake")

    def evaluate(self, js):
        if "scrollWidth" in js:
            return [390, 844]
        self.log.append(("evaluate", js))
        return self.last


def _fake_playwright(monkeypatch, *, goto_fails=False, stamped=True, comes_true=True, last="true"):
    """Swap playwright for a recording fake, so capture()'s own steps are what the test sees."""
    import contextlib
    import sys
    import types

    log: list = []
    page = _FakePage(log, goto_fails, stamped, comes_true, last)
    ctx = types.SimpleNamespace(new_page=lambda: page)
    browser = types.SimpleNamespace(new_context=lambda **kw: ctx, close=lambda: log.append(("close",)))
    p = types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda **kw: browser))
    mod = types.ModuleType("playwright.sync_api")
    setattr(mod, "sync_playwright", lambda: contextlib.nullcontext(p))  # noqa: B010  (a module attribute pyright can't see)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", mod)
    return log


def test_capture_on_the_canvas_waits_for_the_pinned_lane_before_the_shutter(monkeypatch, tmp_path):
    """Behaviour, through a fake browser (mizar): on the canvas page capture() waits for the
    lane stamp before it shoots, and a lane that never shows is `canvas_not_ready` with no picture."""
    log = _fake_playwright(monkeypatch, stamped=True)
    out = shot.capture("http://127.0.0.1:1/canvas?token=x", tmp_path / "a.png", lane="regulus", settle_ms=500)
    assert out.get("ok") is True, out
    names = [e[0] for e in log]
    assert ("wait_for_selector", 'html[data-shot-lane="regulus"]') in log
    assert names.index("wait_for_selector") < names.index("screenshot")

    log = _fake_playwright(monkeypatch, stamped=False)
    out = shot.capture("http://127.0.0.1:1/canvas?token=x", tmp_path / "b.png", lane="regulus", settle_ms=500)
    assert out.get("code") == "canvas_not_ready", out
    assert ("screenshot",) not in log


def test_capture_off_the_canvas_does_not_wait_for_a_stamp_it_never_gets(monkeypatch, tmp_path):
    """The merged page (a --url without /canvas) has no stamp: waiting for one would fail every shot of it."""
    log = _fake_playwright(monkeypatch, stamped=False)
    out = shot.capture("http://127.0.0.1:1/?token=x", tmp_path / "c.png", lane="regulus", settle_ms=500)
    assert out.get("ok") is True, out
    assert not any(e[0] == "wait_for_selector" for e in log)


def test_capture_whose_load_fails_asks_whether_the_server_answers(monkeypatch, tmp_path):
    """Behaviour (mizar): a load that times out against a server that answers is `page_slow`;
    only silence is `page_unreachable`. capture() itself has to ask, so dropping the ask goes red here."""
    base, stop = _serve(200)
    try:
        _fake_playwright(monkeypatch, goto_fails=True)
        out = shot.capture(base + "/canvas?token=x", tmp_path / "d.png", lane="regulus", settle_ms=9000)
    finally:
        stop()
    assert out.get("code") == "page_slow", out
    assert str(shot.load_timeout_ms(9000)) in out["error"]
    _fake_playwright(monkeypatch, goto_fails=True)
    out = shot.capture("http://127.0.0.1:1/canvas?token=x", tmp_path / "e.png", lane="regulus", settle_ms=500)
    assert out.get("code") == "page_unreachable", out


def test_shot_reports_an_unreachable_url_rather_than_raising():
    """The other server-down shape (AC-4): a URL was given but nothing answered. capture() must
    come back with page_unreachable (or a browser-availability error), never an exception."""
    # Port 1 is never a Command Bridge server; goto fails fast.
    result = shot.capture("http://127.0.0.1:1/?token=x", "x.png", settle_ms=500)
    assert "ok" not in result
    assert result.get("code") in {"page_unreachable", "no_browser", "no_playwright", "shot_failed"}
    assert "remedy" in result or "detail" in result


# ---- --wait-for (magnus): a story page stays black under its pre-roll, so a fixed-time shot
# reads black; the shutter waits on a condition the page states, and a condition that never comes true is a clear
# failure with no picture.

STORY = "window.__story.black === false"


def test_wait_for_replaces_the_settle_pause_and_comes_before_the_shutter(monkeypatch, tmp_path):
    log = _fake_playwright(monkeypatch)
    out = shot.capture("http://127.0.0.1:1/story/?x=1", tmp_path / "s.png", settle_ms=4000, wait_for=STORY)
    assert out.get("ok") is True, out
    names = [e[0] for e in log]
    assert "wait_for_function" in names and "wait_for_timeout" not in names, "the condition, not a fixed pause"
    assert names.index("wait_for_function") < names.index("screenshot")
    js, timeout = next((e[1], e[2]) for e in log if e[0] == "wait_for_function")
    assert js == shot.wait_for_js(STORY) and timeout == shot.WAIT_FOR_MS_DEFAULT == 30000


def test_a_condition_that_never_comes_true_fails_clearly_and_takes_no_picture(monkeypatch, tmp_path):
    log = _fake_playwright(monkeypatch, comes_true=False, last="true")
    out = shot.capture("http://127.0.0.1:1/story/", tmp_path / "t.png", wait_for=STORY, wait_for_ms=1234)
    assert out.get("code") == "wait_for_timeout", out
    assert out["wait_for"] == STORY and out["waited_ms"] == 1234 and out["last_value"] == "true"
    assert "1234 ms" in out["error"] and "--wait-for-ms" in out["remedy"]
    assert ("screenshot",) not in log and ("close",) in log
    assert not (tmp_path / "t.png").exists()
    assert ("evaluate", shot.read_js(STORY)) in log, "its last value is read for the failure"


def test_on_the_canvas_wait_for_comes_after_the_lane_ready_wait_never_instead(monkeypatch, tmp_path):
    """found on fdf7b58: with --lane, does --wait-for replace the lane-ready wait? It must not: a canvas shot waits
    for the pinned lane first, then the condition, then the shutter. And a lane that never shows stops before the
    condition is even tried."""
    log = _fake_playwright(monkeypatch, stamped=True)
    out = shot.capture("http://127.0.0.1:1/canvas?token=x", tmp_path / "v.png", lane="regulus", wait_for=STORY)
    assert out.get("ok") is True, out
    names = [e[0] for e in log]
    ready = names.index("wait_for_selector")
    assert log[ready] == ("wait_for_selector", 'html[data-shot-lane="regulus"]')
    assert ready < names.index("wait_for_function") < names.index("screenshot")

    log = _fake_playwright(monkeypatch, stamped=False)
    out = shot.capture("http://127.0.0.1:1/canvas?token=x", tmp_path / "w.png", lane="regulus", wait_for=STORY)
    assert out.get("code") == "canvas_not_ready", out
    assert not any(e[0] == "wait_for_function" for e in log) and ("screenshot",) not in log


def test_without_wait_for_the_settle_pause_is_as_before(monkeypatch, tmp_path):
    log = _fake_playwright(monkeypatch)
    shot.capture("http://127.0.0.1:1/?token=x", tmp_path / "u.png", settle_ms=4000)
    assert ("wait_for_timeout", 4000) in log and not any(e[0] == "wait_for_function" for e in log)


def test_the_predicate_reads_a_throw_as_not_yet():
    js = shot.wait_for_js(STORY)
    assert js.startswith("() => {") and f"!!({STORY})" in js and "catch (e) { return false; }" in js
    r = shot.read_js(STORY)
    assert f"({STORY})" in r and "JSON.stringify" in r and "'threw: '" in r


def test_the_predicate_and_the_read_run_as_javascript():
    """The two strings are code: run them in node against a page with no __story, then a black one, then a shown one."""
    import shutil
    import subprocess

    import pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    prog = (f"const p = {shot.wait_for_js(STORY)}; const r = {shot.read_js(STORY)};\n"
            "globalThis.window = {}; const a = [p(), r()];\n"
            "window.__story = {black: true}; a.push(p(), r());\n"
            "window.__story = {black: false}; a.push(p(), r());\n"
            "console.log(JSON.stringify(a));")
    got = subprocess.run([node, "-e", prog], capture_output=True, text=True, timeout=30, check=True).stdout
    import json
    a = json.loads(got)
    assert a[0] is False and a[1].startswith("threw: ")
    assert a[2:] == [False, "false", True, "true"]       # black: not yet (reads false); shown: true


def _shot_args(**kw):
    base = {"session": "main", "url": "", "out": "x.png", "viewport": "390x844", "lane": "", "settle": 4000,
            "color_scheme": "", "wait_for": "", "wait_for_ms": None}
    base.update(kw)
    return argparse.Namespace(**base)


def test_wait_for_ms_without_wait_for_or_not_above_zero_is_bad_args(monkeypatch):
    monkeypatch.setattr(shot, "capture", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no capture")))
    assert cli.cmd_shot(_shot_args(wait_for_ms=5000))["code"] == "bad_args"
    assert cli.cmd_shot(_shot_args(wait_for=STORY, wait_for_ms=0))["code"] == "bad_args"


def test_the_cli_passes_the_condition_and_its_time(monkeypatch):
    got = {}
    monkeypatch.setattr(shot, "capture", lambda url, out, **k: got.update(k) or {"ok": True})
    cli.cmd_shot(_shot_args(url="http://127.0.0.1:1/story/", wait_for=f"  {STORY} ", wait_for_ms=9000))
    assert got["wait_for"] == STORY and got["wait_for_ms"] == 9000
    cli.cmd_shot(_shot_args(url="http://127.0.0.1:1/story/", wait_for=STORY))
    assert got["wait_for_ms"] == shot.WAIT_FOR_MS_DEFAULT
    args = cli.build_parser().parse_args(["shot", "--wait-for", STORY, "--wait-for-ms", "7000"])
    assert args.wait_for == STORY and args.wait_for_ms == 7000
