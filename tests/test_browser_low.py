"""Every Chromium a CB script, test or `shot` launches stays below normal, its GPU process included (browser_low.py).

JJ felt the CPU (a headless browser at about 2.7 cores). Chrome raises its own GPU process to above
normal about half a second after it appears, so starting a run below normal doesn't hold for it (measured it,
). vela: every CB launch goes through one helper that keeps the whole browser tree below normal for its
life, with a guard that no script launches raw. TNI's tests/browser-low.test.ts, ported: a fake process tree, no browser.
"""
import os
import pathlib
import re

import psutil

from command_bridge import browser_low as bl

ROOT = pathlib.Path(__file__).resolve().parents[1]
ABOVE = psutil.ABOVE_NORMAL_PRIORITY_CLASS if os.name == "nt" else -1


class P:
    def __init__(self, pid, name, cmd="", gone=False):
        self.pid, self._n, self._c, self._gone, self.set = pid, name, cmd, gone, None

    def name(self):
        return self._n

    def cmdline(self):
        return self._c.split()

    def nice(self, v=None):
        if self._gone:
            raise psutil.NoSuchProcess(self.pid)
        if v is None:
            return self.set
        self.set = v


class Tree:
    def __init__(self, kids):
        self.kids = kids

    def children(self, recursive=False):
        return list(self.kids)


class PS:
    def __init__(self, kids):
        self.tree = Tree(kids)

    def Process(self, pid):  # noqa: N802 — psutil's own name
        return self.tree


def test_only_this_runs_browser_processes_are_lowered_the_gpu_process_among_them():
    kids = [P(1, "chrome.exe", "chrome --type=renderer"), P(2, "chrome.exe", "chrome --type=gpu-process"),
            P(3, "chrome-headless-shell.exe", "x --type=gpu-process"), P(4, "headless_shell.exe"), P(5, "node.exe"),
            P(6, "python.exe", "python scripts/e2e.py"), P(7, "chrome.exe", gone=True)]
    assert bl.lower_browser(ps=PS(kids)) == [1, 2, 3, 4]
    assert [k.set for k in kids] == [bl.LOW] * 4 + [None, None, None]


def test_a_launch_keeps_the_gpu_process_low_through_chromes_own_raise_and_starts_the_keeper():
    # (Chrome starts the GPU process at our priority and raises it about half a second later: lowered as it appeared,
    # it was above normal again by the first page, regulus)
    kids = [P(1, "chrome.exe", "chrome")]
    kids[0].set = 32
    gpu = P(2, "chrome.exe", "chrome --type=gpu-process")
    gpu.set = bl.LOW
    naps = []

    def sleep(s):
        naps.append(s)
        if len(naps) == 3:
            kids.append(gpu)
        if len(naps) == 6:
            gpu.set = ABOVE                       # (Chrome's raise)

    class PW:
        class chromium:  # noqa: N801 — Playwright's own name
            @staticmethod
            def launch(**kw):
                assert kw == {"args": ["--x"], "headless": True}   # (what the caller asked, passed through as is)
                return "browser"
    bg = []
    assert bl.launch(PW, ps=PS(kids), sleep=sleep, wait_s=10, background=bg.append, args=["--x"], headless=True) == "browser"
    assert len(bg) == 1 and len(naps) == 6, (bg, naps)   # the keeper started; the watch ended once the raise was caught
    assert [k.set for k in kids] == [bl.LOW, bl.LOW]


def test_the_async_launch_watches_through_the_raise_and_starts_the_keeper_too():
    """Playwright's async API (vela: planting either away stayed green)."""
    import asyncio
    kids = [P(1, "chrome.exe", "chrome")]
    kids[0].set = 32
    gpu = P(2, "chrome.exe", "chrome --type=gpu-process")
    gpu.set = bl.LOW
    naps = []

    def sleep(s):
        naps.append(s)
        if len(naps) == 3:
            kids.append(gpu)
        if len(naps) == 6:
            gpu.set = ABOVE                       # (Chrome's raise)

    class PW:
        class chromium:  # noqa: N801 — Playwright's own name
            @staticmethod
            async def launch(**kw):
                assert kw == {"headless": True}
                return "browser"
    bg = []
    got = asyncio.run(bl.launch_async(PW, ps=PS(kids), sleep=sleep, wait_s=10, background=bg.append, headless=True))
    assert got == "browser"
    assert len(bg) == 1 and len(naps) == 6, (bg, naps)
    assert [k.set for k in kids] == [bl.LOW, bl.LOW]


def test_a_gpu_process_never_raised_is_kept_low_and_the_watch_ends_at_wait_s():
    kids = [P(1, "chrome.exe", "chrome"), P(2, "chrome.exe", "chrome --type=gpu-process")]
    kids[0].set = kids[1].set = 32

    class PW:
        class chromium:  # noqa: N801
            @staticmethod
            def launch(**kw):
                return "browser"
    bl.launch(PW, ps=PS(kids), sleep=lambda s: None, wait_s=0.2, background=lambda f: None)
    assert [k.set for k in kids] == [bl.LOW, bl.LOW]


def test_for_the_browsers_life_a_late_raise_and_a_restarted_gpu_process_are_lowered_and_it_ends_on_close():
    browser, gpu = P(1, "chrome.exe", "chrome"), P(2, "chrome.exe", "chrome --type=gpu-process")
    browser.set = gpu.set = bl.LOW
    gpu2 = P(3, "chrome.exe", "chrome --type=gpu-process")
    kids = [browser, gpu]
    looks = []

    def sleep(s):
        looks.append(s)
        if len(looks) == 2:
            gpu.set = ABOVE                                     # (a raise later than the launch watch, under load)
        if len(looks) == 4:
            kids.remove(gpu)
            gpu2.set = ABOVE
            kids.append(gpu2)                                   # (Chrome restarts its GPU process)
        if len(looks) == 6:
            kids.clear()                                        # (the browser closed)
    assert bl.keep_low(ps=PS(kids), sleep=sleep) == 2
    assert looks == [bl.KEEP_S] * 6
    assert [browser.set, gpu.set, gpu2.set] == [bl.LOW] * 3


def test_the_scripts_door_is_the_same_implementation():
    import importlib.util
    spec = importlib.util.spec_from_file_location("scripts_browser_low", ROOT / "scripts" / "browser_low.py")
    assert spec and spec.loader
    door = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(door)
    assert door.LOW == bl.LOW and door.launch.__code__.co_code == bl.launch.__code__.co_code


# Any way Playwright starts or attaches a browser, on any engine and through any name for it, but the helper's own
# (vela: launch_persistent_context, connect_over_cdp, browser_type.launch, firefox and webkit too).
RAW = re.compile(r"(?<!browser_low)\.launch(_persistent_context|_server)?\(|\.connect_over_cdp\("
                 r"|\.(chromium|firefox|webkit)\.connect\(|browser_type\.connect\(")
THROUGH = re.compile(r"browser_low\.launch(_async)?\(")


def test_the_guard_sees_every_launch_form_and_not_the_helper():
    for raw in ("p.chromium.launch()", "await pw.firefox.launch(headless=True)", "p.webkit.launch()",
                "p.chromium.launch_persistent_context(dir)", "p.chromium.connect_over_cdp(url)",
                "browser_type.launch()", "getattr(p, engine).launch()", "p.chromium.launch_server()",
                "p.firefox.connect(ws)", "browser_type.connect(ws)"):
        assert RAW.search(raw), raw
    for through in ("browser_low.launch(p)", "await browser_low.launch_async(pw)", "osc.connect(gain)",
                    "st.connect(ws, srs[p])"):
        assert not RAW.search(through), through


def test_no_cb_script_test_or_module_launches_a_browser_raw():
    files = [f for d in ("command_bridge", "scripts", "tests") for f in (ROOT / d).rglob("*.py")
             if f.name not in ("browser_low.py", "test_browser_low.py")]
    raw = sorted(str(f.relative_to(ROOT)) for f in files
                 if any(RAW.search(line) and not line.lstrip().startswith("#")
                        for line in f.read_text(encoding="utf-8").splitlines()))
    assert raw == [], f"launch these through browser_low.launch: {raw}"
    through = [f for f in files if THROUGH.search(f.read_text(encoding="utf-8"))]
    assert len(through) >= 55, len(through)              # (the 55 files migrated: none quietly dropped)
