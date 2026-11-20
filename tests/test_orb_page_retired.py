"""The fleet page is the only page, at any lane count (JJ, 2026-11-17 10:19:38, relayed by magnus).

*"it doesn't make sense for the old page to show at all. Even when just with just you, we should use the
the regular page."* His page had loaded with only magnus registered and shown "Tap to start" over the bare
canvas: `applyFleetHome` set `body.fleet` by lane count and ran only on the `ready` frame, so a page whose
ready frame carried zero lanes kept the old orb page when an agent joined later.

Page text only, no browser: the fleet class is in the markup, nothing outside a mock render can take it
away, and the single orb no longer exists to show.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")


def _render_mock_body() -> str:
    start = PAGE.index("function renderMock(")
    return PAGE[start:PAGE.index("\n  }\n", start)]


def test_the_page_is_the_fleet_from_its_first_paint():
    body = re.search(r"<body\b[^>]*>", PAGE)
    assert body, "no <body> tag"
    classes = re.search(r'class="([^"]*)"', body.group(0))
    assert classes and {"fleet", "sharing"} <= set(classes.group(1).split()), body.group(0)


def test_only_a_mock_render_can_take_the_fleet_away():
    # Every write of the `fleet` or `sharing` class outside renderMock is a way back to the old page.
    writes = list(re.finditer(r'classList\.(?:toggle|remove)\(\s*"(?:fleet|sharing)"', PAGE))
    mock = _render_mock_body()
    outside = [PAGE[m.start():m.start() + 60] for m in writes if PAGE[m.start():m.start() + 60] not in mock]
    assert not outside, outside


def test_no_lane_count_decides_the_layout():
    assert "applyFleetHome" not in PAGE


def test_the_single_orb_is_gone():
    for el in ('id="orbwrap"', 'id="orb"', 'id="orblabel"', 'id="orbtimer"'):
        assert el not in PAGE, el
    assert "$orbwrap" not in PAGE and "$orblabel" not in PAGE and "$orbtimer" not in PAGE


def test_no_harness_starts_the_session_through_the_orb():
    hits = []
    for p in (ROOT / "scripts").glob("*.py"):
        text = p.read_text(encoding="utf-8", errors="replace")
        if re.search(r"""click\(\s*["']#orb["']""", text) or "getElementById('orblabel')" in text:
            hits.append(p.name)
    assert not hits, hits
