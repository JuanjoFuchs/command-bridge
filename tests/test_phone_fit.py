"""scripts/phone_fit.py says before a frame is shown whether a say over it would be refused at a phone's size.

The real script and the real canvas page in a headless browser, on made-up frames. HEAVY: a browser run.
"""
import importlib.util
import os
import pathlib
import subprocess
import sys
import types

import pytest

from command_bridge import browser_low
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")

ROOT = pathlib.Path(__file__).resolve().parents[1]
BOX = "background:#fff;color:#111;font-size:18px"
FRAMES = {
    "good.html": f'<div style="width:340px;{BOX}"><p>Open the door, then walk in.</p></div>',
    "small.html": f'<div style="width:1600px;height:900px;{BOX}"><p style="font-size:12px">Drawn for a wide screen.</p></div>',
    "tall.html": f'<div style="width:340px;height:3200px;{BOX}">A long column.</div>',
    "faint.html": '<div style="width:340px;color:#111;font-size:18px">Its colour is set and its background is not.</div>',
}


def fit(*args):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "phone_fit.py"), *map(str, args)], capture_output=True,
                          text=True, timeout=150, env={**os.environ, "COMMAND_BRIDGE_DIR": "/nowhere"})


@pytest.fixture(scope="module")
def frames(tmp_path_factory):
    with pw.sync_playwright() as p:
        try:
            browser_low.launch(p).close()
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
    d = tmp_path_factory.mktemp("frames")
    for name, text in FRAMES.items():
        (d / name).write_text(text, encoding="utf-8")
    return d


def test_a_frame_that_reads_on_a_phone_passes_in_both_themes(frames):
    r = fit(frames / "good.html")
    assert r.returncode == 0, r.stdout + r.stderr
    rows = r.stdout.splitlines()
    assert [x.split(":")[0] for x in rows[:2]] == ["ok      good.html 360x740 light", "ok      good.html 360x740 dark"]
    assert "not measured" not in r.stdout and rows[-1] == "none would be refused"


def test_each_fault_is_refused_for_its_own_reason(frames):
    r = fit(frames / "small.html", frames / "tall.html", frames / "faint.html")
    assert r.returncode == 1, r.stdout + r.stderr
    said = {}
    for x in r.stdout.splitlines():
        if ".html 360x740" in x:
            at = tuple(x.split(":")[0].split()[-3::2])
        elif x.startswith("        ") and ": " in x:
            said.setdefault(at, x.split(":")[0].strip())
    assert said == {("small.html", "light"): "too_small", ("small.html", "dark"): "too_small",
                    ("tall.html", "light"): "too_tall", ("tall.html", "dark"): "too_tall",
                    ("faint.html", "dark"): "low_contrast"}, r.stdout


def test_the_size_is_the_canvass_and_a_wider_one_lets_the_wide_frame_through(frames):
    r = fit(frames / "small.html", "--view", "1700x1000")
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("args", [("nothing.html",), ("notes.pdf",), ("good.html", "--view", "phone")])
def test_what_is_not_a_frame_or_a_size_is_a_usage_error_never_a_pass(frames, args):
    (frames / "notes.pdf").write_bytes(b"x")
    r = fit(frames / args[0], *args[1:])
    assert r.returncode == 2 and "error" in r.stderr


@pytest.mark.parametrize("row", [None, {"id": "a"}], ids=["no row", "a row with no reading"])
def test_a_frame_the_page_never_measured_is_refused(monkeypatch, row):
    spec = importlib.util.spec_from_file_location("phone_fit", ROOT / "scripts" / "phone_fit.py")
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "MEASURE_S", 1.5)
    monkeypatch.setattr(script, "STEADY_S", 0.2)
    page = types.SimpleNamespace(status=lambda: {"lanes": {script.LANE: [row] if row else []}})
    assert script.judge(page, "a")["refusal"]["reason"] == "not_measured"
