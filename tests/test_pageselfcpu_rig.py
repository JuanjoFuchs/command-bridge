"""scripts/pageselfcpu.py's guards, with no server and no browser: it counts a server as its own only when its own dir's
runtime file names the port and a pid it started, and it refuses a port something already holds."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import socket
import sys

import psutil
import pytest

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture(scope="module")
def rig():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("pageselfcpu_rig", SCRIPTS / "pageselfcpu.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(SCRIPTS))


@pytest.fixture
def listening():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    yield s.getsockname()[1]
    s.close()


def _runtime(d: pathlib.Path, port: int, pid: int) -> None:
    (d / "sessions").mkdir(exist_ok=True)
    (d / "sessions" / f"main{'.server.json'}").write_text(json.dumps({"port": port, "pid": pid}), encoding="utf-8")


def test_a_scratch_server_takes_8810_to_8819_only(rig):
    """TNI's tests own 8788 to 8799: a scratch server on 8797 broke a TNI slow run."""
    for port in (8810, 8812, 8819):
        assert rig.port_refused(port) is None, port
    for port in (8765, 8797, 8799, 8809, 8820):
        assert "8810 to 8819" in rig.port_refused(port), port


def test_a_busy_port_is_seen(rig, listening):
    assert rig.port_busy(listening)


def test_the_server_is_ours_only_with_our_runtime_file_our_pid_and_the_port(rig, listening, tmp_path):
    me = os.getpid()
    assert not rig.own_server_up(str(tmp_path), listening, me), "no runtime file yet: not up"
    _runtime(tmp_path, listening, me)
    assert rig.own_server_up(str(tmp_path), listening, me)
    assert not rig.own_server_up(str(tmp_path), listening + 1, me), "another port: not ours"


def test_a_server_this_run_did_not_start_is_not_ours(rig, listening, tmp_path):
    other = psutil.Process().ppid()                   # alive, but not in this run's process tree
    _runtime(tmp_path, listening, other)
    assert not rig.own_server_up(str(tmp_path), listening, os.getpid())


def test_the_tree_holds_the_launcher_and_its_descendants(rig):
    pids = [p.pid for p in rig.tree(os.getpid())]
    assert pids[0] == os.getpid()
    assert rig.tree(2 ** 31 - 1) == [], "a pid that is gone: nothing to stop"


@pytest.mark.skipif(__import__("shutil").which("node") is None, reason="node not installed")
def test_check_b_passes_the_probes_own_count_on_a_perfect_page(rig):
    """PROBE_B run in node over a page whose every frame callback runs once: check B must pass on what it returns. It
    expected one more callback than the probe ever asks for, so a perfect page failed it."""
    import subprocess
    js = ("const q = []; var requestAnimationFrame = (cb) => q.push(cb);"
          "var setTimeout = (fn) => { while (q.length) q.shift()(); fn(); };"
          f"({rig.PROBE_B})().then((got) => console.log(JSON.stringify(got)));")
    got = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert got == {"asked": rig.B_N, "ran": rig.B_N}
    assert rig.b_ok(got)
    assert not rig.b_ok({"asked": rig.B_N, "ran": rig.B_N - 1}), "a callback that never ran fails it"
    assert not rig.b_ok({"asked": rig.B_N, "ran": rig.B_N + 1}), "one that ran twice fails it"
