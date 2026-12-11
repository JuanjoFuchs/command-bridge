"""Lyra's perf checks 2 and 3 for the rigs: the page's own frame times, the JS heap's slope, and drift against a
baseline of made-up-data rig numbers (scripts/soakmeasure.py, wired into scripts/pageprofile.py). No browser, no server.
"""
import argparse
import importlib.util
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import soakmeasure as sm  # noqa: E402

_spec = importlib.util.spec_from_file_location("pageprofile", SCRIPTS / "pageprofile.py")
assert _spec is not None and _spec.loader is not None
pp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pp)
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def test_percentiles_are_nearest_rank():
    xs = [16.7] * 18 + [33.3, 100.0]
    assert sm.percentile(xs, 50) == 16.7 and sm.percentile(xs, 95) == 33.3 and sm.percentile([], 50) is None
    assert sm.frame_stats(xs) == {"frames": 20, "p50_ms": 16.7, "p95_ms": 33.3, "max_ms": 100.0}
    assert sm.frame_stats(None) == {"frames": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}


def test_the_slope_is_mb_per_minute():
    assert sm.slope([(0, 10.0), (1, 12.0), (2, 14.0)]) == 2.0
    assert sm.slope([(0, 10.0)]) is None and sm.slope([(1, 5.0), (1, 6.0)]) is None


@needs_node
def test_frame_times_are_the_pages_own_frames_and_add_none():
    js = ("let rafs = []; const window = { requestAnimationFrame(cb) { rafs.push(cb); return rafs.length; } };\n"
          + sm.FRAME_TIMES + """
const run = (t) => { const q = rafs; rafs = []; q.forEach((cb) => cb(t)); };
let n = 0; const loop = () => { n++; if (n < 4) window.requestAnimationFrame(loop); };
window.requestAnimationFrame(loop); window.requestAnimationFrame(() => 0);   // two callbacks in one frame
run(1000); run(1016); run(1050); run(1066);
console.log(JSON.stringify({ gaps: window.__soakFrames, ours: rafs.length, n }));""")
    r = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert r["gaps"] == [16, 34, 16], "one gap per frame, two callbacks in a frame counted once"
    assert r["ours"] == 0 and r["n"] == 4, "no frame is asked for that the page didn't ask for"


class _Frame:
    def __init__(self, url, gaps):
        self.url, self.gaps = url, gaps

    def evaluate(self, js):
        if self.gaps is None:
            raise RuntimeError("navigating")
        g, self.gaps = self.gaps, []
        return g


def test_every_frame_is_read_and_named_by_its_path_never_its_query():
    page = type("P", (), {})()
    page.frames = [_Frame("http://127.0.0.1:9/?token=made-up-secret", []),
                   _Frame("http://127.0.0.1:9/ui?token=made-up-secret", [16.7] * 30),
                   _Frame("http://127.0.0.1:9/canvas?token=made-up-secret", [33.3] * 3),
                   _Frame("about:blank", None)]
    r = sm.read_frames(page)
    assert (r["frame"], r["frames"], r["p50_ms"]) == ("/ui", 30, 16.7), "the busiest frame is the headline"
    assert set(r["by_frame"]) == {"/", "/ui", "/canvas", "about:blank"}
    assert r["by_frame"]["/"]["frames"] == 0 and r["by_frame"]["about:blank"]["frames"] == 0
    assert "made-up-secret" not in json.dumps(r)
    assert sm.read_frames(page)["frames"] == 0, "each read covers its own window"


def test_frame_labels_keep_the_path_only():
    assert sm.frame_label("http://h:1/ui?token=x#y") == "/ui"
    assert sm.frame_label("http://h:1") == "/" and sm.frame_label("about:blank") == "about:blank"


def test_drift_is_read_against_its_rig_and_scenario_with_the_machine_load():
    base = {"pageprofile": {"s1": {"numbers": {"task_s_per_s": 0.05, "frame_p95_ms": 20.0}, "machine_cpu_pct": 12,
                                   "at": "made-up"}}}
    r = sm.compare({"task_s_per_s": 0.06, "frame_p95_ms": None, "js_heap_mb_per_min": 0.1}, "pageprofile", "s1", 40,
                   base)
    assert r["numbers"]["task_s_per_s"] == {"now": 0.06, "baseline": 0.05, "drift_pct": 20.0}
    assert r["numbers"]["frame_p95_ms"]["drift_pct"] is None and r["numbers"]["js_heap_mb_per_min"]["baseline"] is None
    assert (r["machine_cpu_pct"], r["baseline_machine_cpu_pct"], r["scenario"]) == (40, 12, "s1")
    assert sm.compare({"x": 1.0}, "pageprofile", "other", None, base)["numbers"]["x"]["baseline"] is None


def _args(**kw):
    d = {"scenario": "", "fake_fleet": "8,200", "fake_turns": 0, "fake_transcript": 0, "level_noise": False,
         "seconds": 60, "dom": False, "update_baseline": False}
    d.update(kw)
    return argparse.Namespace(**d)


REPORT = {"per_second": {"TaskDuration": 0.05, "ScriptDuration": 0.02}, "frame_times": {"p50_ms": 16.7,
          "p95_ms": 33.3, "frames": 120}, "js_heap_mb_per_min": 0.1, "heap_diff": {"self_size_bytes": 2048},
          "machine_cpu_pct_during": 9.0}


def test_the_rig_reports_drift_and_only_its_flag_writes_the_baseline(tmp_path):
    path = str(tmp_path / "perf_baseline.json")
    first = pp.baseline_report(_args(), REPORT, path)
    assert first["numbers"]["task_s_per_s"]["baseline"] is None and "updated" not in first
    assert not pathlib.Path(path).exists(), "no flag: nothing written"
    pp.baseline_report(_args(update_baseline=True), REPORT, path)
    saved = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    scen = pp.scenario_of(_args())
    assert saved["pageprofile"][scen]["numbers"]["heap_grew_bytes"] == 2048
    assert saved["pageprofile"][scen]["machine_cpu_pct"] == 9.0
    again = pp.baseline_report(_args(), {**REPORT, "per_second": {"TaskDuration": 0.1}}, path)
    assert again["numbers"]["task_s_per_s"]["drift_pct"] == 100.0
    assert pp.baseline_report(_args(seconds=120), REPORT, path)["numbers"]["task_s_per_s"]["baseline"] is None, \
        "another scenario has its own baseline"


def test_the_shipped_baseline_holds_rig_numbers_only():
    data = sm.load_baseline()
    for rig, scens in data.items():
        assert rig in ("pageprofile", "colonysoak")
        for s in scens.values():
            assert set(s) == {"numbers", "machine_cpu_pct", "at"}
            assert all(v is None or isinstance(v, (int, float)) for v in s["numbers"].values())
