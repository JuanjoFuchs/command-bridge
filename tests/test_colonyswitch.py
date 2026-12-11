"""scripts/colonyswitch.py's own parts: the percentiles, the cold/warm summary of the page's `colony_switch` stamps, reading
them from the timing logs, and the refusals. The run itself (a server, a browser) is a page harness, never a test here."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import colonyswitch as cs  # noqa: E402


def test_percentile_interpolates_between_ranks_and_is_none_for_nothing():
    assert cs.percentile([], 50) is None
    assert cs.percentile([5], 90) == 5
    assert cs.percentile([1, 2, 3, 4], 50) == 2.5
    assert cs.percentile([10, 20, 30, 40, 50, 60, 70, 80, 90, 100], 90) == 91.0


def test_summary_splits_cold_from_warm_counts_outcomes_and_skips_a_missing_mark():
    stamps = [{"cold": True, "outcome": "ready", "world_ms": 100, "boot_ms": 900, "ready_ms": 1200, "fresh_ms": 1100},
              {"cold": True, "outcome": "timeout", "world_ms": 300, "boot_ms": None, "ready_ms": None, "fresh_ms": None},
              {"cold": False, "outcome": "ready", "world_ms": 0, "boot_ms": 0, "ready_ms": 40, "fresh_ms": 260}]
    s = cs.summarize(stamps)
    assert s["cold"]["switches"] == 2 and s["warm"]["switches"] == 1
    assert s["cold"]["outcomes"] == {"ready": 1, "timeout": 1}
    assert s["cold"]["world_ms"] == {"n": 2, "p50": 200.0, "p90": 280.0}
    assert s["cold"]["boot_ms"] == {"n": 1, "p50": 900, "p90": 900}
    assert s["warm"]["fresh_ms"]["p50"] == 260


def test_open_ms_is_the_page_age_at_the_stamp_in_ms_and_none_without_one():
    assert cs.open_ms({"doc_age_s": 2.4}) == 2400
    assert cs.open_ms({"doc_age_s": None}) is None
    assert cs.open_ms({"doc_age_s": True}) is None
    assert cs.open_ms({}) is None


def test_opened_summary_counts_every_outcome_but_times_only_the_ready_ones():
    stamps = [{"outcome": "ready", "doc_age_s": 2.0, "ready_ms": 1500},
              {"outcome": "ready", "doc_age_s": 3.0, "ready_ms": 2500},
              {"outcome": "left", "doc_age_s": 0.4, "ready_ms": None}]
    s = cs.summarize_opened(stamps)
    assert s["switches"] == 3 and s["outcomes"] == {"ready": 2, "left": 1}
    assert s["open_ms"] == {"n": 2, "p50": 2500.0, "p90": 2900.0}
    assert s["ready_ms"] == {"n": 2, "p50": 2000.0, "p90": 2400.0}


def test_reads_only_colony_switch_stamps_from_every_timing_log(tmp_path):
    (tmp_path / "main.timing.jsonl").write_text("\n".join([
        json.dumps({"stage": "utterance_end"}), json.dumps({"stage": "colony_switch", "cold": True}), "not json"]) + "\n")
    (tmp_path / "demo.timing.jsonl").write_text(json.dumps({"stage": "colony_switch", "cold": False}) + "\n")
    (tmp_path / "main.jsonl").write_text(json.dumps({"stage": "colony_switch"}) + "\n")
    assert sorted(r["cold"] for r in cs.read_stamps(str(tmp_path))) == [False, True]


def test_refuses_the_live_server_and_his_live_tni():
    assert "8765" in cs.refusal(8765, None)
    assert "8790" in cs.refusal(8810, "http://127.0.0.1:8790/")
    assert cs.refusal(8810, "http://127.0.0.1:8781") is None
    assert cs.refusal(8810, None) is None


def test_a_scratch_server_takes_8810_to_8819_only():
    """TNI's tests own 8788 to 8799: a scratch server on 8797 broke a TNI slow run."""
    for port in (8810, 8815, 8819):
        assert cs.refusal(port, None) is None, port
    for port in (8797, 8799, 8788, 8809, 8820):
        assert "8810 to 8819" in cs.refusal(port, None), port


def test_the_live_tni_is_refused_by_its_parsed_port_whatever_follows_it():
    """A suffix match let a path or a query after the port through (the verifier's read)."""
    for url in ("http://127.0.0.1:8790/x", "http://localhost:8790/?a=1", "http://127.0.0.1:8790"):
        assert "8790" in cs.refusal(8810, url), url
    assert cs.refusal(8810, "http://127.0.0.1:18790/") is None
    assert "can't be read" in cs.refusal(8810, "http://127.0.0.1:notaport/")


def test_the_scratch_env_drops_every_command_bridge_setting_the_shell_had():
    base = {"PATH": "p", "COMMAND_BRIDGE_FLEET_REGISTRY": "his", "COMMAND_BRIDGE_HERDR": "herdr",
            "command_bridge_gatherer_url": "his", "COMMAND_BRIDGE_DIR": "live"}
    env = cs.scratch_env(base, "S", 4242)
    assert env["PATH"] == "p"
    assert {k for k in env if k.upper().startswith("COMMAND_BRIDGE_")} == {
        "COMMAND_BRIDGE_DIR", "COMMAND_BRIDGE_TTS", "COMMAND_BRIDGE_ENV_FILE", "COMMAND_BRIDGE_TNI_URL"}
    assert env["COMMAND_BRIDGE_DIR"] == "S" and env["COMMAND_BRIDGE_TNI_URL"] == "http://127.0.0.1:4242"
    assert base["COMMAND_BRIDGE_HERDR"] == "herdr", "the shell's own copy is left alone"


class _Server:
    def __init__(self, codes):
        self.codes = list(codes)

    def poll(self):
        return self.codes.pop(0) if len(self.codes) > 1 else self.codes[0]


def _up(server, owner: object = "ours", opener=lambda *a, **k: None, timeout_s=5.0):
    who = owner if callable(owner) else (lambda: owner)
    return cs.wait_up("http://x", server, 8797, timeout_s=timeout_s, opener=opener, sleep=lambda s: None, owner=who)


def test_wait_up_fails_when_its_own_server_exits_even_if_the_port_answers():
    """Another server on the port answers /health; this run's own one died: never drive the other."""
    with pytest.raises(RuntimeError, match="exited with code 1"):
        _up(_Server([1]))
    with pytest.raises(RuntimeError, match="exited with code 1"):
        _up(_Server([None, 1]))


def test_wait_up_fails_when_nothing_ever_answers_and_returns_when_its_own_does():
    def refused(*a, **k):
        raise OSError("refused")
    with pytest.raises(RuntimeError, match="never answered"):
        _up(_Server([None]), opener=refused, timeout_s=0.05)
    _up(_Server([None]))


def test_wait_up_refuses_a_port_another_process_listens_on_though_its_own_server_runs():
    """A server that took the port between port_busy and this run's bind answers /health in its place."""
    with pytest.raises(RuntimeError, match="another process listens on port 8797"):
        _up(_Server([None]), owner="foreign")


def test_wait_up_waits_until_its_own_server_holds_the_port():
    """/health answering while nobody of ours listens yet is not up; it is up once the listener is ours."""
    seen = iter(["none", "none", "ours"])
    _up(_Server([None]), owner=lambda: next(seen))
    with pytest.raises(RuntimeError, match="never answered"):
        _up(_Server([None]), owner="none", timeout_s=0.05)


def test_port_owner_is_ours_only_when_every_listener_is_in_the_tree():
    assert cs.port_owner(8797, {10, 11}, {11}) == "ours"
    assert cs.port_owner(8797, {10, 11}, {11, 99}) == "foreign"
    assert cs.port_owner(8797, {10, 11}, {99}) == "foreign"
    assert cs.port_owner(8797, {10, 11}, set()) == "none"


def test_listeners_and_tree_read_the_real_system():
    """The two reads port_owner is fed: this process listening on a port it opened, and its own tree."""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert os.getpid() in cs.listeners(port)
        assert cs.port_owner(port, cs.tree_pids(os.getpid()), cs.listeners(port)) == "ours"
        assert cs.port_owner(port, {-1}, cs.listeners(port)) == "foreign"


def test_stop_tree_stops_the_launcher_and_the_child_it_started(tmp_path):
    """The venv's python.exe is a launcher: the real server is its child, and stopping only the launcher left it on the
    port. A python that starts a sleeping python stands in for both."""
    import subprocess
    import time

    import psutil
    pidfile = tmp_path / "child.pid"
    code = ("import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
            f"open({str(pidfile)!r}, 'w').write(str(c.pid)); c.wait()")
    root = subprocess.Popen([sys.executable, "-c", code])
    end = time.monotonic() + 20
    while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < end:
        time.sleep(0.05)
    child = int(pidfile.read_text())
    assert psutil.pid_exists(child), "the child ran"
    assert cs.stop_tree(root.pid, timeout_s=10) == []
    assert not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE
    assert root.poll() is not None
    assert cs.stop_tree(root.pid) == [], "a pid already gone is nothing to stop"


def test_port_busy_sees_a_listener_and_a_free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert cs.port_busy(port) is True
    assert cs.port_busy(port) is False
