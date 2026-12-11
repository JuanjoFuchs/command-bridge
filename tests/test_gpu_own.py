"""This server's own dedicated GPU memory, from Windows' per-process counter (gpu_own.py).

nvidia-smi gives the whole GPU, and on boot d54 another program's growth tripped the recognizer recycle and raised its
base past the server's own later step. Windows counts each process's GPU memory (`GPU Process Memory`); this reads it
in process through PDH.
"""
import os

import pytest

from command_bridge import gpu_own

MIB = 1024 * 1024


def test_only_this_pids_instances_are_summed_in_mib():
    items = [("pid_12_luid_0x0_0x1_phys_0", 3000 * MIB), ("pid_12_luid_0x0_0x2_phys_0", 200 * MIB),
             ("pid_123_luid_0x0_0x1_phys_0", 5000 * MIB),   # pid 123 is not pid 12
             ("pid_1_luid_0x0_0x1_phys_0", 7 * MIB)]
    assert gpu_own.own_mib(items, 12) == 3200
    assert gpu_own.own_mib(items, 123) == 5000


def test_no_instance_of_ours_is_nothing_on_the_gpu():
    assert gpu_own.own_mib([("pid_9_luid_0x0_0x1_phys_0", 100 * MIB)], 12) == 0
    assert gpu_own.own_mib([], 12) == 0


def test_off_windows_it_is_none(monkeypatch):
    monkeypatch.setattr(gpu_own.os, "name", "posix")
    assert gpu_own.read() is None


@pytest.fixture
def fresh(monkeypatch):
    """A reader that has opened nothing yet, on 'Windows'."""
    monkeypatch.setattr(gpu_own.os, "name", "nt")
    monkeypatch.setattr(gpu_own, "_query", None)
    monkeypatch.setattr(gpu_own, "_status", "unopened")


def _wait_status(want, limit_s=10.0):
    import time
    end = time.monotonic() + limit_s
    while gpu_own.status() != want and time.monotonic() < end:
        time.sleep(0.01)
    return gpu_own.status()


def test_a_machine_without_the_counter_answers_none_and_stops_asking(fresh, monkeypatch):
    calls = []

    def no_counter():
        calls.append(1)
        raise OSError("no GPU Process Memory counter set")

    monkeypatch.setattr(gpu_own, "_open", no_counter)
    gpu_own.warm()
    assert _wait_status("unavailable") == "unavailable"
    assert gpu_own.read() is None and gpu_own.read() is None
    gpu_own.warm()
    assert calls == [1], "asked once, not every tick"


def test_a_read_while_the_counter_is_still_opening_never_waits_on_it(fresh, monkeypatch):
    """The first PDH open took ~4 s, and read() held its lock through it, so a
    decode or a clip in the first seconds after a start waited. A read during the open returns no reading at once."""
    import threading
    opened = threading.Event()

    def slow_open():
        opened.wait()                                  # as long as the test likes: the read must not wait on it
        return ("pdh", "q", "c")

    monkeypatch.setattr(gpu_own, "_open", slow_open)
    monkeypatch.setattr(gpu_own, "_items", lambda *a: [("pid_5_luid_0x0_0x1_phys_0", 10 * MIB)])
    got = []
    reader = threading.Thread(target=lambda: got.append(gpu_own.read(pid=5)), daemon=True)
    reader.start()
    reader.join(timeout=5)
    try:
        assert not reader.is_alive(), "the read waited on the open"
        assert got == [None] and gpu_own.status() == "opening"
    finally:
        opened.set()
    assert _wait_status("ready") == "ready"
    assert gpu_own.read(pid=5) == 10


def test_a_failed_collect_on_an_open_query_asks_again_next_time(monkeypatch):
    monkeypatch.setattr(gpu_own.os, "name", "nt")
    monkeypatch.setattr(gpu_own, "_query", ("pdh", "q", "c"))
    monkeypatch.setattr(gpu_own, "_status", "ready")
    answers = iter([OSError("collect failed"), [("pid_5_luid_0x0_0x1_phys_0", 10 * MIB)]])

    def items(*_a):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(gpu_own, "_items", items)
    assert gpu_own.read(pid=5) is None
    assert gpu_own.read(pid=5) == 10


@pytest.mark.skipif(os.name != "nt", reason="Windows' GPU Process Memory counter")
def test_on_this_machine_the_counter_reads_this_process(monkeypatch):
    """A real read of this test process. Where PDH has the counter set, the answer is a number (0 if it holds no GPU
    memory), never None: the first cut read PDH_MORE_DATA as a signed int and answered None on a machine that has it."""
    monkeypatch.setattr(gpu_own, "_query", None)
    monkeypatch.setattr(gpu_own, "_status", "unopened")
    try:
        gpu_own._open()
    except OSError:
        pytest.skip("no GPU Process Memory counter set on this machine")
    gpu_own.warm()
    assert _wait_status("ready", limit_s=60) == "ready"
    got = gpu_own.read()
    assert isinstance(got, int) and got >= 0


# ---- which engine's pool grows: gpu_own.step around each decode and each synthesis (lead 3) ----------------------

@pytest.fixture
def steps(monkeypatch):
    """A sink that keeps the records, and our own GPU read from a list (one reading per call)."""
    class Steps(list):
        def readings(self, *values):
            it = iter(values)
            monkeypatch.setattr(gpu_own, "read", lambda pid=None: next(it))

    got = Steps()
    monkeypatch.setattr(gpu_own, "_step_sink", got.append)
    monkeypatch.setattr(gpu_own, "_steps_running", 0)
    monkeypatch.setattr(gpu_own, "_steps_started", 0)
    return got


def test_a_move_of_100_mib_or_more_is_one_record(steps):
    steps.readings(4000, 4775)
    with gpu_own.step("asr", audio_s=8.0):
        pass
    assert len(steps) == 1
    rec = steps[0]
    assert {k: rec[k] for k in ("engine", "before_mib", "after_mib", "delta_mib", "overlapped", "audio_s")} == {
        "engine": "asr", "before_mib": 4000, "after_mib": 4775, "delta_mib": 775, "overlapped": False, "audio_s": 8.0}


def test_a_smaller_move_or_a_fall_under_100_is_not_recorded_and_a_big_fall_is(steps):
    steps.readings(4000, 4099, 4000, 3850)
    with gpu_own.step("tts"):
        pass
    assert steps == []
    with gpu_own.step("tts"):
        pass
    assert [r["delta_mib"] for r in steps] == [-150]


def test_a_step_while_the_counter_is_opening_says_it_was_unread(steps, monkeypatch):
    """No reading in the seconds the counter opens, and the record says so; silence would read as
    "no step"."""
    monkeypatch.setattr(gpu_own.os, "name", "nt")
    monkeypatch.setattr(gpu_own, "read", lambda pid=None: None)
    monkeypatch.setattr(gpu_own, "_status", "opening")
    with gpu_own.step("asr", audio_s=1.0):
        pass
    assert list(steps) == [{"engine": "asr", "unread": "counter_opening", "audio_s": 1.0}]
    monkeypatch.setattr(gpu_own, "_status", "unavailable")      # a machine without it: nothing to say per decode
    with gpu_own.step("asr", audio_s=1.0):
        pass
    assert len(steps) == 1


def test_without_a_sink_nothing_is_read(monkeypatch):
    monkeypatch.setattr(gpu_own, "_step_sink", None)
    monkeypatch.setattr(gpu_own, "read", lambda pid=None: (_ for _ in ()).throw(AssertionError("read")))
    with gpu_own.step("asr"):
        pass


def test_two_engines_at_once_are_flagged_overlapped(steps):
    steps.readings(4000, 4100, 4400, 4900)        # outer before, inner before, inner after, outer after
    with gpu_own.step("asr"):
        with gpu_own.step("tts"):
            pass
    assert [(r["engine"], r["overlapped"]) for r in steps] == [("tts", True), ("asr", True)]


def test_the_bodys_exception_passes_through_and_the_step_is_still_recorded(steps):
    steps.readings(4000, 4500)
    with pytest.raises(ValueError):
        with gpu_own.step("asr"):
            raise ValueError("decode failed")
    assert len(steps) == 1


def test_a_sink_that_raises_never_breaks_what_it_measured(monkeypatch):
    monkeypatch.setattr(gpu_own, "_step_sink", lambda rec: (_ for _ in ()).throw(RuntimeError("sink")))
    it = iter([4000, 4500])
    monkeypatch.setattr(gpu_own, "read", lambda pid=None: next(it))
    with gpu_own.step("asr"):
        pass


def test_a_decode_is_stepped_as_asr(steps, monkeypatch):
    from command_bridge import asr, memstat
    monkeypatch.setattr(memstat, "_load_sink", None)
    rec = asr.Recognizer(engine="parakeet")
    monkeypatch.setattr(rec, "_ensure_parakeet", lambda: None)
    monkeypatch.setattr(rec, "_transcribe_parakeet", lambda samples, final: "hello there")
    steps.readings(4000, 4775)
    import numpy as np
    assert rec._run(np.zeros(16000 * 2, dtype=np.float32), final=True) == "hello there"
    assert [(r["engine"], r["audio_s"], r["final"]) for r in steps] == [("asr", 2.0, True)]


def test_a_kokoro_clip_is_stepped_as_tts_and_marks_one_that_loaded_the_model(steps, monkeypatch):
    from command_bridge import tts
    k = tts._ResidentKokoro()
    monkeypatch.setattr(k, "_synthesize", lambda *a, **kw: (b"\x00\x00", 24000, None))
    steps.readings(4000, 5000, 5000, 5300)
    k.synthesize("first clip", "bm_daniel", 1.0, 0.3)
    k._kokoro = object()                           # loaded now
    k.synthesize("second", "bm_daniel", 1.0, 0.3)
    assert [(r["engine"], r["chars"], r["with_load"]) for r in steps] == [("tts", 10, True), ("tts", 6, False)]
