"""Recycle the speech recognizer when the GPU it holds has grown, only while nobody is talking (gpu_recycle.py).

2026-11-13: the GPU stepped 4,415 -> 5,439 MB in one step at 17:25 and stayed until a restart; sherpa-onnx gives
no way to set onnxruntime's pool, so the model is reloaded instead. vela 17:57: never with the channel open or
speech pending; stamp before/after; tests planted red."""
import pytest

from command_bridge import asr, config, server, timing
from command_bridge import gpu_recycle as gr


def _due(**kw) -> str | None:
    base: dict = {"used_mib": 5439, "base_mib": 4415, "growth_mib": 1024, "channel_open": False, "talking": False,
                  "lent": False, "now": 10_000.0, "last_recycle": float("-inf")}
    base.update(kw)
    return gr.due(**base)


def test_a_grown_gpu_with_the_orb_off_and_nothing_in_flight_is_due():
    why = _due()
    assert why is not None and "1024" in why


@pytest.mark.parametrize("kw", [
    {"channel_open": True},                 # the orb is on: he may speak any moment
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


def test_the_default_line_is_one_step(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", raising=False)
    assert config.gpu_recycle_growth_mib() == 1024
    monkeypatch.setenv("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", "0")
    assert config.gpu_recycle_growth_mib() == 0
    monkeypatch.setenv("COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB", "lots")
    assert config.gpu_recycle_growth_mib() == 1024


def test_the_setting_is_registered():
    assert any(s["key"] == "COMMAND_BRIDGE_GPU_RECYCLE_GROWTH_MB" for s in config.SETTINGS)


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


def test_never_with_the_channel_open(st):
    st.gpu_base_mib = 4415
    st.channel_open = True
    assert server.gpu_recycle_tick(st, now=5000.0, used=_readings(9999)) is None
    assert st.recognizer.rebuilt == 0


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
    taken by a stand-in that turns the orb on as it is acquired, the way his tap would land in that gap."""
    st.gpu_base_mib = 4415

    class Lock:
        def __enter__(self):
            st.channel_open = True
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(st, "gpu_lock", Lock())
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


def test_another_programs_memory_raises_the_base_instead_of_recycling_again(st):
    """nvidia-smi reads the whole GPU: after a recycle that freed little (someone else holds it), the base is
    the new reading, and the cooldown stops a second one anyway."""
    st.gpu_base_mib = 4415
    server.gpu_recycle_tick(st, now=5000.0, used=_readings(6500, 6400))
    assert st.recognizer.rebuilt == 1 and st.gpu_base_mib == 6400
    server.gpu_recycle_tick(st, now=5000.0 + gr.COOLDOWN_S + 1, used=_readings(6500))
    assert st.recognizer.rebuilt == 1
