"""A planned restart reads as RESTARTING (exit 4) for as long as one can take, never as "no bridge".

the finding on TNI stage 4 (vela): during a CB restart the gatherer read `status` as "no
bridge" and dropped CB-only lanes (rigel's floor blinked every restart). Two gaps: the mark `stop --restart`
leaves lapsed after RESTART_GRACE_S (20 s), shorter than a start that loads the models; and a restarting server
came back `running: false` with exit 3, the same as no server at all. Design (vela's go, 14:02): the mark lasts
RESTART_MARK_S (180 s) and records when and which pid; any command that meets it exits 4; past the bound it is
exit 3 again, so a restart that never comes back still reads as down. His page's "taking longer" notice keeps
RESTART_GRACE_S: that is how long a restart is expected to take, not how long to keep looking.
"""
import time

from command_bridge import cli


def test_the_bounds_are_the_ones_decided():
    assert cli.RESTART_MARK_S == 180.0
    assert cli.RESTART_GRACE_S == 20.0          # the page's expected resume, unchanged
    assert cli.EXIT_RESTARTING == 4


def _marked(monkeypatch, tmp_path, now):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    cli.write_runtime("main", "127.0.0.1", 59998, "tok")       # nothing listens there
    monkeypatch.setattr(cli.time, "time", lambda: now)
    cli.mark_restarting("main")


def test_a_slow_start_still_reads_restarting_a_minute_in(monkeypatch, tmp_path):
    _marked(monkeypatch, tmp_path, 1000.0)
    monkeypatch.setattr(cli.time, "time", lambda: 1060.0)
    out = cli._request("main", "/status")
    assert out["code"] == "server_restarting" and out["running"] is False
    assert out["since"] == 1000.0 and out["until"] == 1180.0 and out["old_pid"]


def test_past_the_bound_it_reads_down(monkeypatch, tmp_path):
    _marked(monkeypatch, tmp_path, 1000.0)
    monkeypatch.setattr(cli.time, "time", lambda: 1181.0)
    assert cli._request("main", "/status")["code"] == "server_unreachable"


def test_a_command_that_meets_a_restart_exits_4_and_no_server_still_exits_3(monkeypatch, tmp_path, capsys):
    _marked(monkeypatch, tmp_path, time.time())
    monkeypatch.setattr(cli.time, "time", time.time)
    assert cli.main(["status"]) == 4
    capsys.readouterr()
    cli._clear_runtime("main")                                  # a plain stop
    assert cli.main(["status"]) == 3


def test_an_unmarked_dead_server_is_exit_3(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    cli.write_runtime("main", "127.0.0.1", 59998, "tok")
    assert cli.main(["status"]) == 3


class _ShutdownRequest:
    can_read_body = True

    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


def test_the_servers_own_restart_leaves_the_180_s_mark(monkeypatch, tmp_path):
    """mizar on 2e62fd0: the bound was pinned only through cli.mark_restarting's default, so a server that
    passed its own seconds (the 20 it used to) would have kept the old window with every test green. This drives
    the real shutdown path in process (handle_shutdown -> mark_restarting) with the kill caught, no serve."""
    import asyncio
    import os

    from command_bridge import config, server
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SHUTDOWN_QUIET_S", 0.01)
    killed = []
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    state = server.TunnelState("dev", token=None)
    cli.write_runtime("dev", "127.0.0.1", 59998, "tok")

    async def go():
        await server.handle_shutdown(_ShutdownRequest(state, {"restart": True}))
        end = time.monotonic() + 15
        while not killed and time.monotonic() < end:
            await asyncio.sleep(0.02)

    asyncio.run(go())
    assert killed, "the shutdown must have gone all the way down"
    rt = cli.read_runtime("dev")
    assert rt is not None and "restarting_since" in rt, rt
    assert abs(rt["restarting_until"] - rt["restarting_since"] - 180.0) < 0.01, rt


def test_describe_publishes_exit_4():
    assert "4" in cli.DESCRIBE["exit_codes"] and "restart" in cli.DESCRIBE["exit_codes"]["4"]
