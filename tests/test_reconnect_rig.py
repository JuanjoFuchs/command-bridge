"""The reconnect rig (scripts/reconnect_rig.py) never leaves a server behind and never drives one it did not start.

A server that never answers is killed by `stop()` and its temp dir removed; a port somebody already holds is refused
before anything starts, since a rig that found a server answering there would drive THAT one. No server, no browser:
the "server" here is a sleeping python, the held port a plain listening socket."""
import importlib.util
import os
import pathlib
import socket
import sys

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "reconnect_rig.py"
spec = importlib.util.spec_from_file_location("reconnect_rig", SCRIPT)
assert spec and spec.loader
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)


def test_a_server_that_never_answers_is_killed_and_its_dir_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(rr.harness_voice, "env", dict)       # (it never speaks: a machine with no voice runs this too)
    never = tmp_path / "never.py"
    never.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    port = _free_port()
    rig = rr.Rig(port, run=str(never), up_s=1.5)
    try:
        with pytest.raises(SystemExit):
            rig.start()
        assert rig.server is not None and rig.server.poll() is None, "still running until stop"
    finally:
        rig.stop()
    assert rig.server.poll() is not None, "stop() killed the server it started"
    assert not os.path.exists(rig.dir), "and removed its temp dir"


def test_a_held_port_is_refused_and_a_free_one_is_not():
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # the way a stock server binds
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    try:
        assert rr.port_free(held.getsockname()[1]) is False
    finally:
        held.close()
    assert rr.port_free(_free_port()) is True


def test_main_refuses_the_live_port_and_a_busy_one(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["reconnect_rig.py", "--port", "8765"])
    with pytest.raises(SystemExit, match="live"):
        rr.main()
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    try:
        monkeypatch.setattr(sys, "argv", ["reconnect_rig.py", "--port", str(held.getsockname()[1]),
                                          "--proxy", str(_free_port())])
        with pytest.raises(SystemExit, match="in use"):
            rr.main()
    finally:
        held.close()


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_a_scenario_that_hangs_fails_naming_its_step_and_the_next_runs_on_a_fresh_server(monkeypatch, capsys):
    """A rig that hung five minutes in silence named nothing. Each scenario has a hard bound: past it, it fails with
    the step it was on, its server is killed, and the next scenario starts on a new one."""
    import argparse
    import asyncio
    made, stopped = [], []

    class FakeRig:
        def __init__(self, port):
            made.append(self)
            self.dir = f"dir-{len(made)}"

        def start(self):
            pass

        def stop(self):
            stopped.append(self)

        def cli(self, *a):
            return {}

    class FakeProxy:
        def __init__(self, listen, target):
            self.conns = []

        async def start(self):
            pass

        async def stop(self):
            pass

    async def stuck(rig, proxy):
        rr.at("R1 waiting on something that never comes")
        await asyncio.sleep(3600)

    ran = []

    async def quick(rig, proxy):
        ran.append(rig.dir)

    monkeypatch.setattr(rr, "Rig", FakeRig)
    monkeypatch.setattr(rr, "Proxy", FakeProxy)
    monkeypatch.setattr(rr, "r1", stuck)
    monkeypatch.setattr(rr, "r2", quick)
    monkeypatch.setitem(rr.R_TIMEOUT_S, "R1", 0.3)
    monkeypatch.setattr(rr, "fails", [])
    code = asyncio.run(rr.main_async(argparse.Namespace(only="R1,R2", no_page=True, port=1, proxy=2)))
    out = capsys.readouterr().out
    assert code == 1 and rr.fails == ["R1 timed out after 0.3 s"], rr.fails
    assert "R1 waiting on something that never comes" in out.split("FAIL  R1 timed out")[1].split("\n")[0]
    assert made[0] in stopped, "the hung scenario's server is killed"
    assert ran == ["dir-2"], "the next scenario ran, on a fresh server"
    assert "START R1" in out and "END   R1" in out and "START R2" in out
