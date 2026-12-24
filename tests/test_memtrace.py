"""memtrace (`command-bridge memory`): where Python's memory grows since a mark, by the line that allocated it. Off until
started, and every test stops it. The real route in process; the CLI with its request stubbed."""
import asyncio
import tracemalloc

import pytest

from command_bridge import cli, memtrace, server

KEPT: list = []


@pytest.fixture(autouse=True)
def stopped():
    memtrace.stop()
    KEPT.clear()
    yield
    memtrace.stop()
    KEPT.clear()


def grow():
    KEPT.append(bytearray(2_000_000))           # the line a diff must name


def test_off_until_started_and_a_diff_before_it_says_how():
    assert not tracemalloc.is_tracing()
    for got in (memtrace.mark(), memtrace.diff()):
        assert got["code"] == "not_tracing" and "memory start" in got["remedy"]


def test_a_diff_names_the_line_that_grew_since_the_mark():
    memtrace.start()
    grow()
    got = memtrace.diff()
    first = got["top"][0]
    assert first["where"].endswith(f"test_memtrace.py:{grow.__code__.co_firstlineno + 1}"), got["top"][:3]
    assert first["kb"] >= 1900 and got["grew_kb"] >= 1900
    assert any("test_memtrace.py" in c for c in first["callers"]), "the caller chain is there"


def test_a_new_mark_measures_from_there():
    memtrace.start()
    grow()
    memtrace.mark()
    assert all(r["kb"] < 1900 for r in memtrace.diff()["top"]), "what grew before the mark is not growth after it"


def test_measuring_never_reads_as_growth():
    memtrace.start()
    for _ in range(3):
        memtrace.diff()
    # (the module's own lines and tracemalloc's, by path: this test file's name also ends in memtrace.py)
    own = [r["where"] for r in memtrace.diff()["top"]
           if r["where"].startswith("command_bridge/memtrace.py:") or "tracemalloc.py:" in r["where"]]
    assert own == [], own


def test_a_line_that_shrank_is_never_listed_as_a_grower():
    memtrace.start()
    grow()
    memtrace.mark()
    KEPT.clear()                                 # freed since the mark
    line = f"test_memtrace.py:{grow.__code__.co_firstlineno + 1}"
    assert not [r for r in memtrace.diff()["top"] if r["where"].endswith(line)]


SMALL: list = []


def test_at_100k_blocks_a_diff_costs_under_5_us_a_block_and_neither_step_stalls_a_ticking_thread_150_ms():
    """A ticker beside a trace of the live server's shape: 100 k traced blocks, a thread that ticks every millisecond (his
    voice loop's stand-in), and the worst gap between its ticks while a mark and a diff run, orb off. Before: the mark
    held the lock 273 ms and the diff took 24.6 s (82 us a block). CPU time of the diff's thread per block, so the bound
    is the code's and not the machine's load."""
    # IN A FRESH PROCESS: inside pytest every allocation costs about 3x, so a bound measured here would test pytest.
    # numpy is loaded first, as it is in the server, so its import is not counted.
    import json as _json
    import os as _os
    import subprocess as _sp
    import sys as _sys
    probe = (
        "import json, threading, time, tracemalloc\n"
        "import numpy\n"
        "from command_bridge import memtrace\n"
        "memtrace.start()\n"
        "A = [bytes(32) + i.to_bytes(4, 'little') for i in range(50000)]\n"
        "gaps, stop = [], threading.Event()\n"
        "def tick():\n"
        "    last = time.perf_counter()\n"
        "    while not stop.is_set():\n"
        "        time.sleep(0.001); now = time.perf_counter(); gaps.append(now - last); last = now\n"
        "threading.Thread(target=tick, daemon=True).start(); time.sleep(0.2)\n"
        "gaps.clear(); memtrace.mark(); mark_gap = max(gaps or [0])\n"
        "A += [bytes(32) + i.to_bytes(4, 'little') for i in range(50000, 100000)]\n"
        "blocks = len(tracemalloc.take_snapshot().traces)\n"
        "gaps.clear(); t0 = time.thread_time(); got = memtrace.diff(); took = time.thread_time() - t0\n"
        "diff_gap = max(gaps or [0]); stop.set()\n"
        "print(json.dumps({'took': took, 'blocks': blocks, 'rows': len(got['top']), 'mark_gap': mark_gap,\n"
        "                  'diff_gap': diff_gap}))\n")
    root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    env = {**_os.environ, "PYTHONPATH": root + _os.pathsep + _os.environ.get("PYTHONPATH", "")}
    r = _sp.run([_sys.executable, "-c", probe], capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 0, r.stderr[-500:]
    got = _json.loads(r.stdout.strip().splitlines()[-1])
    took, blocks = got["took"], got["blocks"]
    assert got["rows"] and blocks >= 100_000, got
    assert took / blocks < 5e-6, f"{1e6 * took / blocks:.1f} us a block over {blocks} blocks ({took:.2f} s)"
    assert got["mark_gap"] < 0.150 and got["diff_gap"] < 0.150, got


def test_the_snapshot_work_runs_at_below_normal_priority_and_gives_it_back():
    import ctypes
    import sys
    if sys.platform != "win32":
        pytest.skip("thread priority is set on Windows only")
    from ctypes import wintypes
    k = ctypes.windll.kernel32
    k.GetCurrentThread.restype = wintypes.HANDLE
    k.GetThreadPriority.argtypes = [wintypes.HANDLE]
    h = k.GetCurrentThread()
    before, inside = k.GetThreadPriority(h), []
    assert before != 2147483647, "the priority could not be read at all"
    with memtrace._low_priority():
        inside.append(k.GetThreadPriority(h))
    assert inside == [-1] and k.GetThreadPriority(h) == before


def test_the_route_runs_each_action_off_the_event_loop(monkeypatch, tmp_path):
    """A snapshot walks every traced block: on the event loop it would stall his audio for its whole length."""
    import threading
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))     # its stamp goes to a scratch session folder
    seen = {}

    def diff(top=memtrace.TOP):
        seen["thread"] = threading.get_ident()
        return {"top": [], "grew_kb": 0.0}
    monkeypatch.setattr(memtrace, "diff", diff)
    st = server.TunnelState("mt", token="t")
    monkeypatch.setattr(server, "_session_of", lambda request: st)
    monkeypatch.setattr(server, "_check", lambda request, state: (True, ""))

    class Req:
        async def json(self):
            return {"action": "diff"}

    async def go():
        seen["loop"] = threading.get_ident()
        return await server.handle_debug_memory(Req())
    r = asyncio.run(go())
    assert r.status == 200 and seen["thread"] != seen["loop"]


def test_stop_ends_tracing_and_forgets_the_mark():
    memtrace.start()
    assert tracemalloc.is_tracing()
    assert memtrace.stop() == {"stopped": True}
    assert not tracemalloc.is_tracing() and memtrace.diff()["code"] == "not_tracing"


def test_the_cli_asks_the_server_with_the_action_and_top(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda session, path, payload: sent.append((path, payload)) or {"ok": True})
    args = cli.build_parser().parse_args(["memory", "diff", "--top", "5"])
    cli.cmd_memory(args)
    assert sent == [("/debug/memory", {"action": "diff", "top": 5})]
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["memory", "dump"])


def test_describe_documents_it():
    assert "memory" in cli.DESCRIBE["commands"]


@pytest.fixture
def client(monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    st = server.TunnelState("s", token="t")
    monkeypatch.setattr(server, "_session_of", lambda request: st)
    monkeypatch.setattr(server, "_check", lambda request, state: (request.query.get("token") == "t", "bad token"))
    app = web.Application()
    app.router.add_post("/debug/memory", server.handle_debug_memory)

    async def go():
        c = TestClient(TestServer(app))
        await c.start_server()
        return c
    return go


def test_the_route_is_token_gated_and_runs_each_action(client):
    async def go():
        c = await client()
        try:
            assert (await c.post("/debug/memory", json={"action": "start"})).status == 403
            assert (await c.post("/debug/memory?token=t", json={"action": "dump"})).status == 400
            assert (await c.post("/debug/memory?token=t", data=b"not json")).status == 400
            started = await (await c.post("/debug/memory?token=t", json={"action": "start"})).json()
            assert started["started"] is True and tracemalloc.is_tracing()
            grow()
            got = await (await c.post("/debug/memory?token=t", json={"action": "diff", "top": 3})).json()
            assert len(got["top"]) <= 3 and got["grew_kb"] >= 1900
            assert (await (await c.post("/debug/memory?token=t", json={"action": "stop"})).json()) == {"stopped": True}
            assert not tracemalloc.is_tracing()
        finally:
            await c.close()
    asyncio.run(go())


def test_start_mark_and_diff_are_refused_while_his_orb_is_capturing_and_stop_is_not(client, monkeypatch):
    """A snapshot holds the interpreter lock while it copies every block: never while his voice is coming in."""
    ran: list = []
    for name in ("start", "mark", "diff"):
        monkeypatch.setattr(memtrace, name, lambda *a, _n=name, **k: ran.append(_n) or {})

    async def go():
        c = await client()
        try:
            server._session_of(None).capturing = True
            for action in ("start", "mark", "diff"):
                r = await c.post("/debug/memory?token=t", json={"action": action})
                got = await r.json()
                assert r.status == 409 and got["code"] == "capturing" and f"memory {action}" in got["remedy"], got
            assert ran == [], "nothing was measured"
            assert (await c.post("/debug/memory?token=t", json={"action": "stop"})).status == 200
            server._session_of(None).capturing = False
            assert (await c.post("/debug/memory?token=t", json={"action": "mark"})).status == 200 and ran == ["mark"]
        finally:
            await c.close()
    asyncio.run(go())


def test_describe_says_the_orb_must_be_off():
    notes = cli.DESCRIBE["commands"]["memory"]["notes"]
    assert "REFUSED while his orb is" in notes and "capturing" in cli.DESCRIBE["commands"]["memory"]["returns"]["error"]


def test_his_orb_coming_on_midway_stops_a_diff_at_its_next_step_and_ends_tracing(monkeypatch):
    """A diff begun with the orb off would otherwise run on beside his voice: abort (the server's, when the orb comes
    on) stops it at its next step, with the reason, and tracing ends."""
    memtrace.start()
    grow()
    real = memtrace._snap

    def snap_then_orb_on():
        got = real()
        memtrace.abort()                         # his orb comes on while the diff is under way
        return got
    monkeypatch.setattr(memtrace, "_snap", snap_then_orb_on)
    got = memtrace.diff()
    assert got["code"] == "capturing" and "memory start" in got["remedy"], got
    assert not tracemalloc.is_tracing()
    monkeypatch.setattr(memtrace, "_snap", real)
    assert "error" not in memtrace.start(), "a new start after the orb goes off measures again"


def test_the_server_ends_tracing_when_his_orb_comes_on_and_not_when_it_goes_off(monkeypatch):
    import json as _json
    st = server.TunnelState("mt-orb", token=None)
    memtrace.start()

    async def go(value):
        await server._on_control(st, _json.dumps({"type": "capturing", "value": value}), None)
        for _ in range(100):                      # (the abort runs off the loop)
            if not tracemalloc.is_tracing():
                return
            await asyncio.sleep(0.02)
    asyncio.run(go(False))
    assert tracemalloc.is_tracing(), "the orb going off touches nothing"
    asyncio.run(go(True))
    assert not tracemalloc.is_tracing()


def test_tracing_ended_between_the_check_and_the_snapshot_is_capturing_not_a_crash(monkeypatch):
    """The orb comes on from the server's own thread at any moment, so tracing can end after mark or diff saw it on."""
    import contextlib

    @contextlib.contextmanager
    def orb_on_now():
        memtrace.abort()
        yield
    for step in (memtrace.mark, memtrace.diff):
        memtrace.start()
        monkeypatch.setattr(memtrace, "_low_priority", orb_on_now)
        got = step()
        assert got["code"] == "capturing", (step.__name__, got)
        monkeypatch.undo()


def test_his_orb_coming_on_inside_a_grouping_stops_it_within_one_step(monkeypatch):
    memtrace.start()
    KEPT.extend(bytes(40) + i.to_bytes(4, "little") for i in range(30_000))   # (several 8192-block steps)
    calls = {"n": 0, "after": 0}
    real = memtrace._newest

    def newest(frames):
        calls["n"] += 1
        if calls["n"] == 100:
            memtrace.abort()                    # his orb comes on inside the first step
        elif calls["n"] > 100:
            calls["after"] += 1
        return real(frames)
    monkeypatch.setattr(memtrace, "_newest", newest)
    got = memtrace.diff()
    assert got["code"] == "capturing", got
    assert calls["after"] < 8192, f"{calls['after']} blocks read after the orb came on: more than one step"


def test_a_mark_taken_as_his_orb_came_on_is_refused_and_not_kept(monkeypatch):
    memtrace.start()
    real = memtrace._snap

    taken: list = []

    def snap_then_orb_on():
        taken.append(real())
        memtrace._cancel.set()                  # the orb comes on as the snapshot ends, before stop has run
        return taken[-1]
    monkeypatch.setattr(memtrace, "_snap", snap_then_orb_on)
    got = memtrace.mark()
    assert got["code"] == "capturing", got
    assert taken and memtrace._mark.get("snapshot") is not taken[0], "the snapshot taken as it came on is not the mark"
