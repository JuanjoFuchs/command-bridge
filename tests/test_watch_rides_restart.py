"""A `watch` rides through a server restart instead of returning (JJ, 2026-10-27).

JJ, 15:47: *"I don't know if a graceful restart should resolve the watches from all the agents. What
would be the reason behind that?"* · 15:48: *"Yes, let's go ahead and build that."* A graceful
`stop --restart` used to end every open watch with `server_restarting`, so every agent woke, spent a
turn and re-armed the very same watch. Now the watch waits for the server to come back on the same
port with the same token, re-registers, and returns only for something real.

The end-to-end tests run a REAL `command-bridge serve` subprocess on a free loopback port under the
test's own COMMAND_BRIDGE_DIR (conftest's `hermetic_settings`), restart it with the real
`stop --restart`, and drive the real `watch`. No live server is touched. The `_ride_outage` unit
tests pin the budget / moved / stopped outcomes against a dead port, with no server at all.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.request

import pytest

from command_bridge import cli, config, store

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "probe"
SESSION = config.DEFAULT_SESSION


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cb(*argv: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "command_bridge", *argv], cwd=REPO,
                          capture_output=True, text=True, timeout=120, **kw)


class RealServer:
    """`command-bridge serve` as a subprocess, restartable on the same port."""

    def __init__(self, port: int):
        self.port = port
        self.proc: subprocess.Popen | None = None

    def up(self, token: str = TOKEN) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "command_bridge", "serve", "--port", str(self.port),
             "--token", token, "--no-wake-gate"],
            cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + 60
        while time.monotonic() < end:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=0.5)
                return
            except Exception:
                time.sleep(0.1)
        raise AssertionError("serve never came up")

    def restart_stop(self) -> None:
        """The real graceful `stop --restart`, then wait for the old process to be gone."""
        out = _cb("stop", "--restart")
        assert '"restart":true' in out.stdout, out.stdout + out.stderr
        assert self.proc is not None
        self.proc.wait(timeout=60)

    def down(self) -> None:
        if self.proc and self.proc.poll() is None:
            _cb("stop")
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()


@pytest.fixture
def real(tmp_path):
    srv = RealServer(_free_port())
    srv.up()
    yield srv
    srv.down()


def _lane() -> str:
    st = cli._request(SESSION, "/status")
    assert st.get("lane"), st
    return st["lane"]


def _watch_proc(lane: str, since: int) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "command_bridge", "watch", "--lane", lane, "--since", str(since),
         "--background"], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _registered(lane: str, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = cli._request(SESSION, "/status")
        if lane in (st.get("watching_lanes") or []):
            return True
        time.sleep(0.1)
    return False


def _result(p: subprocess.Popen, timeout: float) -> dict:
    out, err = p.communicate(timeout=timeout)
    assert out.strip(), err
    return json.loads(out)


def _args(lane, since, timeout):
    return types.SimpleNamespace(session=SESSION, since=since, force=False, timeout=timeout,
                                 all_turns=False, lane=lane)


def test_a_watch_rides_a_restart_and_returns_the_next_turn_exactly_once(real):
    lane = _lane()
    since = store.last_turn_id(SESSION)
    w = _watch_proc(lane, since)
    try:
        assert _registered(lane), "the watch never registered on the first server"
        real.restart_stop()
        time.sleep(1.0)                               # the port is closed for a while
        assert w.poll() is None, f"the watch returned during the outage: {w.communicate()}"
        real.up()
        # Back on the same port and token: it must re-register on the NEW server, not return.
        assert _registered(lane), ("the watch did not re-register on the new server",
                                   w.poll(), cli._request(SESSION, "/status").get("watching_lanes"),
                                   cli.read_runtime(SESSION))
        time.sleep(2.0)
        assert w.poll() is None, f"the watch returned after the restart: {w.communicate()}"
        turn = store.append_turn(SESSION, "after the restart", 0.0, 1.0, addressed=True)
        res = _result(w, 15)
    finally:
        if w.poll() is None:
            w.kill()
    assert res["reason"] == "turns", res
    assert [t["id"] for t in res["turns"]] == [turn["id"]], res
    assert res["cursor"] == turn["id"]
    assert res.get("rode_restart") == 1, res
    # EXACTLY ONCE: a watch from the returned cursor does not hand it back again.
    again = cli.cmd_watch(_args(lane, res["cursor"], 2.0))
    assert again.get("turns") == [] and again["reason"] == "quiet", again


def test_a_turn_logged_during_the_outage_is_not_lost(real):
    """The log is on disk, so a turn written while no server runs reaches the watch once it is back."""
    lane = _lane()
    since = store.last_turn_id(SESSION)
    w = _watch_proc(lane, since)
    try:
        assert _registered(lane)
        real.restart_stop()
        turn = store.append_turn(SESSION, "while it was down", 0.0, 1.0, addressed=True)
        time.sleep(1.0)
        assert w.poll() is None, "a turn on disk with no server must not end the ride early"
        real.up()
        res = _result(w, 20)
    finally:
        if w.poll() is None:
            w.kill()
    assert res["reason"] == "turns" and [t["id"] for t in res["turns"]] == [turn["id"]], res


def test_a_restart_that_never_comes_back_returns_server_down(real):
    lane = _lane()
    out: dict = {}
    args = _args(lane, store.last_turn_id(SESSION), 15.0)
    t = threading.Thread(target=lambda: out.update(r=cli.cmd_watch(args)), daemon=True)
    t.start()
    assert _registered(lane)
    real.restart_stop()                               # and no new serve
    t.join(30)
    res = out["r"]
    assert res["reason"] == "server_down" and res["code"] == "server_down", res
    assert res["finished"] is False and res["listening"] is False
    assert res["next"].startswith(f"command-bridge watch --lane {lane} --since "), res


def test_supersede_still_works_after_a_restart(real):
    lane = _lane()
    since = store.last_turn_id(SESSION)
    w = _watch_proc(lane, since)
    try:
        assert _registered(lane)
        real.restart_stop()
        real.up()
        assert _registered(lane), "the ridden watch did not re-register"
        newer: dict = {}
        t = threading.Thread(target=lambda: newer.update(r=cli.cmd_watch(_args(lane, since, 4.0))),
                             daemon=True)
        t.start()
        res = _result(w, 10)
        t.join(10)
    finally:
        if w.poll() is None:
            w.kill()
    assert res["reason"] == "superseded", res
    assert newer["r"]["reason"] == "quiet", newer


# ------------------------------------------------------------------ `_ride_outage`, no server


def _dead_runtime(token="tok", mark=True, pid=None):
    cli.write_runtime(SESSION, "127.0.0.1", 59999, token)     # nothing listens there
    if pid is not None:                                        # whose process the file names
        rt = cli.read_runtime(SESSION)
        rt["pid"] = pid
        with open(cli._runtime_file(SESSION), "w", encoding="utf-8") as fh:
            json.dump(rt, fh)
    if mark:
        cli.mark_restarting(SESSION, 60)
    return cli._server_ident(cli.read_runtime(SESSION))


def _dead_pid() -> int:
    """A pid that has exited: a child that is already gone."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_ride_gives_up_at_the_watch_budget():
    ident = _dead_runtime()
    first = cli._request(SESSION, "/status")
    assert first["code"] == "server_restarting"
    t0 = time.monotonic()
    outcome, _ = cli._ride_outage(SESSION, ident, first, time.monotonic() + 1.0)
    assert outcome == "down" and 0.9 <= time.monotonic() - t0 < 3.0


def test_an_unannounced_outage_gets_only_the_crash_grace(monkeypatch):
    """A crash: the runtime file names a process that is gone, and nobody announced a restart."""
    monkeypatch.setattr(config, "WATCH_CRASH_GRACE_S", 0.5)
    ident = _dead_runtime(mark=False, pid=_dead_pid())
    first = cli._request(SESSION, "/status")
    assert first["code"] == "server_unreachable"
    t0 = time.monotonic()
    outcome, _ = cli._ride_outage(SESSION, ident, first, time.monotonic() + 60.0)
    assert outcome == "down" and time.monotonic() - t0 < 3.0


def test_a_server_still_starting_is_ridden_past_the_crash_grace(monkeypatch):
    """magnus, 2026-10-28 12:06: a watch armed during the 12:05 restart returned `server_down`.
    The new `serve` rewrites the runtime file (clearing the restart mark) before it loads its models
    and binds, so the ride read a live-but-silent server as a crash and gave it 30 s. A runtime file
    naming a LIVE process that does not answer yet is a server starting: ride it, up to the cap."""
    monkeypatch.setattr(config, "WATCH_CRASH_GRACE_S", 0.3)
    monkeypatch.setattr(config, "WATCH_STARTUP_GRACE_S", 1.5)
    ident = _dead_runtime(mark=False, pid=os.getpid())          # alive, never answers
    first = cli._request(SESSION, "/status")
    assert first["code"] == "server_unreachable"
    t0 = time.monotonic()
    outcome, _ = cli._ride_outage(SESSION, ident, first, time.monotonic() + 60.0)
    took = time.monotonic() - t0
    assert outcome == "down" and 1.4 <= took < 4.0, took


def test_a_starting_server_that_comes_up_is_back(monkeypatch):
    """The same ride, and the server answers inside the cap: `back`, not `down`."""
    monkeypatch.setattr(config, "WATCH_CRASH_GRACE_S", 0.3)
    monkeypatch.setattr(config, "WATCH_STARTUP_GRACE_S", 30.0)
    ident = _dead_runtime(mark=False, pid=os.getpid())
    first = cli._request(SESSION, "/status")
    answers = {"n": 0}
    real = cli._request

    def fake(session, path, payload=None, **kw):
        answers["n"] += 1
        if answers["n"] >= 4:                                     # up after ~1.5 s of polls
            return {"running": True, "uptime_s": 0.1}
        return real(session, path, payload, **kw) if payload is not None else real(session, path)
    monkeypatch.setattr(cli, "_request", fake)
    outcome, live = cli._ride_outage(SESSION, ident, first, time.monotonic() + 60.0)
    assert outcome == "back" and live and live["running"] is True


def test_a_new_token_is_a_moved_server_not_followed():
    ident = _dead_runtime()
    first = cli._request(SESSION, "/status")
    threading.Timer(0.3, lambda: cli.write_runtime(SESSION, "127.0.0.1", 59999, "other")).start()
    outcome, rt = cli._ride_outage(SESSION, ident, first, time.monotonic() + 10.0)
    assert outcome == "moved" and rt and rt["token"] == "other"


def test_a_plain_stop_mid_ride_is_reported_not_waited_out():
    ident = _dead_runtime()
    first = cli._request(SESSION, "/status")
    threading.Timer(0.3, cli._clear_runtime, args=(SESSION,)).start()
    t0 = time.monotonic()
    outcome, live = cli._ride_outage(SESSION, ident, first, time.monotonic() + 30.0)
    assert outcome == "stopped" and live and live.get("code") == "no_server"
    assert time.monotonic() - t0 < 5.0
