"""colonysoak.py: a soak of TNI's colony page on simulated time, on made-up data, counting live canvases.

The pure parts here (the moving world, the slope, the refusals, the canvas counter run in node); the run itself needs a
built TNI and a real GPU and is the rig's to run, not the test suite's.
"""
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import colonysoak as cs  # noqa: E402

DOC = {"t": 1000, "floors": [{"key": "shop", "label": "shop", "stations": [
    {"key": "a", "label": "m1.ts", "touching": "m1.ts"}, {"key": "b", "label": "m2.ts"}]}], "agents": []}


def test_the_world_moves_station_files_with_simulated_time_and_only_then():
    w0, w4, w5 = (cs.moving_world(DOC, s, 5) for s in (0, 4.9, 5))
    labels = lambda w: [st["label"] for st in w["floors"][0]["stations"]]   # noqa: E731
    assert labels(w0) == labels(w4), "inside one interval the world holds still"
    assert labels(w5) != labels(w0) and len(set(labels(w5))) == 2
    assert w5["floors"][0]["stations"][0]["touching"] == labels(w5)[0] and "touching" not in w5["floors"][0]["stations"][1]
    assert w5["t"] == 1005 and DOC["floors"][0]["stations"][0]["label"] == "m1.ts", "the fixture itself is untouched"
    assert all(lbl.split("-")[0] in cs.WORDS for lbl in labels(w5)), "made-up names only"


def test_a_long_run_shows_many_distinct_labels():
    seen = {st["label"] for s in range(0, 600, 5) for st in cs.moving_world(DOC, s, 5)["floors"][0]["stations"]}
    assert len(seen) == 121


def test_the_slope():
    assert cs.slope([(2, 10), (3, 12), (4, 14)]) == 2
    assert cs.slope([(2, 5), (3, 5)]) == 0
    assert cs.slope([(2, 5)]) is None


@pytest.mark.parametrize("renderer, real", [
    ("ANGLE (NVIDIA, NVIDIA GeForce RTX 4070 Laptop GPU Direct3D11 vs_5_0 ps_5_0, D3D11)", True),
    ("ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)", True),
    ("ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero) (0x0000C0DE)), SwiftShader driver)", False),
    ("Google SwiftShader", False),
    ("ANGLE (Microsoft, Microsoft Basic Render Driver Direct3D11 vs_5_0 ps_5_0, D3D11)", False),
    ("llvmpipe (LLVM 15.0.7, 256 bits)", False),
    ("", False),
    (None, False),
])
def test_only_a_real_gpu_passes(renderer, real):
    assert cs.real_gpu(renderer) is real


def test_headless_is_new_mode_with_the_gpu_and_headed_is_off_screen():
    h, w = cs.launch_options(False), cs.launch_options(True)
    assert h["headless"] is True and h["channel"] == "chromium" and "--use-angle=d3d11" in h["args"]
    assert not any(x.startswith("--window-position") for x in h["args"])
    assert w["headless"] is False and "--window-position=-32000,-32000" in w["args"] and "--enable-gpu" in w["args"]
    assert not any("swiftshader" in x.lower() for x in h["args"] + w["args"])


def test_the_gpu_is_checked_before_the_colony_loads_and_a_software_gl_refuses():
    src = pathlib.Path(str(cs.__file__)).read_text(encoding="utf-8")
    check, colony = src.index("renderer = page.evaluate(RENDERER_JS)"), src.index('page.goto(f"http://127.0.0.1:{relay.port}/"')
    assert check < colony
    assert "if not real_gpu(renderer):" in src and "return 2" in src[check:colony]


def test_the_heap_is_read_with_the_performance_domain_on():
    """getMetrics answers nothing until Performance.enable: the first soak read a JS heap of 0.0 at every sample."""
    src = pathlib.Path(str(cs.__file__)).read_text(encoding="utf-8")
    assert src.index('cdp.send("Performance.enable")') < src.index('cdp.send("Performance.getMetrics")')


def test_the_gpu_process_memory_is_summed_from_its_own_process_only():
    class P:
        def __init__(self, cmd, private):
            self._cmd, self._p = cmd, private

        def cmdline(self):
            return self._cmd

        def memory_info(self):
            return type("M", (), {"private": self._p, "rss": self._p})()

    class Ps:
        Error = Exception

        @staticmethod
        def Process(pid):
            return type("B", (), {"children": lambda self, recursive: [
                P(["chrome", "--type=gpu-process"], 300 * 2**20), P(["chrome", "--type=renderer"], 900 * 2**20)]})()
    assert cs.gpu_private_mb([1], ps=Ps) == 300.0
    assert cs.gpu_private_mb([], ps=Ps) is None


def test_a_live_tni_is_refused():
    with pytest.raises(SystemExit, match="scratch TNI only"):
        cs.SoakRelay({"live": "http://127.0.0.1:8790"}, 5)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_canvas_counter_counts_2d_canvases_once_and_their_collection():
    js = """
let fin = [];
globalThis.FinalizationRegistry = class { constructor(cb) { this.cb = cb; } register(o) { fin.push(this.cb); } };
class HTMLCanvasElement { getContext(type) { return { type }; } }
globalThis.window = { HTMLCanvasElement, OffscreenCanvas: undefined };
globalThis.WeakSet = Set;
""" + cs.CANVAS_COUNTER + """
const a = new HTMLCanvasElement(), b = new HTMLCanvasElement(), c = new HTMLCanvasElement();
a.getContext("2d"); a.getContext("2d"); b.getContext("2d"); c.getContext("webgl");
const before = window.__soakCanvases();
fin[0]();                                   // one of them collected
console.log(JSON.stringify({ before, after: window.__soakCanvases() }));
"""
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert out == {"before": {"made": 2, "gone": 0, "live": 2}, "after": {"made": 2, "gone": 1, "live": 1}}


def test_tni_holds_read_in_its_real_shape_and_null_when_absent():
    raw = {"liveCanvases": 300, "labelCache": {"size": 190, "cap": 198}, "labelsInUse": 99}
    assert cs.holds_fields(raw) == {"tni_live_canvases": 300, "label_size": 190, "label_cap": 198, "labels_in_use": 99}
    assert cs.holds_fields(None) == dict.fromkeys(["tni_live_canvases", "label_size", "label_cap", "labels_in_use"])
    assert cs.holds_fields({"labelCache": "x", "labelsInUse": True})["labels_in_use"] is None


def test_the_label_cache_promise_is_checked_every_sample():
    ok = [{"sim_min": 1, "label_size": 190, "label_cap": 198, "labels_in_use": 99},
          {"sim_min": 2, "label_size": 210, "label_cap": 198, "labels_in_use": 210},   # over cap: all on screen
          {"sim_min": 3, "label_size": None, "label_cap": None, "labels_in_use": None}]
    assert cs.holds_breaks(ok) == []
    bad = [{"sim_min": 4, "label_size": 250, "label_cap": 198, "labels_in_use": 99},
           {"sim_min": 5, "label_size": 50, "label_cap": 198, "labels_in_use": 60}]
    assert [(b["sim_min"], b["why"]) for b in cs.holds_breaks(bad)] == [
        (4, ["size over max(cap, in use)"]), (5, ["in use over size"])]
