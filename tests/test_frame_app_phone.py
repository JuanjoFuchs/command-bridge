"""A board `frame ship` built reads on his phone, and the shot tool draws it and measures it as it is.

A board shipped from a spec and drawn at desktop and phone sizes showed three faults: it had no phone layout, so five columns in a phone's width drew their text one letter a line;
`live_frame.py shot` wrapped the data as {state: ...}, the hand-built frames' shape, so a generated page never drew; and
the shot's own measure called that phone page clean (`cut_off: []`). The board now has a
phone rule (one column at a time, the column names as tabs); the shot hands a generated frame its board as it is; and
it reports text squeezed a letter or two a line as `too_narrow`.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from command_bridge import frame_app_template, framegen

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import live_frame  # noqa: E402

SPEC = {
    "name": "team-kanban",
    "data": {"from": ["tasks-cli", "list"], "every": "10m", "items": "tasks"},
    "layout": {"kind": "board", "columns": "state", "rows": "owner",
               "column_order": ["todo", "doing", "show", "waiting", "blocked"]},
    "card": {"task": "text", "owner": "lane", "asked": "age"},
}
STATES = SPEC["layout"]["column_order"]


def _items() -> list[dict]:
    """Made-up asks: four agents, each with a long ask in every column."""
    return [{"key": f"{o}-{s}", "owner": o, "state": s, "asked": "2026-12-01 10:00",
             "task": f"A long enough ask for {o} in {s}, so a squeezed column wraps it a letter a line"}
            for o in ("ankaa", "biham", "caph", "diphda") for s in STATES]


def _app(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "team-kanban.live"
    src.mkdir()
    for name, text in framegen.files(SPEC).items():
        (src / name).write_text(text, encoding="utf-8")
    board = frame_app_template.shape(SPEC, _items(), None, time.time())
    fixture = tmp_path / "board.json"
    fixture.write_text(json.dumps(board), encoding="utf-8")
    return src, fixture


def test_a_generated_frame_is_handed_its_board_as_it_is(tmp_path):
    src, fixture = _app(tmp_path)
    board = json.loads(fixture.read_text(encoding="utf-8"))
    assert live_frame.harness_data(src, board) == board


def test_a_template_frame_still_gets_its_state_wrapped(tmp_path):
    src = tmp_path / "fresh"
    live_frame.new("fresh", src)
    assert live_frame.harness_data(src, {"rows": []}) == {"state": {"rows": []}}
    assert live_frame.harness_data(src, {"state": {"rows": []}}) == {"state": {"rows": []}}


def _shoot(tmp_path: Path, src: Path, fixture: Path, w: int, h: int, name: str) -> dict:
    pytest.importorskip("playwright.sync_api")
    from tests.no_chromium import no_chromium
    try:
        return live_frame.shot(src, fixture, tmp_path / name, w, h)
    except Exception as e:  # noqa: BLE001 -- no_chromium skips only Playwright's own launch error
        no_chromium(e)
        raise


def test_the_board_reads_on_a_phone_and_on_a_laptop(tmp_path):
    src, fixture = _app(tmp_path)
    desk = _shoot(tmp_path, src, fixture, 1380, 860, "desk")
    phone = _shoot(tmp_path, src, fixture, 390, 844, "phone")
    assert desk["errors"] == [] and phone["errors"] == [], (desk, phone)
    assert desk["too_narrow"] == [] and desk["sized"]["width"] >= 1000, desk
    assert phone["too_narrow"] == [], phone
    assert phone["sized"]["width"] <= 390, phone            # drawn at the phone's width, so it lands near full size
    assert phone["sized"]["height"] < 4000, phone           # one column of four agents, not five squeezed side by side
    assert phone["smallest_text_px"] >= 12, phone


def test_the_measure_catches_a_squeezed_column(tmp_path):
    """The phone layout turned off: the shot must say so, which `cut_off` alone never did."""
    src, fixture = _app(tmp_path)
    page = src / "index.html"
    text = page.read_text(encoding="utf-8")
    assert "if (!vp || !(vp.width > 0) || vp.width >= PHONE.maxWidth) return 0;" in text
    page.write_text(text.replace("if (!vp || !(vp.width > 0) || vp.width >= PHONE.maxWidth) return 0;", "return 0;"),
                    encoding="utf-8")
    phone = _shoot(tmp_path, src, fixture, 390, 844, "squeezed")
    assert phone["too_narrow"], phone
