"""loopcost: every executor call charged to its function's name, the rest of the process's CPU reported as uncharged,
and the wrap's own cost per call next to nothing. A real event loop and the real default executor; made-up work only.
"""
import asyncio
import functools
import threading
import time
from typing import Any

import pytest

from command_bridge import loopcost


def _reset():
    loopcost.STATE.update(installed=False, since=None, process0=0.0, main0=0.0, main_ident=None, cost={}, parts={},
                          thread0={}, ended={}, threads_at=None, threads=None)


@pytest.fixture(autouse=True)
def fresh():
    _reset()
    yield
    _reset()


def _spin(ms):
    """Burn `ms` of THIS thread's CPU, not of wall time: on a loaded machine or at below-normal priority a wall-time
    spin gets a fraction of its CPU (2 x 60 ms once read 0.062 s), and the thresholds below are CPU."""
    end = time.thread_time() + ms / 1000
    n = 0
    while time.thread_time() < end:
        n += 1
    return n


def made_up_poll():
    return _spin(60)


def made_up_sweep(ms):
    return _spin(ms)


def test_names_are_the_function_its_partial_and_to_threads_inner_function():
    assert loopcost.name_of(made_up_poll) == "tests.test_loopcost.made_up_poll"
    assert loopcost.name_of(functools.partial(made_up_sweep, 5)) == "tests.test_loopcost.made_up_sweep"
    import contextvars
    ctx = contextvars.copy_context()
    assert loopcost.name_of(functools.partial(ctx.run, made_up_sweep, 5)) == "tests.test_loopcost.made_up_sweep"
    from command_bridge import fleet
    assert loopcost.name_of(fleet._repo_dirty) == "fleet._repo_dirty", "the package prefix is dropped"


def test_executor_calls_are_charged_by_name_and_the_rest_reported():
    async def go():
        loop = asyncio.get_running_loop()
        loopcost.install(loop)
        loopcost.install(loop)                                    # twice: wrapped once
        await loop.run_in_executor(None, made_up_poll)
        await loop.run_in_executor(None, made_up_poll)
        await asyncio.to_thread(made_up_sweep, 40)
        t = threading.Thread(target=_spin, args=(100,), daemon=True)
        t.start()                                                 # a thread the wrap never sees: 100 ms of its CPU
        t.join()
        return loopcost.snapshot()
    snap = asyncio.run(go())
    assert snap is not None, "installed, so a snapshot"
    top ={r["name"]: r for r in snap["top"]}
    poll, sweep = top["tests.test_loopcost.made_up_poll"], top["tests.test_loopcost.made_up_sweep"]
    assert poll["calls"] == 2 and poll["cpu_s"] > 0.08 and poll["wall_s"] >= poll["cpu_s"] * 0.8
    assert not [n for n in top if n.startswith("loopcost.")], "installed twice, wrapped once: the wrap is never charged"
    assert sweep["calls"] == 1 and sweep["cpu_s"] > 0.02
    assert snap["main_thread_cpu_s"] is not None and snap["uncharged_cpu_s"] > 0.05, "the unseen thread is a remainder"
    assert snap["process_cpu_s"] >= snap["charged_cpu_s"] + snap["uncharged_cpu_s"] - 0.01


def made_up_tick():
    """A charged call with two named parts, one starting a herdr process, and some work outside any part."""
    with loopcost.part("tick.read"):
        _spin(40)
        loopcost.note_herdr()
    with loopcost.part("tick.judge"):
        _spin(20)
    _spin(20)
    loopcost.note_herdr()                                         # outside a part: counted to none


def test_a_charged_call_s_parts_have_rows_of_their_own_and_are_not_counted_twice():
    """The live alert tick read 0.54 s a call and no row said which part spent it: its parts are charged by name, under
    `parts`, apart from `top`, so charged_cpu_s still counts the call once."""
    async def go():
        loop = asyncio.get_running_loop()
        loopcost.install(loop)
        await loop.run_in_executor(None, made_up_tick)
        await loop.run_in_executor(None, made_up_tick)
        return loopcost.snapshot()
    snap = asyncio.run(go())
    assert snap is not None
    parts = {r["name"]: r for r in snap["parts"]}
    read, judge = parts["tick.read"], parts["tick.judge"]
    assert read["calls"] == 2 and read["cpu_s"] > 0.06 and read["herdr"] == 2
    assert judge["calls"] == 2 and judge["cpu_s"] > 0.02 and judge["herdr"] == 0
    tick = {r["name"]: r for r in snap["top"]}["tests.test_loopcost.made_up_tick"]
    assert tick["cpu_s"] >= read["cpu_s"] + judge["cpu_s"] - 0.04, "the call holds its parts"
    assert snap["charged_cpu_s"] < tick["cpu_s"] + 0.04, "parts are not added to the charged total"
    assert not [n for n in parts if not n.startswith("tick.")], "nothing outside a part is charged to one"


def test_a_part_inside_a_part_charges_both_and_its_herdr_to_the_inner_one():
    with loopcost.part("outer"):
        with loopcost.part("inner"):
            _spin(20)
            loopcost.note_herdr()
        loopcost.note_herdr()
    p = dict(loopcost.STATE["parts"].items())
    assert p["inner"][3] == 1 and p["outer"][3] == 1
    assert p["outer"][1] >= p["inner"][1] - 0.016


def test_a_part_that_raises_is_still_charged():
    with pytest.raises(ValueError):
        with loopcost.part("broke"):
            raise ValueError("x")
    assert loopcost.STATE["parts"]["broke"][0] == 1
    with loopcost.part("after"):
        loopcost.note_herdr()
    assert loopcost.STATE["parts"]["after"][3] == 1 and loopcost.STATE["parts"]["broke"][3] == 0, \
        "the raise left this thread in no part"


def test_an_exception_is_still_charged_and_still_raised():
    def boom():
        _spin(10)
        raise ValueError("made-up")
    wrapped = loopcost.charged(boom)
    loopcost.STATE["installed"] = True
    with pytest.raises(ValueError):
        wrapped()
    assert loopcost.STATE["cost"]["tests.test_loopcost.test_an_exception_is_still_charged_and_still_raised.<locals>.boom"][0] == 1


def test_off_the_main_thread_the_unknowns_say_so():
    loopcost.STATE.update(installed=True, since=0.0, main_ident=-1)
    snap = loopcost.snapshot()
    assert snap is not None
    assert snap["main_thread_cpu_s"] is None and snap["uncharged_cpu_s"] is None
    loopcost.STATE["installed"] = False
    assert loopcost.snapshot() is None


def made_up_nap():
    time.sleep(0.3)


def test_a_call_that_waits_is_charged_its_wall_time_not_cpu():
    async def go():
        loop = asyncio.get_running_loop()
        loopcost.install(loop)
        await loop.run_in_executor(None, made_up_nap)
        return loopcost.snapshot()
    snap = asyncio.run(go())
    assert snap is not None
    [nap] = [r for r in snap["top"] if r["name"].endswith("made_up_nap")]
    assert nap["wall_s"] >= 0.28 and nap["cpu_s"] < 0.03, nap
    assert snap["charged_cpu_s"] < 0.03, "charged is the calls' CPU, never their wall time"


def test_the_loops_own_cpu_is_not_counted_as_uncharged():
    async def go():
        loopcost.install(asyncio.get_running_loop())
        _spin(200)                                                # the loop's own thread, which uncharged leaves out
        return loopcost.snapshot()
    snap = asyncio.run(go())
    assert snap is not None
    assert snap["main_thread_cpu_s"] >= 0.19 and snap["uncharged_cpu_s"] < 0.1, snap


def test_past_fifteen_names_the_costliest_come_first():
    """Rows set directly: the clock this runs on ticks every 15.6 ms on Windows, so burns a few ms apart would tie."""
    loopcost.STATE.update(installed=True, main_ident=threading.get_ident())
    # 18 names, the costlier the fewer calls (so an order by calls is the reverse), and the wall time against the CPU
    cost = {f"made_up_burn_{k:02d}": [18 - k, 0.01 * (k + 1), 1.0 - 0.01 * k] for k in range(18)}
    cost["chatty"] = [400, 0.001, 5.0]                        # the most calls and the most wall, the least CPU
    loopcost.STATE["cost"] = cost
    snap = loopcost.snapshot()
    assert snap is not None
    names = [r["name"] for r in snap["top"]]
    assert names == [f"made_up_burn_{k:02d}" for k in range(17, 2, -1)], names


def test_it_is_installed_on_a_real_serve_only():
    from command_bridge import server

    class App(dict):
        pass

    async def go():
        loop = asyncio.get_running_loop()
        bare: Any = App()
        await server._start_loopcost(bare)                        # (a test that builds the app wraps nothing)
        before = getattr(loop, "_loopcost_installed", False)
        app: Any = App()
        app["port"] = 1
        await server._start_loopcost(app)
        return before, getattr(loop, "_loopcost_installed", False)
    assert asyncio.run(go()) == (False, True)


def test_thread_names_group_a_pool_and_name_an_unnamed_thread_by_its_function():
    assert loopcost.group_of("asyncio_3") == "asyncio"
    assert loopcost.group_of("ThreadPoolExecutor-0_12") == "ThreadPoolExecutor-0"
    assert loopcost.group_of("Thread-7 (pump_out)") == "pump_out"
    assert loopcost.group_of("tts-warm") == "tts-warm" and loopcost.group_of("MainThread") == "MainThread"


def test_threads_outside_the_executor_are_named_with_their_cpu():
    """The server's own threads (engine warms, the GPU reader...) never pass the executor: each live one is read by its
    name, and one that ended is counted as an ended Python thread, never in the remainder outside them."""
    hold, early_done = threading.Event(), threading.Event()

    def work_then_wait(ms):
        _spin(ms)
        hold.wait(10)

    def early():
        _spin(100)                                                # before install: none of it is since install
        early_done.set()
        hold.wait(10)
    threading.Thread(target=early, name="made-up-early", daemon=True).start()
    early_done.wait(10)
    loop = asyncio.new_event_loop()
    loopcost.install(loop)
    loop.close()
    pool = [threading.Thread(target=work_then_wait, args=(60,), name=f"made-up-pool_{i}", daemon=True)
            for i in range(2)]
    unnamed = threading.Thread(target=work_then_wait, args=(40,), daemon=True)
    ended = threading.Thread(target=_spin, args=(80,), daemon=True)
    try:
        for t in (*pool, unnamed, ended):
            t.start()
        ended.join()
        time.sleep(0.3)                                           # (the live ones are now waiting, their CPU spent)
        snap = loopcost.snapshot()
    finally:
        hold.set()
    assert snap is not None
    threads = {r["name"]: r for r in snap["threads"]}
    assert threads["made-up-pool"]["n"] == 2 and threads["made-up-pool"]["cpu_s"] >= 0.11, threads
    assert threads["work_then_wait"]["n"] == 1 and threads["work_then_wait"]["cpu_s"] >= 0.035, threads
    ended = {r["name"]: r for r in snap["ended_threads"]["by_name"]}
    assert "_spin" not in threads and ended["_spin"]["n"] == 1 and ended["_spin"]["cpu_s"] >= 0.07, \
        "the ended thread is an ended Python thread"
    assert threads["made-up-early"]["cpu_s"] < 0.03, "CPU from before install is not counted"
    cpus = [r["cpu_s"] for r in snap["threads"]]
    assert cpus == sorted(cpus, reverse=True)
    rest = snap["process_cpu_s"] - sum(cpus) - snap["ended_threads"]["cpu_s"]
    assert snap["outside_python_threads_cpu_s"] <= rest + 0.02, "outside is what no live or ended Python thread used"


def test_every_live_python_thread_s_native_id_is_listed_so_the_rest_are_native():
    """scripts/threadcpu.py reads every thread from outside; with these ids it marks the others as a library's."""
    hold = threading.Event()
    loop = asyncio.new_event_loop()
    loopcost.install(loop)
    loop.close()
    pool = [threading.Thread(target=hold.wait, args=(10,), name=f"made-up-ids_{i}", daemon=True) for i in range(2)]
    try:
        for t in pool:
            t.start()
        time.sleep(0.1)
        table = loopcost.threads_table()
    finally:
        hold.set()
    rows = {r["name"]: r for r in table["threads"]}
    assert rows["made-up-ids"]["native_ids"] == sorted(t.native_id or 0 for t in pool)
    assert {threading.main_thread().native_id, *(t.native_id for t in pool)} <= set(table["python_native_ids"])


def test_an_ended_thread_reports_once_and_its_install_time_base_goes_with_it():
    """A thread alive at install that ends later: its CPU since install is ended CPU, and its base is dropped, so a new
    thread reusing its native id is not charged against it."""
    go, done = threading.Event(), threading.Event()

    def alive_at_install():
        _spin(40)                                                # before install: not counted
        done.set()
        go.wait(10)
        _spin(60)                                                # after install: counted when it ends
    loopcost._hook_thread_exit()        # (in before the thread starts; one already running when it goes in isn't seen)
    t = threading.Thread(target=alive_at_install, name="made-up-old", daemon=True)
    t.start()
    done.wait(10)
    loop = asyncio.new_event_loop()
    loopcost.install(loop)
    loop.close()
    assert t.native_id in loopcost.STATE["thread0"]
    go.set()
    t.join()
    ended = loopcost.STATE["ended"]["made-up-old"]
    assert ended[0] == 1 and 0.05 <= ended[1] < 0.09, ended
    assert t.native_id not in loopcost.STATE["thread0"]


def test_a_python_without_the_private_bootstrap_still_installs(monkeypatch):
    """`install` runs at server startup and hooks a PRIVATE method. A Python without it must cost only the ended-thread
    numbers: no AttributeError, no hook, the rest of the install done."""
    monkeypatch.setattr(loopcost, "_EXIT_HOOKED", False)
    monkeypatch.delattr(threading.Thread, "_bootstrap_inner")      # restored after; no thread starts in between
    loop = asyncio.new_event_loop()
    try:
        loopcost.install(loop)                                      # the server's path
    finally:
        loop.close()
    assert loopcost._EXIT_HOOKED is False
    assert loopcost.STATE["installed"] is True and getattr(loop, "_loopcost_installed", False) is True


def test_before_install_an_ending_thread_reports_nothing():
    loopcost._hook_thread_exit()
    t = threading.Thread(target=_spin, args=(20,), name="made-up-uninstalled", daemon=True)
    t.start()
    t.join()
    assert loopcost.STATE["ended"] == {}


def test_the_thread_table_is_read_again_only_after_its_interval(monkeypatch):
    loop = asyncio.new_event_loop()
    loopcost.install(loop)
    loop.close()
    reads = []
    monkeypatch.setattr(loopcost, "threads_table", lambda: reads.append(1) or {"threads": [],
                                                                             "outside_python_threads_cpu_s": 0.0})
    first = loopcost.snapshot()
    second = loopcost.snapshot()
    assert first is not None and second is not None
    assert len(reads) == 1 and first["threads_read_at"] == second["threads_read_at"]
    mono, wall = loopcost.STATE["threads_at"]
    loopcost.STATE["threads_at"] = (mono - loopcost.THREADS_EVERY_S, wall)
    loopcost.snapshot()
    assert len(reads) == 2


def test_its_numbers_moving_never_wake_a_watch():
    """loop_cost grows with every executor call, so it is volatile: a status push for it alone would wake every watch
    a few times a second with nothing new (spec 057)."""
    from command_bridge import server
    a = {"loop_cost": {"process_cpu_s": 1.0, "top": []}, "turns_logged": 3}
    b = {"loop_cost": {"process_cpu_s": 2.5, "top": [{"name": "fleet._repo_dirty", "calls": 1}]}, "turns_logged": 3}
    assert server._status_sig(a) == server._status_sig(b)
    assert server._status_sig(a) != server._status_sig({**a, "turns_logged": 4}), "the signature still sees news"


def test_the_wrap_costs_next_to_nothing_per_call():
    """The lead's ask: show its own overhead. A no-op called a million times bare and wrapped; the difference per call."""
    def noop():
        return None
    wrapped = loopcost.charged(noop)
    n = 200_000
    t0 = time.perf_counter()
    for _ in range(n):
        noop()
    bare = time.perf_counter() - t0
    t0 = time.perf_counter()
    for _ in range(n):
        wrapped()
    per_call_us = (time.perf_counter() - t0 - bare) / n * 1e6
    print(f"loopcost overhead per call: {per_call_us:.2f} us")
    assert per_call_us < 20, per_call_us   # executor calls happen a few times a second; 20 us each is nothing


def test_every_board_part_shows_whatever_its_rank_and_others_stay_cut_at_the_top():
    """A part that waits on a child process (git) costs the server thread no CPU: cut at the top 15 by CPU, it fell out
    with the wall time that is all it tells. The board's parts all show; any other part is still cut."""
    async def go():
        loop = asyncio.get_running_loop()
        loopcost.install(loop)
        for i in range(20):
            loopcost.STATE["parts"][f"busy.{i}"] = [1, 1.0 + i, 1.0 + i, 0]
        loopcost.STATE["parts"]["board.source.git"] = [19, 0.0, 5.0, 0]
        loopcost.STATE["parts"]["idle.other"] = [19, 0.0, 5.0, 0]
        return loopcost.snapshot()
    snap = asyncio.run(go())
    assert snap is not None
    names = [r["name"] for r in snap["parts"]]
    assert "board.source.git" in names and {r["name"]: r for r in snap["parts"]}["board.source.git"]["wall_s"] == 5.0
    assert "idle.other" not in names and len(names) == loopcost.TOP + 1
