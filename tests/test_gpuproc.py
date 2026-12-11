"""scripts/gpuproc.py: the per-process GPU read that goes red on the GPU bug. Light: the pure aggregation and the red
rule on made-up counter samples; nothing reads the real counters."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import gpuproc as g  # noqa: E402

GPU = "pid_100_luid_0x0_0x1_phys_0_eng_0_engtype_3D"
GPU2 = "pid_100_luid_0x0_0x1_phys_0_eng_5_engtype_3D"
COPY = "pid_100_luid_0x0_0x1_phys_0_eng_4_engtype_Copy"
OTHER = "pid_200_luid_0x0_0x1_phys_0_eng_0_engtype_3D"


def test_engines_of_one_type_sum_within_a_sample_and_average_over_samples():
    agg = g.aggregate([[(GPU, 30.0), (GPU2, 10.0), (COPY, 4.0)], [(GPU, 20.0)]])
    assert agg[100]["3d"] == {"mean": 30.0, "max": 40.0}
    assert agg[100]["copy"] == {"mean": 2.0, "max": 4.0}


def test_a_sample_a_process_is_missing_from_counts_as_zero():
    agg = g.aggregate([[(OTHER, 50.0)], [], [(OTHER, 10.0)]])
    assert agg[200]["3d"] == {"mean": 20.0, "max": 50.0}


def test_an_instance_that_names_no_pid_is_ignored():
    assert g.aggregate([[("_Total", 99.0)]]) == {}


def rows():
    return [{"pid": 1, "name": "chrome.exe", "type": "gpu-process", "cmd": "chrome.exe --type=gpu-process",
             "engines": {"3d": {"mean": 45.0, "max": 80.0}}},
            {"pid": 2, "name": "python.exe", "cmd": "python -m command_bridge serve",
             "engines": {"3d": {"mean": 60.0, "max": 70.0}}}]


def test_red_only_past_the_threshold_on_the_engine_named():
    assert [r["pid"] for r in g.red(rows(), 40, "chrome", "3d")] == [1]
    assert g.red(rows(), 50, "chrome", "3d") == []
    assert g.red(rows(), 10, "chrome", "copy") == []


def test_red_without_a_name_takes_every_process():
    assert [r["pid"] for r in g.red(rows(), 40, None, "3d")] == [1, 2]
