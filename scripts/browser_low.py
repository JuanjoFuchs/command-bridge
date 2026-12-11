"""The scripts' door to command_bridge/browser_low.py: every Chromium a script launches stays below normal, its GPU
process included. Loaded by path, not imported as a package, so a script run by the system python (which has psutil and
playwright but not command_bridge installed) reaches the same one implementation. Use it as `browser_low.launch(p, ...)`
where a script said `p.chromium.launch(...)`.

    python scripts/browser_low.py      # the real check: launch, open a page, force a late raise, read every priority
"""
import importlib.util
import pathlib
import sys

_path = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "browser_low.py"
_spec = importlib.util.spec_from_file_location("_cb_browser_low", _path)
assert _spec is not None and _spec.loader is not None
_impl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_impl)

launch, launch_async, keep_low, watch_gpu = _impl.launch, _impl.launch_async, _impl.keep_low, _impl.watch_gpu
lower_browser, priorities, LOW, KEEP_S = _impl.lower_browser, _impl.priorities, _impl.LOW, _impl.KEEP_S


def main() -> int:
    """The real check (as TNI's): launch as every script does, open a page, report each browser process's priority;
    then, as a late raise would, set the GPU process above normal and read again after one and a half of keep_low's
    looks. Exit 1 if no GPU process was found, or any process sits above below normal either time."""
    import json
    import os
    import time

    import psutil
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = launch(p)
        b.new_page().goto("about:blank")
        procs = priorities()
        gpu = next((r["pid"] for r in procs if r["type"] == "gpu-process"), None)
        if gpu is not None:
            psutil.Process(gpu).nice(psutil.ABOVE_NORMAL_PRIORITY_CLASS if os.name == "nt" else -1)
        time.sleep(1.5 * KEEP_S)
        later = priorities()
        b.close()
    low = lambda rs: bool(rs) and all(r["nice"] == LOW for r in rs)  # noqa: E731
    ok = gpu is not None and low(procs) and low(later)
    print(json.dumps({"ok": ok, "low": LOW, "procs": procs, "after_a_late_raise": later}, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
