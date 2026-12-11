"""numpy's OpenBLAS gets a few threads, set before numpy loads, so it doesn't reserve 32 MB per logical CPU.

The census (scripts/kokoro_mem_probe.py) found 20 private blocks of 32 MB in the live server, about 1 MB ever touched:
OpenBLAS's per-thread buffers, one per logical CPU, made the moment numpy loads. command_bridge/__init__.py sets
OPENBLAS_NUM_THREADS with setdefault before anything can import numpy. Each case runs in a fresh interpreter, since
OpenBLAS reads the variable once, when numpy first loads.
"""
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROBE = """
import json, os, sys
sys.path.insert(0, {root!r}); sys.path.insert(0, {scripts!r})
{before}
import command_bridge
numpy_first = 'numpy' in sys.modules
import numpy
import kokoro_mem_probe as k
print(json.dumps({{"env": os.environ.get("OPENBLAS_NUM_THREADS"), "numpy_first": numpy_first,
                   "blocks": k.census()["rw32_blocks"], "cap": command_bridge.BLAS_THREADS}}))
"""


def _run(before="", env=None):
    code = PROBE.format(root=str(ROOT), scripts=str(ROOT / "scripts"), before=before)
    e = {k: v for k, v in os.environ.items() if k != "OPENBLAS_NUM_THREADS"}
    e.update(env or {})
    return json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=e,
                                     check=True).stdout)


def test_the_package_caps_openblas_before_numpy_loads():
    r = _run()
    assert r["env"] == r["cap"] and not r["numpy_first"], "importing the package must not load numpy first"
    if os.name == "nt":
        assert r["blocks"] <= int(r["cap"]), f"{r['blocks']} buffers of 32 MB for a cap of {r['cap']}"


def test_an_explicit_setting_still_wins():
    import command_bridge
    explicit = "3"
    assert explicit != command_bridge.BLAS_THREADS, "a value equal to the cap can't tell setdefault from an overwrite"
    assert _run(env={"OPENBLAS_NUM_THREADS": explicit})["env"] == explicit


def test_numpy_loaded_before_the_package_is_too_late_and_this_test_says_so():
    """What the cap prevents, shown: numpy first, OpenBLAS already has one buffer per CPU (Windows)."""
    r = _run(before="import numpy")
    assert r["numpy_first"]
    if os.name == "nt" and (os.cpu_count() or 1) > int(r["cap"]):
        assert r["blocks"] > int(r["cap"])


def test_the_bench_compares_each_count_to_the_default():
    import importlib.util
    spec = importlib.util.spec_from_file_location("bench", ROOT / "scripts" / "blas_paths_bench.py")
    assert spec is not None and spec.loader is not None
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)
    base = {"median_ms": {"rms": 0.02, "vision_dhash_1080p": 10.0}}
    assert bench.slower_pct(base, {"median_ms": {"rms": 0.021, "vision_dhash_1080p": 13.0}}) == \
        {"rms": 5.0, "vision_dhash_1080p": 30.0}
    r = bench.run_count("1", 3)                                   # a tiny real run: the child works end to end
    assert r.get("env") == "1" and set(r["median_ms"]) == {"rms", "resample_48k_16k", "voiceprint_cosine",
                                                             "vision_dhash_1080p"}


def test_the_cap_comes_before_every_import_in_the_package():
    src = (ROOT / "command_bridge" / "__init__.py").read_text(encoding="utf-8")
    code = [ln for ln in src.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    body = [ln for ln in code if not ln.startswith('"""')]
    first_import = next(i for i, ln in enumerate(body) if ln.startswith(("import ", "from ")))
    assert body[first_import] == "import os as _os"
    setdefault = next(i for i, ln in enumerate(body) if "setdefault(\"OPENBLAS_NUM_THREADS\"" in ln)
    assert all(not ln.startswith(("import ", "from ")) for ln in body[first_import + 1:setdefault])
