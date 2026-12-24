"""The page checks that need a browser and a server of their own run with the suite, not only when somebody thinks of them.

scripts/typebox.py was red at every phone width and nobody saw it: no test started it. Each runs on an isolated server on
a scratch port, never the live one. Without a Chromium they are skipped and say so.
"""
import pathlib
import socket
import subprocess
import sys

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
ROOT = pathlib.Path(__file__).resolve().parents[1]
PORTS = range(8812, 8820)     # (the scripts' own scratch ports; their two defaults are left to a run by hand)


def _free_port() -> int:
    for port in PORTS:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    pytest.fail(f"every scratch port in {PORTS.start}-{PORTS.stop - 1} is in use")


@pytest.mark.parametrize("script,checks", [("typebox.py", 19), ("transcriptplace.py", 14)])
def test_the_page_check_passes(script, checks):
    with sync_api.sync_playwright() as p:
        if not pathlib.Path(p.chromium.executable_path).exists():
            pytest.skip("no chromium: run `playwright install chromium`")
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / script), "--port", str(_free_port())],
                          capture_output=True, text=True, encoding="utf-8", timeout=280, cwd=ROOT)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-2000:]
    assert done.stdout.count("PASS") - done.stdout.count("ALL PASS") == checks, "every check ran:\n" + done.stdout
