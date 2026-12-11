"""The loop's lateness, stamped with the engine warms alive then (looplag.py; vela, the shot first-sync
card: the first canvas shot after a start waited over 11 s for its `sync`, and no request was answered until the TTS warm
had loaded). A fake clock, sleep and thread list: no server, no loop but asyncio.run's own.
"""
import asyncio
from typing import Any

import pytest

from command_bridge import looplag, server


@pytest.fixture(autouse=True)
def _no_serve_left_behind():
    """A start mark left set would have a later test's canvas stream stamp a first sync into its log."""
    yield
    looplag._started, looplag._first_sync_told, looplag._sink = None, False, None


class T:
    def __init__(self, name, alive=True):
        self.name, self.alive = name, alive

    def is_alive(self):
        return self.alive


class Stop(Exception):
    pass


def _run(lates, threads, on_wake=None):
    """Watch through one tick per entry in `lates` (how many seconds late that wake comes), then stop.
    `on_wake(i)` runs as wake i lands, before the watch reads the threads again."""
    now = [100.0]
    got = []
    n = [0]

    async def sleep(s):
        i = n[0]
        if i >= len(lates):
            raise Stop
        n[0] += 1
        now[0] += s + lates[i]
        if on_wake:
            on_wake(i)

    looplag.mark_started(now=95.0)
    with pytest.raises(Stop):
        asyncio.run(looplag.watch(lambda stage, **f: got.append((stage, f)), clock=lambda: now[0], sleep=sleep,
                                  threads=lambda: threads))
    return got


def test_a_steady_loop_stamps_nothing():
    # (the first tick stamped `loop_ready`, read as the end of startup; it wasn't, see the hook tests below)
    assert _run([0.0, 0.01, 0.2, 0.0], [T("tts-warm")]) == []


def test_a_late_wake_is_stamped_with_its_lateness_and_when():
    got = _run([0.0, 5.4, 0.0], [])
    assert [s for s, _ in got] == ["loop_lag"]
    lag = got[0][1]
    assert lag["lag_ms"] == 5400
    assert lag["since_start_s"] == pytest.approx(5.0 + 0.1 + 0.1 + 5.4, abs=0.001)


def test_the_warm_that_held_the_loop_is_named_even_if_it_ended_as_the_loop_woke():
    tts, turn, other = T("tts-warm"), T("turn-warm"), T("canvas-writer")
    threads = [tts, turn, other]

    def wake(i):
        if i == 1:
            tts.alive = False                  # (the TTS load ended, and with it the stall)
    got = _run([0.0, 5.5], threads, on_wake=wake)
    lag = got[0][1]
    assert lag["warming_before"] == ["tts-warm", "turn-warm"]
    assert lag["warming_after"] == ["turn-warm"]


def test_a_stamp_that_raises_never_ends_the_watch():
    now, n = [0.0], [0]

    async def sleep(s):
        n[0] += 1
        if n[0] > 3:
            raise Stop
        now[0] += s + 1.0

    def stamp(stage, **f):
        raise OSError("disk full")
    with pytest.raises(Stop):
        asyncio.run(looplag.watch(stamp, clock=lambda: now[0], sleep=sleep, threads=lambda: []))
    assert n[0] == 4                           # every tick ran past the failing stamps


def test_the_first_sync_is_stamped_once_per_serve_and_not_without_one():
    got = []
    looplag._started = None
    assert looplag.first_sync(lambda s, **f: got.append(s)) is False      # (a test's app: no serve, no stamp)
    looplag.mark_started(now=10.0)
    assert looplag.first_sync(lambda s, **f: got.append((s, f)), now=21.5) is True
    assert looplag.first_sync(lambda s, **f: got.append((s, f)), now=30.0) is False
    assert got == [("canvas_first_sync", {"since_start_s": 11.5})]
    looplag.mark_started(now=40.0)                                        # (a new serve: told again)
    assert looplag.first_sync(lambda s, **f: got.append((s, f)), now=41.0) is True


def test_only_the_named_warm_threads_count():
    assert looplag.WARM_THREADS == ("tts-warm", "turn-warm", "voice-warm")
    assert looplag.warming(lambda: [T("voice-warm"), T("turn-warm", alive=False), T("asr")]) == ["voice-warm"]


def test_the_server_names_its_warm_threads_as_the_watch_reads_them():
    import inspect
    src = inspect.getsource(server.run)
    for name in looplag.WARM_THREADS:
        assert f'name="{name}"' in src, name
    assert src.index("looplag.mark_started()") < src.index('name="tts-warm"')


def test_the_watch_starts_on_a_real_serve_only_and_stops_with_it():
    class App(dict):
        pass

    async def go():
        app: Any = App()
        await server._start_loop_lag(app)
        assert "loop_lag_task" not in app          # (a test that builds the app starts nothing)
        app["port"] = 1
        app["state"] = type("S", (), {"session": "t"})()
        stamped = []
        orig = server.timing.stamp
        server.timing.stamp = lambda *a, **k: stamped.append(a)
        try:
            looplag.mark_started()
            await server._start_loop_lag(app)
            await asyncio.sleep(0.05)
            assert not app["loop_lag_task"].done()
            # The startup and canvas stream marks go through the same sink, so into the same log, whatever the page asked
            app["state"].session = "other"             # (a session switch after the start changes nothing)
            await server._mark_startup_done(app)
            assert stamped[-1] == ("t", "startup_done")
            assert looplag.first_sync() is True
            assert stamped[-1] == ("t", "canvas_first_sync")
            await server._stop_loop_lag(app)
            assert app["loop_lag_task"].cancelled() and looplag._sink is None
        finally:
            server.timing.stamp = orig
    asyncio.run(go())


def test_the_canvas_stream_stamps_its_first_sync_once(monkeypatch, tmp_path):
    """found on 980414b: the handle_events call was unpinned, and it is the very stamp the shot card wants. The real
    route on an app with only the canvas mounted, two pages connecting after the start mark."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from command_bridge.canvas import aio
    from command_bridge.canvas import folder as fs
    from command_bridge.canvas import server as canvas
    from command_bridge.canvas import watcher as watcher_mod
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(fs.FolderStore, "start", lambda self, snapshot: None)
    monkeypatch.setattr(watcher_mod.Watcher, "start", lambda self: None)
    monkeypatch.setattr(canvas, "_serving", True)
    default = canvas._unstarted(canvas.default_session())
    for attr in ("store", "watcher", "started"):
        monkeypatch.setattr(default, attr, getattr(default, attr))
    got = []
    looplag.mark_started()
    looplag.set_sink(lambda stage, **f: got.append((stage, f)))

    async def until_sync(client):
        resp = await client.get("/events")
        try:
            while True:
                line = (await asyncio.wait_for(resp.content.readline(), 5.0)).decode()
                if line.startswith("event: sync"):
                    return
        finally:
            resp.close()

    async def go():
        app = web.Application()
        aio.setup(app)
        async with TestClient(TestServer(app)) as client:
            await until_sync(client)
            assert [s for s, _ in got] == ["canvas_first_sync"]
            assert got[0][1]["since_start_s"] >= 0
            await until_sync(client)                  # (a second page: no second mark)
    asyncio.run(go())
    assert [s for s, _ in got] == ["canvas_first_sync"]


def test_the_watch_is_the_sixth_startup_hook_and_the_end_mark_the_last(monkeypatch, tmp_path):
    """Where they really sit: the CPU charger first (loopcost: every executor call after it is charged), the ticker
    sixth, after the five that build_app adds before it (the comment once said FIRST and this test only checked it
    preceded the memory stamps), and the end-of-startup mark last of all, which is what makes it the end of startup."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    app = server.build_app("t", token="x")
    # (aiohttp's own cleanup-context hook, `_on_startup`, runs ahead of every hook an app adds: not ours to count)
    hooks = [h.__name__ for h in app.on_startup if getattr(h, "__module__", "") == server.__name__]
    assert hooks[:6] == ["_start_loopcost", "_start_fleet_broadcaster", "_restore_held_on_startup", "_start_paths",
                         "_start_gpu_lease", "_start_loop_lag"]
    assert app.on_startup[-1] is server._mark_startup_done
    assert "_stop_loop_lag" in [h.__name__ for h in app.on_cleanup]


def test_the_end_of_startup_is_marked_after_a_later_hook_that_awaits(monkeypatch):
    """found on 6b7c12f (aiohttp 3.14.3): a hook after the ticker's that awaits run_in_executor, as _prune_vision and
    _archive_canvas_on_start do, yields the loop, and the ticker's first run was stamped as the end of startup at
    0.016 s of a 0.516 s startup. Real hooks, real aiohttp startup, no socket."""
    import time

    from aiohttp import web

    stamped: list[tuple[str, dict]] = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **f: stamped.append((stage, f)))

    returned: list[float] = []

    async def slow_hook(app):                          # (stands in for _prune_vision: the loop is free meanwhile)
        await asyncio.get_running_loop().run_in_executor(None, time.sleep, 0.3)
        returned.append(looplag.since_start() or 0.0)  # (on the marks' own clock: Windows' sleep can end a hair early)

    async def go():
        app = web.Application()
        app["port"], app["state"] = 1, type("S", (), {"session": "t"})()
        app.on_startup.append(server._start_loop_lag)
        app.on_startup.append(slow_hook)
        app.on_startup.append(server._mark_startup_done)
        app.on_cleanup.append(server._stop_loop_lag)
        app.freeze()
        looplag.mark_started()
        await app.startup()
        await asyncio.sleep(0.15)                      # (the ticker runs on past startup)
        await app.cleanup()
    asyncio.run(go())
    ends = [f["since_start_s"] for s, f in stamped if s in ("startup_done", "loop_ready")]
    assert ends and returned, "nothing marked the end of startup"
    assert returned[0] > 0.2, "fixture: the slow hook must have held startup"
    assert min(ends) >= returned[0], f"an end-of-startup mark came before a later hook had returned: {ends}, {returned}"
    assert [s for s, _ in stamped if s == "startup_done"] == ["startup_done"]
