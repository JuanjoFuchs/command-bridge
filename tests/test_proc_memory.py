"""The server stamps its own memory, so "is it leaking, and does it track the voiceprint?" has data (vela).

JJ: "And if I have a sixty four gig RAM, why are we paging so much? And why did restarting Command
Bridge release memory? Do we have a memory leak?" Three fixes went live that evening; the review of the
voiceprint window then found nothing had recorded the server's memory at all (the timing log had no memory stamp, and
the workstation monitor logs CPU per process only). Now: a `proc_memory` row every memory_stamp_s() (RSS, private bytes,
peak, and the GPU's used MiB), and `rss_mb` on every `voice_scored`, so growth lines up against the voiceprint calls.
psutil only, no model. A test that builds the app starts no loop.
"""
import asyncio
from typing import Any

from command_bridge import config, memstat, server
from tests.test_voice_scored_stamp import _scored, _speak, stamps, state  # noqa: F401 — fixtures


class _Info:
    def __init__(self, rss, private=None, peak=None):
        self.rss, self.peak_wset = rss, peak
        if private is not None:
            self.private = private


class _Proc:
    def __init__(self, info):
        self.info = info

    def memory_info(self):
        if isinstance(self.info, Exception):
            raise self.info
        return self.info


MB = 1024 * 1024


def test_a_sample_is_rss_private_and_peak_in_mb():
    got = memstat.sample(_Proc(_Info(1500 * MB + MB // 2, private=1800 * MB, peak=2100 * MB)))
    assert got == {"rss_mb": 1500.5, "private_mb": 1800.0, "peak_mb": 2100.0}


def test_a_platform_without_private_or_peak_gives_rss_alone():
    assert memstat.sample(_Proc(_Info(64 * MB))) == {"rss_mb": 64.0, "private_mb": None, "peak_mb": None}


def test_a_read_that_fails_is_none_never_an_error():
    assert memstat.sample(_Proc(OSError("access denied"))) is None


def test_a_tick_stamps_proc_memory_with_the_gpu(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    st = server.TunnelState("t", token=None)
    server.memory_tick(st, sample=lambda: {"rss_mb": 900.0, "private_mb": 950.0, "peak_mb": 1200.0},
                       gpu=lambda: 5589, own=lambda: None)
    assert got == [("proc_memory", {"why": "tick", "rss_mb": 900.0, "private_mb": 950.0, "peak_mb": 1200.0,
                                    "gpu_used_mib": 5589})]


def test_a_tick_stamps_the_servers_own_gpu_beside_the_whole_gpus(monkeypatch, tmp_path):
    """The whole GPU holds every other program's memory too: the server's own is its own field."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    server.memory_tick(server.TunnelState("t", token=None), sample=lambda: {"rss_mb": 900.0},
                       gpu=lambda: 6435, own=lambda: 4832)
    assert got == [("proc_memory", {"why": "tick", "rss_mb": 900.0, "gpu_used_mib": 6435, "gpu_own_mib": 4832})]


def test_a_tick_while_the_own_counter_opens_says_why_it_has_no_reading(monkeypatch, tmp_path):
    """The counter opens on its own thread at boot; a row in that window says so."""
    from command_bridge import gpu_own
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    monkeypatch.setattr(gpu_own, "read", lambda pid=None: None)
    monkeypatch.setattr(gpu_own, "status", lambda: "opening")
    server.memory_tick(server.TunnelState("t", token=None), sample=lambda: {"rss_mb": 900.0}, gpu=lambda: 6435)
    assert got == [("proc_memory", {"why": "tick", "rss_mb": 900.0, "gpu_used_mib": 6435,
                                    "gpu_own_unread": "opening"})]


def test_a_tick_with_nothing_readable_stamps_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw)))
    server.memory_tick(server.TunnelState("t", token=None), sample=lambda: None, gpu=lambda: None, own=lambda: None)
    assert got == []


def test_every_voice_score_carries_the_servers_rss(state, monkeypatch, stamps):  # noqa: F811
    monkeypatch.setattr(memstat, "rss_mb", lambda: 1234.5)
    _speak(state, monkeypatch, "magnus, how long is the queue", "me", 0.81, None, 1.0, 3.0)
    scored = _scored(stamps)
    assert scored and scored[-1]["rss_mb"] == 1234.5


def test_the_loop_starts_only_on_a_real_serve():
    app: Any = {}
    asyncio.run(server._start_memory_stamps(app))
    assert "memory_task" not in app


def test_the_interval_is_the_one_decided(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_MEMORY_STAMP_S", raising=False)
    assert config.memory_stamp_s() == 600.0


def test_one_measured_run_can_tick_every_minute_and_no_faster_than_30_s(monkeypatch):
    # vela: a 1-min tick for one run, to place the private-bytes step on boot 7e88's kind of climb
    monkeypatch.setenv("COMMAND_BRIDGE_MEMORY_STAMP_S", "60")
    assert config.memory_stamp_s() == 60.0
    monkeypatch.setenv("COMMAND_BRIDGE_MEMORY_STAMP_S", "5")
    assert config.memory_stamp_s() == 30.0          # one psutil read and one nvidia-smi call a tick: not a busy loop
    monkeypatch.setenv("COMMAND_BRIDGE_MEMORY_STAMP_S", "soon")
    assert config.memory_stamp_s() == 600.0
    # mizar: "inf" parsed and cleared the 30 floor, so that serve would never stamp memory again
    for not_finite in ("inf", "-inf", "nan", "Infinity"):
        monkeypatch.setenv("COMMAND_BRIDGE_MEMORY_STAMP_S", not_finite)
        assert config.memory_stamp_s() == 600.0, not_finite


def test_the_loop_sleeps_the_setting(monkeypatch):
    """Through the real loop: it ticks, then sleeps memory_stamp_s(), not a constant."""
    monkeypatch.setenv("COMMAND_BRIDGE_MEMORY_STAMP_S", "60")
    slept, ticks = [], []

    async def fake_sleep(s):
        slept.append(s)
        raise asyncio.CancelledError                  # one pass is enough

    monkeypatch.setattr(server, "memory_tick", lambda st: ticks.append(st))
    monkeypatch.setattr(server.asyncio, "sleep", fake_sleep)
    app: Any = {"state": object()}
    try:
        asyncio.run(server._memory_loop(app))
    except asyncio.CancelledError:
        pass
    assert ticks and slept == [60.0], (ticks, slept)


def test_the_setting_is_registered_for_describe_and_config_show():
    [row] = [s for s in config.SETTINGS if s["key"] == "COMMAND_BRIDGE_MEMORY_STAMP_S"]
    assert row["resolve"]() in ("600.0", str(config.memory_stamp_s())), row
