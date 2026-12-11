"""scripts/threadcpu.py's pure parts: CPU per thread over a window, and CPU summed by the module a thread started in."""
from __future__ import annotations

import importlib.util
import os
import pathlib
import threading

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "threadcpu.py"
_spec = importlib.util.spec_from_file_location("threadcpu", SCRIPT)
assert _spec is not None and _spec.loader is not None
tc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tc)

MODS = [(0x1000, 0x1000, "ucrtbase.dll"), (0x5000, 0x2000, "onnxruntime.dll")]


def test_a_thread_s_cpu_is_what_it_used_in_the_window():
    assert tc.cpu_deltas({1: 2.0, 2: 5.0}, {1: 3.5, 2: 5.0}) == {1: 1.5, 2: 0.0}


def test_a_thread_born_in_the_window_counts_from_zero_and_one_that_ended_is_dropped():
    assert tc.cpu_deltas({1: 2.0, 9: 4.0}, {1: 2.0, 3: 0.7}) == {1: 0.0, 3: 0.7}


def test_the_module_is_the_image_that_holds_the_start_address():
    assert tc.module_of(0x5000, MODS) == "onnxruntime.dll"
    assert tc.module_of(0x6FFF, MODS) == "onnxruntime.dll"
    assert tc.module_of(0x7000, MODS) == "unknown", "one past the image's end is not in it"
    assert tc.module_of(0x1800, MODS) == "ucrtbase.dll"
    assert tc.module_of(None, MODS) == "unknown"


def test_cpu_is_summed_by_start_module_busiest_first():
    deltas = {1: 0.5, 2: 10.0, 3: 9.0, 4: 0.0, 5: 1.0}
    starts = {1: 0x1100, 2: 0x5100, 3: 0x5200, 4: 0x5300, 5: None}
    rows = tc.by_module(deltas, starts, MODS)
    assert rows == [{"module": "onnxruntime.dll", "cpu_s": 19.0, "threads": 3, "busy_threads": 2},
                    {"module": "unknown", "cpu_s": 1.0, "threads": 1, "busy_threads": 1},
                    {"module": "ucrtbase.dll", "cpu_s": 0.5, "threads": 1, "busy_threads": 1}]


def test_the_python_threads_ids_split_python_from_native_cpu():
    deltas = {1: 2.0, 2: 3.0, 3: 0.5}
    assert tc.split_python(deltas, {1, 3}) == {"python_cpu_s": 2.5, "native_cpu_s": 3.0, "native_threads": 1}
    assert tc.split_python(deltas, None) is None, "unknown ids: no split, never all-native"


SERIES = [(100.0, {1: 1.0, 2: 5.0}),
          (110.0, {1: 1.2, 2: 5.0, 7: 0.1}),       # 7 born in the window
          (120.0, {1: 1.3, 2: 5.0, 7: 3.4}),       # 7 bursts: 3.3 s in one step
          (130.0, {1: 1.3, 2: 5.5})]               # 7 gone before the last read


def test_a_thread_that_lived_only_inside_the_window_is_counted_up_to_its_last_read():
    tot = tc.series_totals(SERIES)
    assert tot[7] == pytest.approx(3.4), "two reads at the ends never see it; the steps do"
    assert tot[1] == pytest.approx(0.3) and tot[2] == pytest.approx(0.5)
    assert 7 not in tc.cpu_deltas(SERIES[0][1], SERIES[-1][1]), "what the window's two ends alone would miss"


def test_each_step_is_its_own_cpu_and_a_newborn_counts_from_zero():
    gains = tc.step_gains(SERIES)
    assert [t for t, _ in gains] == [110.0, 120.0, 130.0]
    assert gains[0][1][7] == pytest.approx(0.1)
    assert gains[1][1][7] == pytest.approx(3.3)
    assert 7 not in gains[2][1]


def test_a_thread_missed_by_one_read_is_measured_from_the_last_read_that_saw_it():
    """A read that couldn't open a long-lived thread is a gap, never a rebirth: from 0 it would be a 100 s burst."""
    gaps = [(0.0, {4: 100.0}), (5.0, {}), (10.0, {4: 100.25}), (15.0, {4: 100.5})]
    assert [g.get(4) for _, g in tc.step_gains(gaps)] == [None, pytest.approx(0.25), pytest.approx(0.25)]
    assert tc.bursts(gaps, 0.5) == []
    assert tc.series_totals(gaps)[4] == pytest.approx(0.5)


def test_a_burst_is_a_step_where_one_thread_used_at_least_the_threshold_with_its_time():
    assert tc.bursts(SERIES, 0.5) == [{"from_s": 10.0, "at_s": 20.0, "tid": 7, "cpu_s": 3.3},
                                      {"from_s": 20.0, "at_s": 30.0, "tid": 2, "cpu_s": 0.5}], "at the threshold counts"
    assert tc.bursts(SERIES, 0.75) == [{"from_s": 10.0, "at_s": 20.0, "tid": 7, "cpu_s": 3.3}]
    assert tc.bursts(SERIES, 5.0) == [] and tc.bursts([], 0.5) == []


def test_python_threads_are_named_by_loop_cost_group():
    lc = {"threads": [{"name": "gatherer-fetch", "native_ids": [11]}, {"name": "asyncio loop", "native_ids": [3, 4]}],
          "python_native_ids": [3, 4, 11]}
    assert tc.python_names(lc) == {11: "gatherer-fetch", 3: "asyncio loop", 4: "asyncio loop"}
    assert tc.python_names(None) == {} and tc.python_names({}) == {}


def test_one_read_keys_cpu_and_start_by_id_and_creation_time_so_a_reused_id_is_a_new_thread():
    assert tc.key_threads({5: (100, 2.0, 0x1100)}) == ({(5, 100): 2.0}, {(5, 100): 0x1100})
    assert tc.key_threads({5: (900, 0.25, 0x5100)}) == ({(5, 900): 0.25}, {(5, 900): 0x5100}), \
        "the id reused: a new key, with the new thread's own CPU and start"
    assert tc.key_threads({}) == ({}, {})


def _fake_run(loop_cost=True, lc_every=0.0):
    """Four reads 10 s apart on made-up threads: 1 is Python's asyncio loop throughout; id 7 is a Python fetch thread
    that bursts and ends, then Windows hands id 7 to a native thread that starts in another module. Each read gives a
    thread's (creation time, CPU so far, start address) together, as thread_reads does through one handle."""
    reads = iter([{1: (10, 1.0, 0x1100)},
                  {1: (10, 1.25, 0x1100), 7: (70, 0.25, 0x1200)},
                  {1: (10, 1.5, 0x1100), 7: (70, 3.5, 0x1200)},
                  {1: (10, 1.75, 0x1100), 7: (99, 0.5, 0x5100)}])
    lcs = iter([{"threads": [{"name": "loop", "native_ids": [1]}], "python_native_ids": [1]},
                {"threads": [{"name": "loop", "native_ids": [1]}, {"name": "fetch", "native_ids": [7]}],
                 "python_native_ids": [1, 7]},
                {"threads": [{"name": "loop", "native_ids": [1]}, {"name": "fetch", "native_ids": [7]}],
                 "python_native_ids": [1, 7]},
                {"threads": [{"name": "loop", "native_ids": [1]}], "python_native_ids": [1]}])
    clock = {"t": 0.0}

    def sleep(s):
        clock["t"] += s
    run = tc.run_steps(30.0, 10.0, lambda: next(reads), (lambda: next(lcs)) if loop_cost else None,
                       clock=lambda: clock["t"], sleep=sleep, lc_every=lc_every)
    return run, None


def test_the_step_loop_keeps_each_thread_s_start_and_tags_python_as_each_step_lists_it():
    run, _ = _fake_run()
    assert len(run["samples"]) == 4 and [t for t, _ in run["samples"]] == [0.0, 10.0, 20.0, 30.0]
    assert run["starts"] == {(1, 10): 0x1100, (7, 70): 0x1200, (7, 99): 0x5100}, \
        "the reused id has the start of its own read, never the dead thread's"
    assert run["python"] == {(1, 10), (7, 70)}, "the reused id 7 is native: no step listed it as Python's"
    assert run["names"] == {(1, 10): "loop", (7, 70): "fetch"}
    assert tc.series_totals(run["samples"])[(7, 99)] == pytest.approx(0.5), "the new thread counts from 0"


def test_a_thread_s_start_is_kept_from_the_first_read_that_saw_it():
    reads = iter([{3: (30, 0.5, 0x1100)}, {3: (30, 0.75, None)}])
    clock = {"t": 0.0}
    run = tc.run_steps(10.0, 10.0, lambda: next(reads), clock=lambda: clock["t"],
                       sleep=lambda s: clock.update(t=clock["t"] + s))
    assert run["starts"] == {(3, 30): 0x1100}, "a later read that couldn't get the start doesn't erase it"


def test_without_loop_cost_the_step_loop_knows_no_python_threads():
    run, _ = _fake_run(loop_cost=False)
    assert run["python"] is None and run["names"] == {}


def test_the_report_tags_each_burst_with_its_thread_s_module_python_and_name():
    run, _ = _fake_run()
    deltas = tc.series_totals(run["samples"])
    rep = tc.thread_report(deltas, run["starts"], MODS, 30.0, run["python"], run["names"], 5, run["samples"], 1.0)
    assert rep["bursts"] == [{"from_s": 10.0, "at_s": 20.0, "tid": 7, "cpu_s": 3.25, "module": "ucrtbase.dll",
                              "python": True, "name": "fetch"}]
    reused = [r for r in rep["busiest"] if r["tid"] == 7 and r["module"] == "onnxruntime.dll"]
    assert reused == [{"tid": 7, "module": "onnxruntime.dll", "python": False, "cpu_s": 0.5, "pct_core": 1.7}]
    assert rep["threads"] == 3 and rep["python_vs_native"] == {"python_cpu_s": 4.25, "native_cpu_s": 0.5,
                                                               "native_threads": 1}
    assert "bursts" not in tc.thread_report(deltas, run["starts"], MODS, 30.0, None, {}, 5)


def test_loop_cost_is_read_at_the_ends_and_at_most_every_lc_every_never_every_step():
    """The read is a status --debug the server works to answer, so read every step it could be the burst itself."""
    run, _ = _fake_run(lc_every=60.0)
    assert run["lc_at"] == [0.0, 30.0], "the first and the last step only, inside a 30 s window"
    run15, _ = _fake_run(lc_every=15.0)
    assert run15["lc_at"] == [0.0, 20.0, 30.0], "then every 15 s: not at 10, at 20, and the last"


def test_a_burst_near_a_status_read_is_marked_and_one_away_from_it_is_not():
    near = tc.thread_report({}, {}, MODS, 30.0, None, {}, 5, SERIES, 0.5, lc_at=[100.0, 120.5])
    assert [(b["at_s"], b["near_status_read"]) for b in near["bursts"]] == [(20.0, True), (30.0, True)], \
        "120.5 lies in the step 110..120 (half a second after it) and in 120..130"
    far = tc.thread_report({}, {}, MODS, 30.0, None, {}, 5, SERIES, 0.5, lc_at=[100.0, 131.5])
    assert [(b["at_s"], b["near_status_read"]) for b in far["bursts"]] == [(20.0, False), (30.0, False)], \
        "100.0 is 10 s before the first burst step; 131.5 is 1.5 s after the last"
    assert "near_status_read" not in tc.thread_report({}, {}, MODS, 30.0, None, {}, 5, SERIES, 0.5)["bursts"][0]
    assert tc.near_any(10.0, 20.0, [21.0]) and not tc.near_any(10.0, 20.0, [21.01])


@pytest.mark.skipif(os.name != "nt", reason="the thread reads are Windows calls")
def test_on_this_process_one_read_gives_each_thread_a_stable_creation_its_cpu_and_its_start():
    pid = os.getpid()
    a = tc.thread_reads(pid)
    sum(i * i for i in range(200_000))                 # some CPU on this thread between the reads
    b = tc.thread_reads(pid)
    me = threading.get_native_id()
    assert me in a and me in b, "this thread is read"
    assert all(a[t][0] == b[t][0] and a[t][0] > 0 for t in a.keys() & b.keys()), "creation times stable and real"
    assert b[me][1] >= a[me][1] > 0, "the CPU grows"
    assert abs(b[me][1] - tc.thread_times(pid)[me]) < 0.5, "the same CPU psutil reads"
    assert b[me][2] == tc.start_addresses([me])[me], "the same start the separate read gives"


@pytest.mark.skipif(os.name != "nt", reason="the start-address read is a Windows call")
def test_on_this_process_every_thread_is_read_and_python_s_own_starts_in_a_known_module():
    """A read of this test's own process: proves the Windows calls answer, with nothing else touched."""
    pid = os.getpid()
    times = tc.thread_times(pid)
    starts = tc.start_addresses(times)
    mods = tc.modules(pid)
    assert set(starts) == set(times) and mods, "every thread was looked up and the module list is not empty"
    names = {tc.module_of(a, mods) for a in starts.values()}
    assert names - {"unknown"}, f"at least one thread starts inside a loaded module: {names}"
