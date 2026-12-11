"""scripts/wsl_stop_timing.py without WSL: the bash it builds, how it reads a run's output, and the verdict.

vela: "make runbook step 5 a runnable repo script ... plus a tiny no-WSL unit test of its parsing."
The run itself (two servers under WSL) is an away-slot job.
"""
import importlib.util
import pathlib

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "wsl_stop_timing.py"
spec = importlib.util.spec_from_file_location("wsl_stop_timing", SCRIPT)
assert spec is not None and spec.loader is not None
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def test_a_run_reads_its_stop_seconds_the_held_page_and_the_ci_floor():
    out = "noise\nSTOP_SECONDS=2.4183\nHELD=1\nCI_FLOOR_EXIT=0\n"
    assert w.parse(out) == {"stop_s": 2.4, "held": True, "ws_end_s": None, "ev_end_s": None, "ws_code": None,
                            "aiohttp": None, "ci_floor_exit": 0, "failed": None}


def test_each_run_says_which_aiohttp_pip_installed():
    # mizar/vela: the hang's length depends on it, and WSL's pip may not match Windows' 3.12.13.
    assert "import aiohttp; print(aiohttp.__version__)" in w.bash_for("61ea433", "python3.10", 8799)
    assert w.parse("AIOHTTP=3.14.5\nSTOP_SECONDS=1.9\nHELD=1\n")["aiohttp"] == "3.14.5"


def test_an_end_a_few_ms_before_the_stop_is_not_rounded_into_held():
    # mizar: rounding to 0.1 first read an end 0.04 s before T0 as -0.0, so held.
    got = w.parse("T0=1000.000\nWS_END=999.960 CODE=1001\nEV_END=1000.500\nHELD=1\nSTOP_SECONDS=1.9\n")
    assert got["ws_end_s"] < 0
    assert w.verdict(HUNG, {**got}).startswith("INVALID")


def test_a_run_reads_when_each_stream_ended_after_the_stop_and_the_ws_close_code():
    # mizar: "the holder prints when each stream ended, with the ws close code".
    out = "T0=1000.000\nSTOP_SECONDS=1.9\nWS_END=1000.412 CODE=1001\nEV_END=1001.250\nHELD=1\n"
    got = w.parse(out)
    assert got["ws_end_s"] == pytest.approx(0.412) and got["ev_end_s"] == pytest.approx(1.25)
    assert got["ws_code"] == 1001
    assert w.parse("T0=1000.0\nWS_END=999.0 CODE=1006\nHELD=1\n")["ws_end_s"] == -1.0


def test_a_stop_past_the_cap_reads_as_none_and_a_failed_export_says_so():
    assert w.parse("STOP_TIMEOUT\nSTOP_SECONDS=150.2\nHELD=1\n")["stop_s"] is None
    assert w.parse("EXPORT_FAILED\n")["failed"] == "EXPORT_FAILED"
    assert w.parse("STOP_SECONDS=3.0\nHELD=0\n")["held"] is False


FIXED = {"stop_s": 1.9, "held": True, "ws_end_s": 0.4, "ev_end_s": 1.2, "ws_code": 1001}
"""A branch run that shows the fix: fast, both streams open at T0, /ws closed with GOING_AWAY."""
HUNG = {"stop_s": 123.4, "held": True, "ws_end_s": 120.1, "ev_end_s": 120.3, "ws_code": 1006}


@pytest.mark.parametrize("base,branch,starts", [
    (HUNG, FIXED, "PASS"),
    ({"stop_s": None, "held": True}, FIXED, "PASS"),                    # base past the cap, streams never ended: the hang
    (HUNG, {**FIXED, "stop_s": 58.0}, "FAIL"),                          # the branch still waits
    ({**HUNG, "stop_s": 2.0}, FIXED, "INVALID"),                        # no hang to show
    ({**HUNG, "held": False}, FIXED, "INVALID"),                        # the page never held its streams
    ({"failed": "VENV_FAILED"}, FIXED, "ERROR"),
])
def test_the_verdict(base, branch, starts):
    assert w.verdict(base, branch).startswith(starts)


@pytest.mark.parametrize("branch", [
    {**FIXED, "ws_code": 1006},           # /ws dropped, not closed by the shutdown: fast for another reason
    {**FIXED, "ws_code": None},           # no close code seen
    {**FIXED, "ev_end_s": None},          # the stream's end was never seen
])
def test_a_fast_branch_passes_only_when_ws_closed_going_away_and_both_ends_were_seen(branch):
    # mizar: "A branch that dropped an idle /ws early would also stop fast."
    assert w.verdict(HUNG, branch).startswith("INVALID")


@pytest.mark.parametrize("base,branch", [
    (HUNG, {**FIXED, "ws_end_s": -0.5}),  # the branch's /ws had already gone when the stop began
    (HUNG, {**FIXED, "ev_end_s": -2.0}),
    ({**HUNG, "ws_end_s": -1.0}, FIXED),  # so had the base's: its hang is not the page's
])
def test_a_stream_that_ended_before_the_stop_began_makes_the_run_invalid(base, branch):
    v = w.verdict(base, branch)
    assert v.startswith("INVALID") and "before the stop began" in v


def test_the_bash_serves_scratch_on_its_port_and_times_the_pid_not_the_port():
    b = w.bash_for("61ea433", "python3.10", 8799)
    assert "git -C /mnt/c/src/command-bridge archive 61ea433" in b
    assert "--port 8799" in b and "COMMAND_BRIDGE_DIR=\"$D/sessions\"" in b and "COMMAND_BRIDGE_TTS=none" in b
    assert "kill -0 $SPID" in b and "command_bridge stop" in b and "STOP_SECONDS=" in b
    assert "CI_FLOOR_EXIT" not in b
    assert "| bc" not in b and "awk" in b   # WSL's Ubuntu has no bc (pre-flight)
    assert all(t in w.bash_for("61ea433", "python3.10", 8799, ci_floor=True) for t in w.CI_FLOOR)


def test_the_stop_targets_the_scratch_server_because_the_export_comes_first():
    # mizar: nothing pinned `export COMMAND_BRIDGE_DIR` before the `stop` line, and that order is
    # what keeps the stop on the scratch server and off his.
    b = w.bash_for("61ea433", "python3.10", 8799)
    export = b.index('export COMMAND_BRIDGE_DIR="$D/sessions"')
    assert export < b.index("command_bridge serve") < b.index("command_bridge stop")


def test_the_stop_waits_for_the_stand_in_to_hold_both_streams_not_a_fixed_sleep():
    # mizar: "a holder slow to connect could start during the stop. Wait for HOLDING".
    b = w.bash_for("61ea433", "python3.10", 8799)
    assert "sleep 3" not in b
    wait = b.index("grep -q HOLDING holder.log && break")
    assert b.index("holder.py") < wait < b.index("HOLD_TIMEOUT") < b.index("T0=$(date") < b.index("command_bridge stop")
    assert f"seq 1 {w.HOLD_WAIT_S * 5}" in b   # bounded: 0.2 s steps for HOLD_WAIT_S
    assert w.parse("HOLD_TIMEOUT\nHELD=0\n")["held"] is False


@pytest.mark.parametrize("commit,port", [("61ea433; rm -rf /", 8799), ("a..b", 8799), ("$(id)", 8799),
                                         ("61ea433", 8765)])
def test_it_refuses_a_commit_a_shell_would_read_and_his_port(commit, port):
    with pytest.raises(ValueError):
        w.bash_for(commit, "python3.10", port)
    assert w.main(["--base", commit, "--branch", "61ea433", "--port", str(port)]) == 2
