"""doctor and status say who else is on his GPU and how much of it is left (gpustat.py).

another program's upscale held his GPU at 7,876 of 8,192 MiB and one speech decode hung for nine minutes; nothing
in doctor or status could have said a stranger was on the GPU. NO GPU HERE: nvidia-smi's output is canned, in the shape his
machine prints (driver 610.60, WDDM).
"""
import threading
import types
from typing import Any

from command_bridge import cli, config, gpustat

STALL_GPU = "100, 8192, 7876, 316\n"            # (the upscale)
IDLE_GPU = "0, 8192, 1319, 6726\n"              # (nothing but the desktop)


def _proc(pid, typ, name):
    return (f"        GPU instance ID                   : N/A\n        Compute instance ID               : N/A\n"
            f"        Process ID                        : {pid}\n            Type                          : {typ}\n"
            f"            Name                          : {name}\n"
            f"            Used GPU Memory               : Not available in WDDM driver model\n")


PIDS = ("==============NVSMI LOG==============\n\nAttached GPUs : 1\nGPU 00000000:01:00.0\n    Processes\n"
        + _proc(31480, "C", "C:\\Users\\x\\command-bridge\\venv\\Scripts\\python.exe")
        + _proc(48812, "C", "C:\\Tools\\upscale\\realesrgan.exe")
        + _proc(4488, "C+G", "C:\\Program Files (x86)\\Microsoft\\EdgeWebView\\Application\\msedgewebview2.exe")
        + _proc(2468, "C+G", "")
        + _proc(44868, "C+G", "C:\\Users\\x\\AppData\\Local\\Programs\\Obsidian\\Obsidian.exe"))
DESKTOP_ONLY = ("    Processes\n" + _proc(31480, "C", "python.exe") + _proc(4488, "C+G", "msedgewebview2.exe")
                + _proc(23940, "C+G", "WindowsTerminal.exe"))


def run_with(gpu=STALL_GPU, pids=PIDS, code=0):
    def run(cmd, **k):
        return types.SimpleNamespace(stdout=gpu if "--query-gpu" in cmd[1] else pids, stderr="", returncode=code)
    return run


def test_the_reading_parses_use_memory_and_each_process_type():
    s = gpustat.read(run_with())
    assert (s["util_pct"], s["total_mib"], s["used_mib"], s["free_mib"]) == (100, 8192, 7876, 316) and s["error"] is None
    assert [(a["pid"], a["type"], a["name"], a["used_mib"]) for a in s["apps"]] == [
        (31480, "C", "python.exe", None), (48812, "C", "realesrgan.exe", None),
        (4488, "C+G", "msedgewebview2.exe", None), (2468, "C+G", "", None), (44868, "C+G", "Obsidian.exe", None)]


def test_no_nvidia_smi_is_an_error_said_never_raised():
    def gone(cmd, **k):
        raise FileNotFoundError("nvidia-smi")
    s = gpustat.read(gone)
    assert s["error"].startswith("nvidia-smi unavailable") and s["apps"] == []


def test_the_report_names_compute_strangers_only_and_calls_the_stall_low_and_busy():
    r = gpustat.report(gpustat.read(run_with()), {31480}, 1024)
    assert r["low"] is True and r["busy"] is True and r["free_mib"] == 316
    assert [a["name"] for a in r["others"]] == ["realesrgan.exe"]   # not its own server, not the desktop
    assert r["desktop"] == 3


def test_an_idle_gpu_with_only_the_desktop_on_it_is_nothing_to_report():
    # (procyon's first cut counted every C+G desktop process as a stranger: doctor degraded on an idle GPU)
    r = gpustat.report(gpustat.read(run_with(gpu=IDLE_GPU, pids=DESKTOP_ONLY)), {31480}, 1024)
    assert (r["low"], r["busy"], r["others"], r["desktop"]) == (False, False, [], 2)


def test_status_never_waits_one_refresh_at_a_time_and_says_the_age():
    gpustat.reset()
    started = []
    first = gpustat.cached(60, reader=lambda: {"free_mib": 1, "at": 0, "apps": []}, start=started.append)
    assert first is None and len(started) == 1                     # nothing yet: it didn't wait, it started one
    again = gpustat.cached(60, reader=lambda: {}, start=started.append)
    assert again is None and len(started) == 1                     # one refresh at a time
    started[0]()                                                   # the refresh lands
    snap = gpustat.cached(60, start=started.append)
    assert snap is not None and snap["free_mib"] == 1 and len(started) == 2            # (stale, at=0: one more started, this one returned)
    gpustat.reset()


def test_doctor_calls_the_stall_degraded_with_the_fix():
    c = cli._gpu_check(read=lambda: gpustat.read(run_with()), runtime=lambda s: {"pid": 31480})
    assert c["name"] == "gpu" and c["ok"] is True and c["status"] == "degraded"
    assert "316 of 8192 MiB free" in c["detail"] and "in use 100% (busy)" in c["detail"]
    assert "realesrgan.exe (pid 48812)" in c["detail"] and "python.exe" not in c["detail"]
    assert "speech recognizer" in c["remedy"]


def test_doctor_with_no_nvidia_smi_is_info_that_still_names_a_remedy():
    """Claude cloud VM (Linux, no GPU): the unread row was `info` with no remedy, which the doctor contract
    forbids, so test_doctor_gives_every_actionable_check_a_remedy failed on any machine without nvidia-smi."""
    def gone(cmd, **k):
        raise FileNotFoundError("nvidia-smi")
    c = cli._gpu_check(read=lambda: gpustat.read(gone), runtime=lambda s: {})
    assert c["name"] == "gpu" and c["ok"] is True and c["status"] == "info"
    assert "nvidia-smi unavailable" in c["detail"] and "nvidia-smi" in c["remedy"]


def test_doctor_on_an_idle_gpu_with_its_desktop_is_plain_ok():
    c = cli._gpu_check(read=lambda: gpustat.read(run_with(gpu=IDLE_GPU, pids=DESKTOP_ONLY)),
                       runtime=lambda s: {"pid": 31480})
    assert c["ok"] is True and c["status"] == "ok" and "no other compute process" in c["detail"]
    assert "2 desktop process(es)" in c["detail"]


def test_status_carries_gpu_memory_beside_the_lend_state_never_over_it(monkeypatch, tmp_path):
    # (caught: a first cut named it `gpu`, which is spec 053's held/lent, and test_gpu_lend went red)
    from command_bridge import server
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    gpustat.reset()
    monkeypatch.setattr(gpustat, "read", lambda run=None: {**gpustat.parse_gpu(STALL_GPU),
                                                           "apps": gpustat.parse_apps(PIDS), "error": None,
                                                           "at": 9e12})
    st = server.TunnelState("t", token=None)
    st.snapshot()                                         # (the first one starts the refresh on its thread)
    for _ in range(50):
        if gpustat.cached(60, start=lambda fn: None):
            break
        threading.Event().wait(0.02)
    snap = st.snapshot()
    assert snap["gpu"] in ("held", "lent")
    assert snap["gpu_memory"]["free_mib"] == 316 and snap["gpu_memory"]["low"] and snap["gpu_memory"]["busy"]
    gpustat.reset()


def test_a_gpu_reading_growing_older_wakes_no_watch(monkeypatch, tmp_path):
    """`gpu_memory.age_s` moves every 0.1 s on its own. Counted as news, the status pump pushed every watch a snapshot
    on every re-check (each second idle, five a second while he talks), which spec 057 exists to stop; found as
    test_voicecheck's counter test failing only in the full suite, where an earlier test had warmed this cache."""
    import asyncio
    import time

    from command_bridge import server
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    gpustat.reset()
    gpustat.cached(60, reader=lambda: {**gpustat.parse_gpu(IDLE_GPU), "apps": [], "error": None, "at": time.time()},
                   start=lambda fn: fn())                    # a fresh reading, in place: no refresh during the test
    st = server.TunnelState("t", token=None)

    async def go():
        st.status_dirty = asyncio.Event()
        sub: asyncio.Queue = asyncio.Queue(maxsize=1000)
        st.status_subs.add(sub)
        app: Any = {"state": st}
        pump = asyncio.create_task(server._status_pump(app))
        st.status_dirty.set()
        await asyncio.sleep(0.05)
        first = sub.qsize()
        await asyncio.sleep(0.3)                             # the reading's age_s moves by 0.3; nothing else does
        st.status_dirty.set()
        await asyncio.sleep(0.05)
        pump.cancel()
        return first, sub.qsize()

    try:
        first, last = asyncio.run(go())
    finally:
        gpustat.reset()
    assert first == 1, "fixture: the pump must be pushing"
    assert last == first, "only the reading's age moved, and that isn't news"


def test_busy_starts_at_exactly_90_and_low_just_under_the_headroom():
    def r(util, free):
        return gpustat.report({"util_pct": util, "free_mib": free, "total_mib": 8192, "apps": [], "at": 0}, set(), 1024)
    assert r(90, 5000)["busy"] is True and r(89, 5000)["busy"] is False
    assert r(0, 1023)["low"] is True and r(0, 1024)["low"] is False


def test_the_headroom_is_1024_mib_and_busy_is_90_percent():
    assert config.gpu_headroom_mib() == 1024 and gpustat.BUSY_PCT == 90
