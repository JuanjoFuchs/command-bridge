"""scripts/layerrate.py: what draws, layer by layer, while the canvas is open, so a flicker names its layer.

Its own arithmetic is held here: which layer a frame's address is, each second's counts as the difference from the
second before, and the run's totals. The browser run itself is the script's (a server and a page of its own).
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import layerrate  # noqa: E402


def test_each_frame_is_named_by_its_layer():
    assert layerrate.layer_of("http://127.0.0.1:8811/live/magnus/tasks/index.html?session=main") == "live frame"
    assert layerrate.layer_of("http://127.0.0.1:8811/tni/?token=probe") == "colony"
    assert layerrate.layer_of("http://127.0.0.1:8811/canvas?token=probe") == "canvas"
    assert layerrate.layer_of("http://127.0.0.1:8811/ui?token=probe") == "ui"
    assert layerrate.layer_of("http://127.0.0.1:8811/?token=probe") == "shell"
    assert layerrate.layer_of("about:blank") == "about:blank"


def test_a_second_is_the_difference_from_the_one_before_and_a_new_layer_counts_from_nothing():
    prev = {"canvas": {"raf": 10, "mutations": 40, "docs": 1}}
    cur = {"canvas": {"raf": 14, "mutations": 80, "docs": 1}, "live frame": {"raf": 3, "mutations": 76, "docs": 1}}
    step = layerrate.step_of(prev, cur, ["http://h/live/magnus/tasks/index.html"])
    assert step == {"canvas": {"raf": 4, "mutations": 40, "docs": 1},
                    "live frame": {"raf": 3, "mutations": 76, "docs": 1},
                    "loads": ["live frame"]}


def test_the_totals_add_every_second_and_keep_every_load_in_order():
    per_s = [{"canvas": {"raf": 4, "mutations": 40, "docs": 1}, "repo view": {"draws": 0, "fleet_frames": 1}, "loads": []},
             {"canvas": {"raf": 0, "mutations": 0, "docs": 1}, "repo view": {"draws": 2, "fleet_frames": 1},
              "loads": ["live frame", "canvas"]}]
    assert layerrate.totals_of(per_s) == {"canvas": {"raf": 4, "mutations": 40},
                                          "repo view": {"draws": 2, "fleet_frames": 2},
                                          "loads": ["live frame", "canvas"]}
