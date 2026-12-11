"""Every start the companion watch makes, and its giving up, lands in the timing log.

vela: live TNI looked restarted by something, and nothing could say
whether Command Bridge did it: the watch stamped nothing, so the only evidence was `status.companion_watch` (a pid
of this serve's last start, or None) and other agents' session logs. It turned out to be nobody (procyon:
serve.ps1 prints its cmd wrapper's pid on start and the node's on stop). So: `companion_started` with when, why
(down, or hung and how many silent looks), the pid holding the port just before, the new pid and the command;
`companion_start_failed` when the command can't run; `companion_gave_up` once, when the starts stop.

No process is started: popen, the probes and the port lookup are stand-ins (the same rule as test_companion).
"""
import json

import pytest

from command_bridge import companion, timing

CMD = 'pwsh -NoProfile -File "D:/tni/scripts/serve.ps1"'
DOWN = lambda: True     # noqa: E731


class _Popen:
    def __init__(self, fail=False, pid=4242):
        self.fail, self.pid = fail, pid

    def __call__(self, argv, **kw):
        if self.fail:
            raise OSError("no such file")
        return type("P", (), {"pid": self.pid})()


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_COMPANION_CMD", CMD)
    monkeypatch.setattr(companion, "CONFIRM_S", 0.0)
    monkeypatch.setattr(companion, "STATE", {**companion.STATE, "last": float("-inf"), "pid": None, "silent": [],
                                             "unanswered": 0, "gave_up": None, "told": False})
    monkeypatch.setattr(companion, "port_holder", lambda url=None: 3356)


def _rows(stage):
    try:
        with open(timing.path(companion.STAMP_SESSION), encoding="utf-8") as f:
            return [r for r in map(json.loads, f) if r["stage"] == stage]
    except FileNotFoundError:
        return []


def test_a_start_on_a_refused_port_is_stamped_down_with_old_and_new_pid():
    got = companion.ensure(now=1000.0, popen=_Popen(), is_down=DOWN)
    assert got["started"] == 4242
    [row] = _rows("companion_started")
    assert row["reason"] == "down" and row["silent"] == 0
    assert row["old_pid"] == 3356 and row["pid"] == 4242
    assert row["argv"][-1].endswith("serve.ps1") and row["at"] == 1000.0


def test_the_pid_is_the_start_commands_own_and_its_runner_is_named_apart():
    """vela (R1): every start runs under companion_run.py, so the process started is the runner. Its child's
    pid, which the runner says on its stdout as it starts it, is `pid`; the runner's is `runner_pid`: one TNI never
    reads as two again (procyon: serve.ps1's wrapper and its node)."""
    import io
    pop = lambda argv, **kw: type("P", (), {"pid": 4242, "stdout": io.BytesIO(b"7777\n")})()  # noqa: E731
    got = companion.ensure(now=1000.0, popen=pop, is_down=DOWN)
    assert got["started"] == 7777 and companion.STATE["pid"] == 7777
    [row] = _rows("companion_started")
    assert row["pid"] == 7777 and row["runner_pid"] == 4242


def test_a_runner_that_says_no_pid_leaves_the_pid_unknown():
    """Its child never started (the runner says nothing on its stdout, and exits 127 with why): no pid, never the runner's."""
    import io
    pop = lambda argv, **kw: type("P", (), {"pid": 4242, "stdout": io.BytesIO(b"")})()  # noqa: E731
    companion.ensure(now=1000.0, popen=pop, is_down=DOWN)
    [row] = _rows("companion_started")
    assert row["pid"] is None and row["runner_pid"] == 4242


def test_a_pid_said_late_still_lands_in_status_and_the_log(monkeypatch):
    """vela (mizar): a cold python start took over 5 s, so a capped read gave pid None for good. The
    read goes on: the start is stamped at once without it, and the pid lands in STATE and a companion_pid row once said."""
    import threading
    monkeypatch.setattr(companion, "PID_WAIT_S", 0.05)
    go = threading.Event()

    class _Late:
        def readline(self):
            go.wait(5)
            return b"7777\n"
    pop = lambda argv, **kw: type("P", (), {"pid": 4242, "stdout": _Late()})()  # noqa: E731
    companion.ensure(now=1000.0, popen=pop, is_down=DOWN)
    [row] = _rows("companion_started")
    assert row["pid"] is None and row["runner_pid"] == 4242 and companion.STATE["pid"] is None
    go.set()
    companion.STATE["pid_reading"].join(5)
    assert companion.STATE["pid"] == 7777
    [late] = _rows("companion_pid")
    assert late["pid"] == 7777 and late["runner_pid"] == 4242 and late["at"] == 1000.0


def test_a_late_pid_from_an_older_start_never_overwrites_a_newer_ones(monkeypatch):
    import threading
    monkeypatch.setattr(companion, "PID_WAIT_S", 0.05)
    go = threading.Event()

    class _Late:
        def readline(self):
            go.wait(5)
            return b"7777\n"
    companion.ensure(now=1000.0, popen=lambda argv, **kw: type("P", (), {"pid": 4242, "stdout": _Late()})(), is_down=DOWN)
    first = companion.STATE["pid_reading"]
    import io
    companion.ensure(now=3000.0, popen=lambda argv, **kw: type("P", (), {"pid": 5151, "stdout": io.BytesIO(b"8888\n")})(), is_down=DOWN)
    assert companion.STATE["pid"] == 8888
    go.set()
    first.join(5)
    assert companion.STATE["pid"] == 8888


def test_a_start_on_a_hung_port_is_stamped_hung_with_how_many_silent_looks():
    for t in (1000.0, 1030.0, 1060.0):
        got = companion.watch_once(now=t, popen=_Popen(pid=5151), look=lambda: "silent")
    assert got["started"] == 5151
    [row] = _rows("companion_started")
    assert row["reason"] == "hung" and row["silent"] == companion.HUNG_PROBES
    assert row["old_pid"] == 3356 and row["pid"] == 5151


def test_a_command_that_cannot_run_is_stamped():
    got = companion.ensure(now=1000.0, popen=_Popen(fail=True), is_down=DOWN)
    assert got["code"] == "companion_start_failed"
    [row] = _rows("companion_start_failed")
    assert row["reason"] == "down" and "no such file" in row["error"] and not _rows("companion_started")


def test_giving_up_is_stamped_once_with_the_starts():
    t = 1000.0
    for _ in range(companion.MAX_UNANSWERED + 3):
        companion.ensure(now=t, popen=_Popen(), is_down=DOWN)
        t += 1000.0
    assert len(_rows("companion_started")) == companion.MAX_UNANSWERED
    [row] = _rows("companion_gave_up")
    assert row["starts"] == companion.MAX_UNANSWERED


def test_nothing_started_nothing_stamped():
    assert companion.ensure(now=1000.0, popen=_Popen(), is_down=lambda: False) == {"skipped": "listening"}
    assert not _rows("companion_started") and not _rows("companion_gave_up")


def test_the_stamp_never_stops_a_start(monkeypatch):
    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(timing, "stamp", boom)
    assert companion.ensure(now=1000.0, popen=_Popen(), is_down=DOWN)["started"] == 4242


REAL_HOLDER = getattr(companion, "port_holder", None)     # taken before the autouse stand-in replaces it


def test_the_setting_says_its_command_is_logged_so_it_holds_no_secret():
    """found on d4d010d (vela): every start writes the command to the timing log, so whoever sets it is told
    where it says how to set it (the settings row, which `config` and `describe` show)."""
    from command_bridge import config
    [row] = [s for s in config.SETTINGS if s["key"] == "COMMAND_BRIDGE_COMPANION_CMD"]
    assert "timing log" in row["what"] and "secret" in row["what"], row["what"]
    assert row["secret"] is False                        # it isn't one, and mustn't hold one


def test_the_port_lookup_reads_the_os_table_never_netstat_text(monkeypatch):
    """found on d4d010d (vela): netstat's "LISTENING" is translated on a non-English Windows, so parsing its text
    finds nobody there. psutil's table carries the state as a constant."""
    import subprocess

    import psutil
    conn = lambda port, status, pid: type("C", (), {"laddr": type("A", (), {"port": port})(),  # noqa: E731
                                                    "status": status, "pid": pid})()
    monkeypatch.setattr(psutil, "net_connections", lambda kind="tcp": [
        conn(8790, psutil.CONN_ESTABLISHED, 11), conn(8791, psutil.CONN_LISTEN, 22), conn(8790, psutil.CONN_LISTEN, 3356)])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ran a program to read the port table"))
    assert REAL_HOLDER is not None
    assert REAL_HOLDER("http://127.0.0.1:8790/") == 3356
    assert REAL_HOLDER("http://127.0.0.1:8792/") is None


def test_the_real_port_lookup_says_none_for_a_port_nobody_holds():
    assert REAL_HOLDER is not None
    assert REAL_HOLDER("http://127.0.0.1:1/") is None    # port 1: nothing listens there; never raises
