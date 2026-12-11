"""scripts/fetchcpu.py's own parts: the gatherer stand-in's tag and answers, the counting, and the per-minute sums. The run
itself (a server, a page) is a page harness, never a test here."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import fetchcpu as fc  # noqa: E402

DOC = {"schema": 1, "seq": 40, "t": 1.0, "agents": []}


def test_the_tag_is_the_tni_gatherers():
    """The same strings the TNI gatherer's tag and Command Bridge's entities_tag are held to."""
    assert fc.tag_of(7, 1000000000.25) == '"7-1000000000.25"'
    assert fc.tag_of(7, 1000000000) == '"7-1000000000"'


def test_the_stand_in_publishes_a_new_seq_and_tag_from_the_fixture():
    s = fc.Stand(dict(DOC), tags=True)
    assert s.seq == 41 and json.loads(s.text)["seq"] == 41 and s.tag.startswith('"41-')
    s.publish(42)
    assert s.seq == 42 and json.loads(s.text)["seq"] == 42 and s.tag.startswith('"42-')


def test_it_answers_304_to_its_current_tag_and_counts_who_asked():
    s = fc.Stand(dict(DOC), tags=True)
    status, headers, body = s.answer("Python-urllib/3.11", None)
    assert status == 200 and headers["ETag"] == s.tag and json.loads(body)["seq"] == s.seq
    status, headers, body = s.answer("Python-urllib/3.11", s.tag)
    assert status == 304 and body == b"" and headers["ETag"] == s.tag
    old = s.tag
    s.publish(s.seq + 1)
    assert s.answer("Python-urllib/3.11", old)[0] == 200, "an older tag gets the whole new snapshot"
    assert s.answer("Python/3.11 aiohttp/3.9", s.tag)[0] == 304
    assert s.snapshot() == {"fetch_200": 2, "fetch_304": 1, "other_304": 1}


def test_an_old_gatherer_knows_no_tags():
    s = fc.Stand(dict(DOC), tags=False)
    status, headers, _ = s.answer("Python-urllib/3.11", s.tag)
    assert status == 200 and "ETag" not in headers


def test_counts_between_and_per_minute():
    assert fc.counts_between({"fetch_200": 3}, {"fetch_200": 5, "fetch_304": 2}) == {"fetch_200": 2, "fetch_304": 2}
    assert fc.counts_between({"fetch_200": 3}, {"fetch_200": 3}) == {}
    assert fc.per_minute(27, 60) == 27.0 and fc.per_minute(9, 120) == 4.5 and fc.per_minute(5, 0) == 0.0


def test_the_server_pid_is_the_process_of_the_tree_that_listens_on_the_port():
    """Not the launcher's last child: the one that holds the port (this test process, listening, stands in)."""
    import socket

    import pytest
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert fc.server_pid(os.getpid(), port) == os.getpid()
    with pytest.raises(RuntimeError, match="listens on port"):
        fc.server_pid(os.getpid(), port)


def test_a_listener_outside_the_runs_tree_is_never_its_server():
    """Another process holds the port (this test process, listening) while the run's tree (a sleeping child standing in
    for the launcher) holds nothing: the run must fail, never measure the other process."""
    import socket
    import subprocess

    import pytest
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            with pytest.raises(RuntimeError, match="listens on port"):
                fc.server_pid(child.pid, s.getsockname()[1])
    finally:
        child.kill()
        child.wait(10)


LC_OLD = {"threads": [{"name": "asyncio", "n": 8, "cpu_s": 3.0}], "threads_read_at": 100.0,
          "ended_threads": {"n": 40, "cpu_s": 2.0, "by_name": [{"name": "gatherer-fetch", "n": 30, "cpu_s": 1.5}]}}
LC_NEW = {"threads": [{"name": "gatherer-fetch", "n": 1, "cpu_s": 0.2}], "threads_read_at": 160.0,
          "ended_threads": {"n": 2, "cpu_s": 0.1, "by_name": []}}


def test_the_fetch_threads_are_read_from_the_servers_own_table():
    old, new = fc.fetch_threads(LC_OLD), fc.fetch_threads(LC_NEW)
    assert (old["ended_n"], old["fetch_ended_n"], old["fetch_ended_cpu_s"], old["fetch_live_n"]) == (40, 30, 1.5, None)
    assert (new["fetch_live_n"], new["fetch_live_cpu_s"], new["fetch_ended_n"]) == (1, 0.2, None)
    assert old["read_at"] == 100.0 and fc.fetch_threads({})["ended_n"] is None


def test_growth_is_the_windows_and_none_where_a_side_cannot_say():
    a = fc.fetch_threads(LC_OLD)
    b = fc.fetch_threads({**LC_OLD, "threads_read_at": 160.0,
                          "ended_threads": {"n": 67, "cpu_s": 2.9, "by_name": [{"name": "gatherer-fetch", "n": 57, "cpu_s": 2.4}]}})
    g = fc.growth(a, b)
    assert (g["ended_n"], g["fetch_ended_n"], g["fetch_ended_cpu_s"]) == (27, 27, 0.9)
    assert fc.growth(fc.fetch_threads(LC_NEW), fc.fetch_threads(LC_NEW))["fetch_ended_n"] is None


def test_cost_growth_is_each_rows_window_costliest_first():
    a = {"top": [{"name": "build", "calls": 10, "cpu_s": 1.0}], "parts": [], "process_cpu_s": 5.0, "uncharged_cpu_s": None}
    b = {"top": [{"name": "build", "calls": 40, "cpu_s": 4.0}, {"name": "new", "calls": 2, "cpu_s": 0.5}],
         "parts": [{"name": "tick", "calls": 3, "cpu_s": 0.2}], "process_cpu_s": 9.5, "uncharged_cpu_s": 1.0}
    g = fc.cost_growth(a, b)
    assert g["top"] == [{"name": "build", "calls": 30, "cpu_s": 3.0}]
    assert g["parts"] == []
    assert g["process_cpu_s"] == 4.5 and g["uncharged_cpu_s"] is None


def test_a_row_in_only_one_read_was_outside_the_top_and_is_never_counted_from_zero():
    """loop_cost keeps its 15 costliest rows: one entering the list has its whole lifetime behind it, one leaving still runs."""
    a = {"top": [{"name": "stays", "calls": 10, "cpu_s": 1.0}, {"name": "leaves", "calls": 5, "cpu_s": 0.9}], "parts": []}
    b = {"top": [{"name": "stays", "calls": 12, "cpu_s": 1.5}, {"name": "enters", "calls": 900, "cpu_s": 120.0}], "parts": []}
    g = fc.cost_growth(a, b)
    assert g["top"] == [{"name": "stays", "calls": 2, "cpu_s": 0.5}], "no 120 s of lifetime read as the window's"
    assert g["top_outside_top"] == [{"name": "enters", "missing_in": "a"}, {"name": "leaves", "missing_in": "b"}]
    assert g["parts_outside_top"] == []


def test_cost_growth_names_each_thread_groups_window_cpu_live_and_ended():
    a = {"threads": [{"name": "asyncio", "n": 8, "cpu_s": 2.0}], "ended_threads": {"by_name": [{"name": "warm", "n": 1, "cpu_s": 0.5}]},
         "outside_python_threads_cpu_s": 1.0}
    b = {"threads": [{"name": "asyncio", "n": 8, "cpu_s": 2.5}, {"name": "gatherer-fetch", "n": 1, "cpu_s": 0.3}],
         "ended_threads": {"by_name": [{"name": "warm", "n": 2, "cpu_s": 6.5}]}, "outside_python_threads_cpu_s": 1.4}
    g = fc.cost_growth(a, b)
    assert g["threads"] == [{"name": "warm", "cpu_s": 6.0}, {"name": "asyncio", "cpu_s": 0.5}, {"name": "gatherer-fetch", "cpu_s": 0.3}]
    assert g["outside_python_threads_cpu_s"] == 0.4
