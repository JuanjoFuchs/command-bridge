"""scripts/live_frame.py: a new live frame scaffolds from the template, its own tests pass as scaffolded, and deploy puts
only what runs into the lane, with its source.json, then trusts and refreshes it. Light: tmp folders, CB stood in by
a fake for deploy. The two `shot` tests at the end launch a browser (below normal, through browser_low) on file:// pages
only, no server.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import live_frame  # noqa: E402


def test_new_scaffolds_the_template_named(tmp_path):
    dest = tmp_path / "shop-stats"
    written = live_frame.new("shop-stats", dest)
    assert set(written) >= {"live.json", "action.py", "index.html", "test_frame.py", "source.example.json"}
    for f in written:
        assert "__NAME__" not in (dest / f).read_text(encoding="utf-8"), f
    assert "shop-stats" in (dest / "index.html").read_text(encoding="utf-8")


def test_shot_data_with_a_closing_script_tag_stays_inside_the_harness_script():
    """A frame that shows code (the code map) carries "</script>" in its data; inlined raw it ended the harness's script,
    the page never got its data, and the shot measured the loading text (found on the live code map)."""
    data = {"state": {"rows": [{"text": "</script><b>x</b>"}]}}
    inlined = live_frame.inline_json(data)
    assert "</script" not in inlined.lower()
    assert json.loads(inlined) == data


def test_the_harness_reaches_the_frame_only_by_postmessage():
    """The frame is a file:// page, its own origin to Chromium: a listener added on its contentWindow is blocked, the load
    handler threw before posting cb-live-data, and every shot timed out (vela, on main). Errors come up as messages."""
    assert "contentWindow.addEventListener" not in live_frame.HARNESS
    assert "cb-live-error" in live_frame.HARNESS
    assert "cb-live-error" in (REPO / "scripts" / "live_template" / "index.html").read_text(encoding="utf-8")


def test_new_never_writes_over_a_frame(tmp_path):
    dest = tmp_path / "f"
    live_frame.new("f", dest)
    with pytest.raises(SystemExit):
        live_frame.new("f", dest)


def test_a_scaffolded_frame_passes_its_own_tests(tmp_path):
    dest = tmp_path / "fresh"
    live_frame.new("fresh", dest)
    r = subprocess.run([sys.executable, "-m", "pytest", str(dest / "test_frame.py"), "-q", "-p", "no:cacheprovider"],
                       capture_output=True, text=True, cwd=str(dest))
    assert r.returncode == 0, r.stdout[-2000:]
    assert " passed" in r.stdout


def _fake_cb(monkeypatch, trust_ok=True):
    calls = []

    def run(args, **kw):
        calls.append(args[1:3])
        if args[1:3] == ["live", "trust"]:
            out = {"trusted": trust_ok, "digest": "d"} if trust_ok else {"trusted": False, "code": "bad_argv"}
        else:
            out = {"ok": True, "version": 1, "changed": True}
        return subprocess.CompletedProcess(args, 0, json.dumps(out), "")
    monkeypatch.setattr(live_frame.subprocess, "run", run)
    return calls


def test_deploy_copies_what_runs_writes_source_then_trusts_and_refreshes(tmp_path, monkeypatch):
    src = tmp_path / "board"
    live_frame.new("board", src)
    (src / "helper.py").write_text("X = 1\n", encoding="utf-8")         # a module the action imports
    source = tmp_path / "source.json"
    source.write_text('{"example": "x"}', encoding="utf-8")
    calls = _fake_cb(monkeypatch)
    out = live_frame.deploy(src, "lane-a", source, "main", lanes_dir=tmp_path / "canvas")
    folder = tmp_path / "canvas" / "lane-a" / "board.live"
    assert sorted(p.name for p in folder.iterdir()) == ["action.py", "helper.py", "index.html", "live.json", "source.json"]
    assert calls == [["live", "trust"], ["live", "act"]]
    assert out["refresh"]["ok"] is True and out["trust"]["trusted"] is True


def test_deploy_refuses_a_broken_source_before_trusting_anything(tmp_path, monkeypatch):
    src = tmp_path / "board"
    live_frame.new("board", src)
    bad = tmp_path / "source.json"
    bad.write_text("{not json", encoding="utf-8")
    calls = _fake_cb(monkeypatch)
    with pytest.raises(ValueError):
        live_frame.deploy(src, "lane-a", bad, "main", lanes_dir=tmp_path / "canvas")
    assert calls == []
    assert not (tmp_path / "canvas").exists(), "a refused deploy leaves no half-made .live folder"


def test_deploy_lands_in_cbs_session_dir_not_the_scripts_checkout(tmp_path, monkeypatch):
    """CB reads COMMAND_BRIDGE_DIR (else its home); a deploy from a worktree must land where `live trust` looks."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path / "cbdir"))
    src = tmp_path / "board"
    live_frame.new("board", src)
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    _fake_cb(monkeypatch)
    out = live_frame.deploy(src, "lane-a", source, "main")
    assert Path(out["folder"]) == tmp_path / "cbdir" / "main.canvas" / "lane-a" / "board.live"
    assert (tmp_path / "cbdir" / "main.canvas" / "lane-a" / "board.live" / "action.py").is_file()


def test_an_untrusted_frame_is_not_refreshed(tmp_path, monkeypatch):
    src = tmp_path / "board"
    live_frame.new("board", src)
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    calls = _fake_cb(monkeypatch, trust_ok=False)
    out = live_frame.deploy(src, "lane-a", source, "main", lanes_dir=tmp_path / "canvas")
    assert calls == [["live", "trust"]] and out["refresh"]["ok"] is None


# --- shot, run for real: a browser on file:// pages, no server ------------------------------------------

def _shoot(tmp_path, src) -> dict:
    pytest.importorskip("playwright.sync_api")
    from tests.no_chromium import no_chromium
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"state": {"title": "fresh", "rows": [{"name": "row one"}, {"name": "row two"}]}}),
                       encoding="utf-8")
    try:
        return live_frame.shot(src, fixture, tmp_path / "out", 900, 600)
    except Exception as e:  # noqa: BLE001 -- no_chromium skips only Playwright's own launch error
        no_chromium(e)


def test_shot_draws_a_freshly_scaffolded_frame(tmp_path):
    """The command proven by running it: a frame straight from `new`, shot on a fixture, reports its size, draws the
    rows at readable sizes, and has no script errors."""
    src = tmp_path / "fresh"
    live_frame.new("fresh", src)
    out = _shoot(tmp_path, src)
    assert out["sized"] and out["sized"]["height"] > 0, out
    assert out["errors"] == [], out
    assert out["text_elements"] >= 3 and out["smallest_text_px"] >= 14, out   # the title and both rows
    assert Path(out["png"]).stat().st_size > 1000


def test_shot_waits_for_a_page_that_draws_late(tmp_path):
    """A real frame can draw after its data lands (art to decode, a layout pass): the shot waits for the size the page
    reports, rather than measuring and shooting whatever is there when the harness loads."""
    src = tmp_path / "slow"
    live_frame.new("slow", src)
    page = src / "index.html"
    page.write_text(page.read_text(encoding="utf-8").replace("if (state) draw();", "if (state) setTimeout(draw, 700);"),
                    encoding="utf-8")
    out = _shoot(tmp_path, src)
    assert out["sized"] and out["text_elements"] >= 3, out


def test_shot_reports_the_page_s_own_script_errors(tmp_path):
    src = tmp_path / "broken"
    live_frame.new("broken", src)
    page = src / "index.html"
    # thrown at the end of the page's script, after its listeners are in, so the page still draws and reports its size
    page.write_text(page.read_text(encoding="utf-8").replace(
        "</script>", "throw new Error(\"the page broke\");\n</script>"), encoding="utf-8")
    out = _shoot(tmp_path, src)
    assert any("the page broke" in e for e in out["errors"]), out
    assert out["sized"], out
