"""A companion being started is not a companion that is down: the STARTING LEASE (vela).

regulus restarted TNI with its serve.ps1, which stops the node (8790 freed) and starts a new one. The
port stayed refused for ~20 s (TNI itself binds within ~1 s, regulus, so the gap came before its node was up;
it is being timed). The watch saw refused twice and at 17:33:48 ran serve.ps1 itself, killing the node that was
coming up. Same race on a CB restart: the last start was kept in memory only, so a new serve found TNI still coming
up and started it again.

Every start writes a lease to the session directory (CB's own starts for COMPANION_RESTART_S, anyone else's through
`command-bridge companion starting --for S`); while it is fresh neither `ensure` nor the watch starts anything, an
answer from the companion ends it early, and a stale or unreadable one is ignored. No process is started here.
"""
import argparse
import json
import os

import pytest

from command_bridge import cli, companion, config


class _Popen:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return type("P", (), {"pid": 4242})()


def DOWN() -> bool:
    return True


@pytest.fixture(autouse=True)
def _setup(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("COMMAND_BRIDGE_COMPANION_CMD", 'pwsh -NoProfile -File "D:/tni/scripts/serve.ps1"')
    monkeypatch.setattr(companion, "CONFIRM_S", 0.0)
    monkeypatch.setattr(companion, "port_holder", lambda url=None: None)
    monkeypatch.setattr(companion, "_child_pid", lambda proc, started: companion.STATE.update(pid=proc.pid))
    monkeypatch.setattr(companion, "_reap", lambda *a: None)
    # never the real port: the watch's ensure probes with `down()`, and the live TNI may be listening on it
    monkeypatch.setattr(companion, "down", lambda url=None, timeout=None: True)


def _restart_cb():
    """What a CB restart keeps of the companion: nothing in memory."""
    companion.STATE.update(last=float("-inf"), unanswered=0, gave_up=None, silent=[])


def test_someone_elses_start_is_not_raced(monkeypatch):
    pop = _Popen()
    companion.starting(for_s=120, now=1000.0)
    assert companion.ensure(now=1010.0, popen=pop, is_down=DOWN, sleep=lambda s: None) == {"skipped": "starting"}
    got = companion.watch_once(now=1040.0, popen=pop, look=lambda: "down", sleep=lambda s: None)
    assert got == {"skipped": "starting"} and pop.calls == []


def test_a_cb_restart_does_not_start_one_its_last_life_started(monkeypatch):
    pop = _Popen()
    assert companion.ensure(now=1000.0, popen=pop, is_down=DOWN, sleep=lambda s: None)["started"] == 4242
    _restart_cb()
    assert companion.ensure(now=1010.0, popen=pop, is_down=DOWN, sleep=lambda s: None) == {"skipped": "starting"}
    assert len(pop.calls) == 1


def test_a_lease_runs_out_and_then_a_down_companion_is_started(monkeypatch):
    pop = _Popen()
    companion.starting(for_s=120, now=1000.0)
    assert companion.ensure(now=1121.0, popen=pop, is_down=DOWN, sleep=lambda s: None)["started"] == 4242


def test_an_answer_ends_the_lease_early(monkeypatch):
    pop = _Popen()
    companion.starting(for_s=120, now=1000.0)
    up = companion.watch_once(now=1030.0, popen=pop, look=lambda: "up", sleep=lambda s: None,
                              follow=lambda: None)
    assert up == {"skipped": "up"} and companion.starting_left(1030.0) == 0
    # it dies after answering: back at once, not after the rest of the lease
    got = companion.watch_once(now=1040.0, popen=pop, look=lambda: "down", sleep=lambda s: None)
    assert got["started"] == 4242


def test_silent_while_starting_is_never_counted_as_hung(monkeypatch):
    companion.starting(for_s=120, now=1000.0)
    for t in (1000.0, 1040.0, 1080.0, 1115.0):
        assert companion.watch_once(now=t, popen=_Popen(), look=lambda: "silent",
                                    sleep=lambda s: None) == {"skipped": "starting"}
    assert companion.STATE["silent"] == []


def test_silences_seen_before_and_during_a_start_never_add_up_to_hung(monkeypatch):
    """found on a90ce4d: the exact failure the lease exists to stop. Silent looks before a restart, then silent looks
    while it is starting, must not carry over: the first silent look after it would otherwise read three silences over
    a minute and restart a TNI that just came up."""
    pop = _Popen()
    for t in (1000.0, 1040.0):
        companion.watch_once(now=t, popen=pop, look=lambda: "silent", sleep=lambda s: None)
    companion.starting(for_s=120, now=1050.0)
    companion.watch_once(now=1080.0, popen=pop, look=lambda: "silent", sleep=lambda s: None)
    got = companion.watch_once(now=1180.0, popen=pop, look=lambda: "silent", sleep=lambda s: None)
    assert pop.calls == [] and got == {"skipped": "silent", "silent": 1}


def test_a_stale_or_unreadable_lease_is_ignored(monkeypatch):
    path = companion.lease_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for junk in ("not json", json.dumps({"until": "soon"}), json.dumps({"until": True}), json.dumps({"until": 900.0})):
        with open(path, "w", encoding="utf-8") as f:
            f.write(junk)
        assert companion.starting_left(1000.0) == 0
        assert not os.path.exists(path), junk           # a lease that says nothing any more is removed
    # a bool is not a time: True would read as 1.0, a lease "until" one second after the epoch
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"until": True}))
    assert companion.starting_left(0.5) == 0
    assert companion.ensure(now=1000.0, popen=_Popen(), is_down=DOWN, sleep=lambda s: None)["started"] == 4242


def test_paused_still_wins_over_a_lease(monkeypatch):
    companion.starting(for_s=120, now=1000.0)
    companion.pause()
    assert companion.ensure(now=1010.0, popen=_Popen(), is_down=DOWN, sleep=lambda s: None) == {"skipped": "paused"}


def test_the_cli_writes_a_lease_and_status_shows_it(monkeypatch):
    got = cli.cmd_companion(argparse.Namespace(action="starting", for_s=90.0))
    assert got["starting"] is True and 85 <= got["for_s"] <= 90 and got["marker"] == companion.lease_path()
    assert 0 < companion.starting_left() <= 90
    assert 0 < cli.cmd_companion(argparse.Namespace(action="status", for_s=None))["starting_left_s"] <= 90
    assert companion.status_view()["starting_left_s"] > 0


def test_the_cli_refuses_a_lease_out_of_range(monkeypatch):
    for bad in (0.0, -5.0, config.COMPANION_LEASE_MAX_S + 1):
        got = cli.cmd_companion(argparse.Namespace(action="starting", for_s=bad))
        assert got["code"] == "bad_lease" and got["remedy"]
    assert companion.starting_left() == 0


def test_the_lease_lengths_are_the_ones_decided():
    assert (config.COMPANION_LEASE_DEFAULT_S, config.COMPANION_LEASE_MAX_S) == (120.0, 600.0)
