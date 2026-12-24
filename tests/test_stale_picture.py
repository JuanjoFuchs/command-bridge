"""The canvas never shows him an outdated picture.

Two cases: an html frame shown again after the `_` picture it draws was overwritten in place, and a `canvas copy` whose
source changed after it was taken.

So a picture or video that is not a frame announces itself when it changes (a `file` event the page follows), a show of
a copy whose source has moved on copies it again first, and a show picks up a frame file written a moment before.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from command_bridge import browser_low, cli, config
from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas import watcher as wmod
from command_bridge.canvas.server import canvas_root
from tests.no_chromium import no_chromium
from tests.test_canvas_media import LANE as PAGE_LANE
from tests.test_canvas_media import base_url, lane_dir  # noqa: F401  (fixtures)
from tests.test_frame_expiry import LANE, Board, open_board

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _later(p: Path, s: float = 10.0) -> None:
    """Move a file's clock forward, so 'written after' never rests on a filesystem's mtime granularity."""
    t = p.stat().st_mtime + s
    os.utime(p, (t, t))


# ---- a picture that is not a frame tells the page it changed ------------------------------------------------------

@pytest.mark.parametrize("name, side", [
    ("_picture.png", True),       # a `_` picture: served, never a frame
    ("clip.mp4", True),            # a video: never a frame
    ("song.mp3", True),
    ("map.png", False),            # a picture without `_` is an image frame: its frame event says it
    ("_history.md", False),        # bookkeeping that nothing draws
    ("notes.md", False),
    (".x.png.tmp", False),
])
def test_which_files_are_sidecars(name, side):
    assert fs.sidecar(name) is side


@pytest.mark.parametrize("path, wakes", [
    ("magnus/_picture.png", True),
    ("magnus/clip.mp4", True),
    ("magnus/_runs/_x.png", False),    # deeper than a lane's top level: nothing a frame can name
    ("magnus/_history.md", False),
])
def test_a_changed_sidecar_wakes_a_scan(path, wakes):
    assert wmod.wakes("C:/canvas", "modified", f"C:/canvas/{path}") is wakes


def _watcher(tmp_path: Path, got: list) -> tuple[wmod.Watcher, Path]:
    lane = tmp_path / "magnus"
    lane.mkdir(parents=True)
    w = wmod.Watcher(fs.FolderStore(tmp_path), lambda *a: got.append(("frame",) + a), lambda *a: None,
                     on_sidecar=lambda *a: got.append(("file",) + a))
    return w, lane


def _settle(w: wmod.Watcher, t: float) -> float:
    w.scan(t)
    w.scan(t + wmod.SETTLE + 0.01)
    return t + 1.0


def test_an_overwritten_picture_is_announced_with_a_new_version(tmp_path):
    got: list = []
    w, lane = _watcher(tmp_path, got)
    (lane / "_picture.png").write_bytes(PNG)
    w.scan(0.0)                                          # the seed: what is there at start is not news
    assert got == []
    (lane / "_picture.png").write_bytes(PNG + b"new")
    t = _settle(w, 1.0)
    files = [g for g in got if g[0] == "file"]
    assert [g[1:3] for g in files] == [("magnus", "_picture.png")], got
    first = files[0][3]
    (lane / "_picture.png").write_bytes(PNG + b"newer!")
    _settle(w, t)
    files = [g for g in got if g[0] == "file"]
    assert len(files) == 2 and files[1][3] != first, got
    assert not [g for g in got if g[0] == "frame"], "a sidecar is never a frame"


def test_an_untouched_picture_is_not_announced_again(tmp_path):
    got: list = []
    w, lane = _watcher(tmp_path, got)
    w.scan(0.0)
    (lane / "clip.mp4").write_bytes(b"\x00" * 8)
    t = _settle(w, 1.0)
    _settle(w, t)
    assert [g[1:3] for g in got] == [("magnus", "clip.mp4")], got


@pytest.fixture()
def board(tmp_path, monkeypatch):
    with open_board(tmp_path, monkeypatch) as b:
        yield b


def test_the_server_sends_the_page_a_file_event(board: Board):
    canvas._on_sidecar(LANE, "_picture.png", "abc-41")
    assert ("file", {"lane": LANE, "name": "_picture.png", "v": "abc-41"}) in board.events()


def test_a_page_that_connects_later_is_sent_the_newest_version(board: Board, monkeypatch):
    monkeypatch.setattr(canvas.state(), "files", {})
    canvas._on_sidecar(LANE, "_picture.png", "abc-41")
    canvas._on_sidecar(LANE, "_picture.png", "abc-42")
    with canvas._lock:
        sent = canvas._file_versions(canvas.state())
    assert sent == [{"lane": LANE, "name": "_picture.png", "v": "abc-42"}]


def test_the_page_points_every_element_naming_the_file_at_the_new_version(base_url, lane_dir):  # noqa: F811
    pw = pytest.importorskip("playwright.sync_api")
    (lane_dir / "_picture.png").write_bytes(PNG)
    canvas.set_live(PAGE_LANE)
    code, body = canvas.apply("/frame", {"id": "picture", "kind": "html", "lane": PAGE_LANE,
                                         "content": '<img id="pic" src="_picture.png"><img id="other" src="x.png">'})
    assert code == 200, body
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        pg = b.new_page()
        pg.goto(base_url + "/canvas")
        pg.wait_for_selector('[data-frame="picture"] img', state="attached", timeout=20000)
        pg.wait_for_timeout(300)
        canvas._on_sidecar(PAGE_LANE, "_picture.png", "abc-41")
        pg.wait_for_function("""() => [...document.querySelectorAll('[data-frame="picture"] img')]
                                  .some(i => (i.getAttribute('src') || i.dataset.cbsrc || '').includes('v=abc-41'))""",
                             timeout=5000)
        srcs = pg.evaluate("""() => [...document.querySelectorAll('[data-frame="picture"] img')]
                                  .map(i => i.getAttribute('src') || i.dataset.cbsrc)""")
        # a frame drawing the same picture that lands afterwards takes the version too
        canvas.apply("/frame", {"id": "picture-2", "kind": "html", "lane": PAGE_LANE,
                                "content": '<img src="_picture.png">'})
        pg.wait_for_function("""() => [...document.querySelectorAll('[data-frame="picture-2"] img')]
                                  .some(i => (i.getAttribute('src') || i.dataset.cbsrc || '').includes('v=abc-41'))""",
                             timeout=5000)
        b.close()
    assert any(s.endswith("/_picture.png?v=abc-41") for s in srcs), srcs
    assert not any("x.png?v=" in s for s in srcs), srcs


# ---- a show picks up a frame file written a moment before ---------------------------------------------------------

def test_a_show_renders_a_frame_file_newer_than_the_screen_without_waiting_for_the_watcher(board: Board):
    p = board.put("plan.md", text="# old")
    board.scan()
    p.write_text("# new", encoding="utf-8")
    _later(p)
    assert canvas._is_frame(LANE, "plan", canvas.state())          # no scan in between
    assert canvas.state().lanes[LANE]["plan"]["content"] == "# new"


def test_a_show_of_an_unchanged_frame_renders_nothing(board: Board):
    board.put("plan.md", text="# same")
    board.scan()
    board.events()
    assert canvas._is_frame(LANE, "plan", canvas.state())
    assert not [e for e, _ in board.events() if e == "frame"]


# ---- a copy follows its source --------------------------------------------------------------------------------------

@pytest.fixture()
def lanes() -> tuple[Path, Path]:
    root = canvas_root(config.DEFAULT_SESSION)
    source, copier = root / "atlas", root / "magnus"
    source.mkdir(parents=True)
    (source / "chart.html").write_text('<h1>v1</h1><img src="_plot.png">', encoding="utf-8")
    (source / "_plot.png").write_bytes(PNG)
    return source, copier


def _copy(capsys, *extra: str) -> dict:
    assert cli.main(["canvas", "copy", "chart", "--from", "atlas", "--lane", "magnus", *extra]) == 0
    return json.loads(capsys.readouterr().out)


def test_a_copy_whose_worker_rewrote_it_is_copied_again_on_show(lanes, capsys):
    source, copier = lanes
    _copy(capsys)
    (source / "chart.html").write_text('<h1>v2</h1><img src="_plot.png">', encoding="utf-8")
    _later(source / "chart.html")
    got = cli._follow_source(config.DEFAULT_SESSION, "magnus", "chart")
    assert got == {"from": "atlas", "src": "chart.html"}
    assert "v2" in (copier / "chart.html").read_text(encoding="utf-8")


def test_a_copy_whose_worker_redrew_only_its_picture_is_copied_again(lanes, capsys):
    source, copier = lanes
    _copy(capsys)
    (source / "_plot.png").write_bytes(PNG + b"redrawn")
    _later(source / "_plot.png")
    assert cli._follow_source(config.DEFAULT_SESSION, "magnus", "chart")
    assert (copier / "_plot.png").read_bytes() == PNG + b"redrawn"


def test_a_copy_under_another_id_follows_too(lanes, capsys):
    source, copier = lanes
    _copy(capsys, "--as", "atlas-chart")
    (source / "chart.html").write_text("<h1>v2</h1>", encoding="utf-8")
    _later(source / "chart.html")
    assert cli._follow_source(config.DEFAULT_SESSION, "magnus", "atlas-chart")
    assert "v2" in (copier / "atlas-chart.html").read_text(encoding="utf-8")


def test_an_up_to_date_copy_is_left_alone(lanes, capsys):
    _copy(capsys)
    assert cli._follow_source(config.DEFAULT_SESSION, "magnus", "chart") is None


def test_the_leads_own_edit_to_its_copy_is_never_overwritten(lanes, capsys):
    source, copier = lanes
    _copy(capsys)
    (copier / "chart.html").write_text("<h1>the copier's</h1>", encoding="utf-8")
    _later(copier / "chart.html", 20.0)                  # newer than the source
    assert cli._follow_source(config.DEFAULT_SESSION, "magnus", "chart") is None
    assert "the copier's" in (copier / "chart.html").read_text(encoding="utf-8")


def test_the_leads_edit_is_replaced_once_the_worker_writes_again(lanes, capsys):
    source, copier = lanes
    _copy(capsys)
    (copier / "chart.html").write_text("<h1>the copier's</h1>", encoding="utf-8")
    _later(copier / "chart.html", 20.0)
    (source / "chart.html").write_text("<h1>v3</h1>", encoding="utf-8")
    _later(source / "chart.html", 40.0)
    assert cli._follow_source(config.DEFAULT_SESSION, "magnus", "chart")
    assert "v3" in (copier / "chart.html").read_text(encoding="utf-8")


def test_a_large_file_touched_with_the_same_bytes_is_not_behind(tmp_path):
    big = bytes(range(256)) * (3 * 4096)                 # 3 MB: past the first and last MB the check reads
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_bytes(big)
    b.write_bytes(big)
    _later(a)
    assert not cli._behind(a, b)
    a.write_bytes(big[:-1] + b"\x01")
    _later(a, 30.0)
    assert cli._behind(a, b)


def test_a_frame_that_was_never_copied_is_not_followed(lanes):
    _, copier = lanes
    copier.mkdir(parents=True, exist_ok=True)
    (copier / "chart.html").write_text("<h1>mine</h1>", encoding="utf-8")
    assert cli._follow_source(config.DEFAULT_SESSION, "magnus", "chart") is None
