"""scripts/kokoro_mem_probe.py with a fake engine and a fake onnxruntime: no model, no GPU."""
import importlib.util
import pathlib
import types

import pytest

_p = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "kokoro_mem_probe.py"
_spec = importlib.util.spec_from_file_location("kokoro_mem_probe", _p)
assert _spec is not None and _spec.loader is not None
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


class _Opts:
    enable_cpu_mem_arena = True


def test_each_variant_changes_only_its_own_setting():
    ort, cfg = types.SimpleNamespace(SessionOptions=_Opts), types.SimpleNamespace(KOKORO_CUDA_SHRINK="gpu:0")
    probe.apply_variant("now", ort, cfg)
    assert ort.SessionOptions is _Opts and cfg.KOKORO_CUDA_SHRINK == "gpu:0"
    probe.apply_variant("cpu_arena_off", ort, cfg)
    assert ort.SessionOptions().enable_cpu_mem_arena is False and cfg.KOKORO_CUDA_SHRINK == "gpu:0"
    ort2, cfg2 = types.SimpleNamespace(SessionOptions=_Opts), types.SimpleNamespace(KOKORO_CUDA_SHRINK="gpu:0")
    probe.apply_variant("cpu_shrink", ort2, cfg2)
    assert cfg2.KOKORO_CUDA_SHRINK == "cpu:0;gpu:0" and ort2.SessionOptions is _Opts
    with pytest.raises(ValueError):
        probe.apply_variant("made-up", ort2, cfg2)


class _Engine:
    def __init__(self, device="gpu", unavailable=None):
        self.device, self.unavailable_reason, self.fell_back, self.shrink_dropped = device, unavailable, None, None
        self.mem, self.said = 100.0, []

    def _load(self):
        self.mem += 380

    def synthesize(self, text, voice, speed, pause):
        self.said.append(text)
        self.mem += 546 if len(self.said) == 1 else 1


def test_the_steps_and_growth_are_read_around_load_and_first_sentence():
    e = _Engine()
    out = probe.run("now", 3, e, lambda: {"rss_mb": e.mem, "private_mb": e.mem * 2}, "made-up-voice")
    assert list(out["steps"]) == ["start", "loaded", "first_sentence", "after_3_more"]
    assert (out["load_rss_mb"], out["first_rss_mb"], out["later_rss_mb"]) == (380, 546, 3)
    assert out["first_private_mb"] == 1092 and out["device"] == "gpu" and len(e.said) == 4


MBb = 2 ** 20


def test_the_census_counts_32_mb_read_write_blocks_and_write_combined_ones():
    rw, wc, c, p = probe.PAGE_READWRITE, probe.PAGE_READWRITE | probe.PAGE_WRITECOMBINE, probe.MEM_COMMIT, probe.MEM_PRIVATE
    regions = [(0x1000, 32 * MBb, rw, p, c),                         # one 32 MB read-write block
               (0x9000, 16 * MBb, rw, p, c), (0x9000, 16 * MBb, rw, p, c),   # two regions of one 32 MB allocation
               (0x5000, 30 * MBb, wc, p, c),                         # write-combined: the GPU driver's
               (0xA000, 32 * MBb, wc, p, c),                         # write-combined AND 32 MB: still not plain
               (0x6000, 32 * MBb, rw, 0x1000000, c),                 # an image (a DLL), not private
               (0x7000, 32 * MBb, rw, p, 0x2000),                    # reserved, not committed
               (0x8000, 8 * MBb, rw, p, c)]                          # another size
    assert probe.block_census(regions) == {"rw32_blocks": 2, "rw32_mb": 64, "wc_blocks": 2, "wc_mb": 62}


def test_each_step_carries_the_census_and_the_dlls_get_their_own_step():
    e = _Engine()
    seen = []
    out = probe.run("now", 1, e, lambda: {"rss_mb": e.mem}, "v", census=lambda: {"rw32_blocks": len(seen)},
                    preload=lambda: seen.append("dlls"))
    assert list(out["steps"]) == ["start", "dlls", "loaded", "first_sentence", "after_1_more"]
    assert out["steps"]["start"]["rw32_blocks"] == 0 and out["steps"]["dlls"]["rw32_blocks"] == 1


def test_own_regions_reads_this_process():
    regions = probe.own_regions()
    if not regions:
        pytest.skip("not Windows")
    assert probe.block_census(regions)["rw32_blocks"] >= 0 and len(regions) > 10


def test_an_unloadable_engine_stops_before_speaking():
    e = _Engine(unavailable="no model")
    out = probe.run("now", 3, e, lambda: {"rss_mb": e.mem}, "v")
    assert e.said == [] and out["unavailable"] == "no model" and "first_rss_mb" not in out
