"""Recycle the speech recognizer when the GPU it holds has grown, only while nobody is talking (gpu_recycle.py).

2026-11-13: the GPU stepped 4,415 -> 5,439 MB in one step at 17:25 and stayed until a restart; sherpa-onnx gives
no way to set onnxruntime's pool, so the model is reloaded instead. vela 17:57: never with the channel open or
speech pending; stamp before/after; tests planted red."""
import pytest

from command_bridge import asr, config, server, timing
from command_bridge import gpu_recycle as gr


def _due(**kw) -> str | None:
    base: dict = {"used_mib": 5439, "base_mib": 4415, "growth_mib": 1024, "quiet_s": 300.0, "heard_ago": 300.0,
                  "talking": False, "lent": False, "now": 10_000.0, "last_recycle": float("-inf")}
    base.update(kw)
    return gr.due(**base)


def test_a_grown_gpu_with_him_quiet_and_nothing_in_flight_is_due():
    why = _due()
    assert why is not None and "1024" in why


def test_never_heard_since_the_start_counts_as_quiet():
    assert _due(heard_ago=None) is not None


@pytest.mark.parametrize("kw", [
    {"heard_ago": 299.0},                   # he spoke inside the quiet window: he may be about to again
    {"heard_ago": 0.0},
    {"talking": True},                      # an utterance open, pending or transcribing
    {"lent": True},                         # the GPU is lent; the recognizer is on the CPU
    {"used_mib": 5438},                     # grown 1023 < 1024
    {"used_mib": None},                     # nothing measured: never act on a guess
    {"base_mib": None},
    {"growth_mib": 0},                      # off
    {"last_recycle": 10_000.0 - 60},        # inside the cooldown
])
def test_never_due_otherwise(kw):
    assert _due(**kw) is None


def test_the_cooldown_and_default_are_the_decided_literals():
    assert gr.COOLDOWN_S == 1800.0


def test_the_default_line_is_about_2_gb_and_the_quiet_window_several_minutes(monkeypatch):
    """JJ: past about 2 GB over its load size, after several quiet
    minutes, orb on or off, both as settings."""
    monkeypatch.delenv("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", raising=False)
    monkeypatch.delenv("COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S", raising=False)
    assert config.gpu_recycle_growth_mib() == 2048
    assert config.gpu_recycle_quiet_s() == 300.0
    monkeypatch.setenv("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", "0")
    assert config.gpu_recycle_growth_mib() == 0
    monkeypatch.setenv("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", "lots")
    assert config.gpu_recycle_growth_mib() == 2048
    for bad in ("soon", "inf", "nan", "-5"):
        monkeypatch.setenv("COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S", bad)
        assert config.gpu_recycle_quiet_s() == 300.0, bad
    monkeypatch.setenv("COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S", "120")
    assert config.gpu_recycle_quiet_s() == 120.0


def test_the_settings_are_registered():
    keys = {s["key"] for s in config.SETTINGS}
    assert {"COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", "COMMAND_BRIDGE_GPU_RECYCLE_QUIET_S"} <= keys


# ---- the tick on a real TunnelState, with the recognizer and nvidia-smi faked ---------------------------------

class _Rec:
    provider_effective = "cuda"

    def __init__(self):
        self.rebuilt = 0

    def set_provider(self, p):
        assert p is None, "a recycle reloads on the CONFIGURED provider"
        self.rebuilt += 1


@pytest.fixture
def st(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", "1024")
    s = server.TunnelState("gpurec", token=None)
    s.recognizer = _Rec()
    s.channel_open = False
    stamps = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: stamps.append({"stage": stage, **f}))
    s.stamps = stamps
    quiet = {"speech_active": False, "user_speaking": False, "speech_pending": 0, "utterance_open": False}
    s.speech = dict(quiet)
    monkeypatch.setattr(s, "speaking_now", lambda: dict(s.speech))
    return s


def _readings(*values):
    it = iter(values)
    return lambda: next(it)


def test_the_first_reading_is_the_base_and_nothing_runs(st):
    assert server.gpu_recycle_tick(st, now=1000.0, used=_readings(4415)) is None
    assert st.gpu_base_mib == 4415 and st.recognizer.rebuilt == 0


def test_a_step_with_the_orb_off_recycles_stamps_and_rebases(st):
    st.gpu_base_mib = 4415
    out = server.gpu_recycle_tick(st, now=5000.0, used=_readings(5439, 4380))
    assert st.recognizer.rebuilt == 1
    assert out is not None and out["before_mib"] == 5439 and out["after_mib"] == 4380
    assert st.gpu_base_mib == 4380
    rec = [s for s in st.stamps if s["stage"] == "gpu_recycled"][-1]
    assert rec["before_mib"] == 5439 and rec["after_mib"] == 4380 and rec["base_mib"] == 4415


@pytest.mark.parametrize("speech", [
    {"speech_active": True},
    {"utterance_open": True},
    {"speech_pending": 1},
])
def test_never_while_he_is_talking_or_a_turn_is_pending(st, speech):
    st.gpu_base_mib = 4415
    st.speech.update(speech)
    assert server.gpu_recycle_tick(st, now=5000.0, used=_readings(9999)) is None
    assert st.recognizer.rebuilt == 0


def test_with_the_orb_on_and_him_quiet_it_recycles(st):
    """it waited for the orb off and never ran on a day the orb stayed on (JJ's OK)."""
    st.gpu_base_mib = 4415
    st.channel_open = True
    st.last_heard_at = 5000.0 - 301
    assert server.gpu_recycle_tick(st, now=5000.0, used=_readings(9999, 4400)) is not None
    assert st.recognizer.rebuilt == 1


def test_never_inside_the_quiet_window_after_he_spoke(st):
    st.gpu_base_mib = 4415
    st.last_heard_at = 5000.0 - 299
    assert server.gpu_recycle_tick(st, now=5000.0, used=_readings(9999)) is None
    assert st.recognizer.rebuilt == 0


def test_an_utterance_closing_marks_when_he_was_last_heard(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    s = server.TunnelState("heard", token=None)
    assert s.last_heard_at is None
    monkeypatch.setattr(s.buffer, "flush", lambda: object())
    monkeypatch.setattr(server.time, "time", lambda: 1234.5)
    server._close_utterance(s)
    assert s.last_heard_at == 1234.5
    monkeypatch.setattr(s.buffer, "flush", lambda: None)
    monkeypatch.setattr(server.time, "time", lambda: 9999.0)
    server._close_utterance(s)
    assert s.last_heard_at == 1234.5, "nothing closed, nothing heard"


def test_never_while_the_gpu_is_lent_or_the_recognizer_is_on_the_cpu(st):
    st.gpu_base_mib = 4415
    st.gpu_lent_until = 9e9
    assert server.gpu_recycle_tick(st, now=5000.0, used=_readings(9999)) is None
    st.gpu_lent_until = None
    st.recognizer.provider_effective = "cpu"
    assert server.gpu_recycle_tick(st, now=5000.0, used=_readings(9999)) is None
    assert st.recognizer.rebuilt == 0


def test_the_conditions_are_asked_again_under_the_lock(st, monkeypatch):
    """mizar on 66ce3ef: they were read before the lock; he can start talking in the gap. The lock here is
    taken by a stand-in that opens an utterance as it is acquired, the way his first word would land in that gap.
    (It turned the orb on, when the orb stopped blocking a recycle.)"""
    st.gpu_base_mib = 4415

    class Lock:
        def __enter__(self):
            st.speech["utterance_open"] = True
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(st.hub, "gpu_lock", Lock())  # the hub owns it (pytest 9.2 undo)
    assert server.gpu_recycle_tick(st, now=5000.0, used=_readings(9999, 4380)) is None
    assert st.recognizer.rebuilt == 0


def test_a_reload_that_lands_on_the_cpu_is_stamped(st):
    """mizar: CUDA not coming back after the reload showed only on `provider_note`, and every later tick skips."""
    st.gpu_base_mib = 4415

    def to_cpu(p):
        st.recognizer.rebuilt += 1
        st.recognizer.provider_effective = "cpu"
        st.recognizer.provider_note = "cuda unavailable, on cpu: test"
    st.recognizer.set_provider = to_cpu
    server.gpu_recycle_tick(st, now=5000.0, used=_readings(5439, 1000))
    rec = [s for s in st.stamps if s["stage"] == "gpu_recycle_fallback"]
    assert rec and rec[-1]["provider"] == "cpu" and "cuda unavailable" in rec[-1]["note"]


@pytest.mark.parametrize("exc", [RuntimeError("cuda"), OSError("dll"), MemoryError()])
def test_a_reload_that_raises_falls_back_to_the_cpu_model(st, exc):
    """mizar: `set_provider` drops the old model first, so a raise left none and every turn would fail."""
    st.gpu_base_mib = 4415
    calls = []

    whys = []

    def flaky(p, why=None):
        calls.append(p)
        whys.append(why)
        if p is None:
            raise exc
        st.recognizer.provider_effective = p
    st.recognizer.set_provider = flaky
    out = server.gpu_recycle_tick(st, now=5000.0, used=_readings(5439))
    assert calls == [None, "cpu"]
    # The fallback says WHY it is on the cpu, so its note isn't "GPU lent" when nothing was lent (vela 11-13).
    assert whys[1] and "recycle" in whys[1]
    assert "lent" not in asr.cpu_override_note(whys[1]).lower()
    assert out is not None and out["code"] == "gpu_recycle_failed" and out["fallback"] == "cpu"
    rec = [s for s in st.stamps if s["stage"] == "gpu_recycle_failed"][-1]
    assert rec["fallback"] == "cpu"


def test_a_lend_still_reads_gpu_lent_and_a_recycle_fallback_does_not():
    assert asr.cpu_override_note(None) == asr.LENT_NOTE and "GPU lent" in asr.LENT_NOTE
    note = asr.cpu_override_note("the GPU recycle's reload failed (cuda)")
    assert "lent" not in note.lower() and "recycle" in note


# ---- whose GPU: the server's own where Windows can say (gpu_own.py) -----------------------------------------------

def _sources(monkeypatch, own, whole):
    """Fake both readers: `own` and `whole` are lists consumed one reading per call (None = unreadable)."""
    from command_bridge import gpu_own
    o, w = iter(own), iter(whole)
    monkeypatch.setattr(gpu_own, "read", lambda pid=None: next(o))
    monkeypatch.setattr(server, "_gpu_used_mib", lambda: next(w))


def test_another_programs_growth_never_trips_a_recycle_on_the_servers_own_gpu(st, monkeypatch):
    """Boot d54, 09:56-09:57: the whole GPU rose 1,894 MiB, ours by nothing. Measured on our own, no recycle."""
    _sources(monkeypatch, own=[4200, 4210], whole=[6000, 9000])
    server.gpu_recycle_tick(st, now=1000.0)
    assert (st.gpu_base_mib, st.gpu_base_source) == (4200, "own")
    assert server.gpu_recycle_tick(st, now=5000.0) is None and st.recognizer.rebuilt == 0


def test_our_own_growth_recycles_and_rebases_on_our_own_reading(st, monkeypatch):
    _sources(monkeypatch, own=[4200, 6300, 4250], whole=[])
    server.gpu_recycle_tick(st, now=1000.0)
    out = server.gpu_recycle_tick(st, now=5000.0)
    assert out is not None and out["source"] == "own" and (out["before_mib"], out["after_mib"]) == (6300, 4250)
    assert st.recognizer.rebuilt == 1 and st.gpu_base_mib == 4250
    assert st.stamps[-1]["stage"] == "gpu_recycled" and st.stamps[-1]["source"] == "own"


def test_without_the_counter_it_falls_back_to_the_whole_gpu_and_says_so(st, monkeypatch):
    _sources(monkeypatch, own=[None, None, None], whole=[4415, 5439, 4380])
    server.gpu_recycle_tick(st, now=1000.0)
    assert st.gpu_base_source == "whole"
    out = server.gpu_recycle_tick(st, now=5000.0)
    assert out is not None and out["source"] == "whole"


def test_a_switch_between_own_and_whole_starts_a_new_base_and_never_compares_them(st, monkeypatch):
    """Our own 4,200 against the whole GPU's 9,000 is not growth: it is every other program."""
    _sources(monkeypatch, own=[4200, None], whole=[9000])
    server.gpu_recycle_tick(st, now=1000.0)
    assert server.gpu_recycle_tick(st, now=5000.0) is None and st.recognizer.rebuilt == 0
    assert (st.gpu_base_mib, st.gpu_base_source) == (9000, "whole")


def test_a_reading_after_the_recycle_from_the_other_source_is_not_taken_as_the_new_base(st, monkeypatch):
    """The counter went away between the reload and the after-reading: the whole GPU's 9,000 is not our new base."""
    _sources(monkeypatch, own=[4200, 6300, None], whole=[9000])
    server.gpu_recycle_tick(st, now=1000.0)
    out = server.gpu_recycle_tick(st, now=5000.0)
    assert out is not None and out["after_mib"] is None
    assert (st.gpu_base_mib, st.gpu_base_source) == (4200, "own")


def test_another_programs_memory_raises_the_base_instead_of_recycling_again(st):
    """nvidia-smi reads the whole GPU: after a recycle that freed little (someone else holds it), the base is
    the new reading, and the cooldown stops a second one anyway."""
    st.gpu_base_mib = 4415
    server.gpu_recycle_tick(st, now=5000.0, used=_readings(6500, 6400))
    assert st.recognizer.rebuilt == 1 and st.gpu_base_mib == 6400
    server.gpu_recycle_tick(st, now=5000.0 + gr.COOLDOWN_S + 1, used=_readings(6500))
    assert st.recognizer.rebuilt == 1
