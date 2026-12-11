"""The agents' tree column folds on the real page: the click, what it hides, what it remembers, and the handle staying
reachable over an open agent canvas.

JJ: "I would like um to be able to collapse the agent card's sidebar." mizar: the
handle sat inside #stage's stacking context, under an open canvas's iframe, so no click reached it. The pure widths
are tests/test_tree_fold.py; scripts/foldprobe.py takes the shots. This serves command_bridge/web statically and opens
`?mock=fleet` (no server, no model) in a headless browser at low priority.
"""
import functools
import http.server
import pathlib
import threading

import pytest

from command_bridge import browser_low
from tests.no_chromium import no_chromium

WEB = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web"

STATE = """() => {
  const b = document.body, btn = document.getElementById('treefold'), r = btn.getBoundingClientRect();
  const cards = [...document.querySelectorAll('#orbs .laneorb')];
  const at = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  let stored = null; try { stored = localStorage.getItem('command-bridge.tree.folded'); } catch (_) {}
  const shownCards = cards.filter((c) => getComputedStyle(c).display !== 'none');
  const dots = shownCards.map((c) => { const q = c.getBoundingClientRect();
    return { lane: c.dataset.lane, order: +(c.style.order || 0), x: q.left + q.width / 2, y: q.top + q.height / 2,
             w: Math.round(q.width), h: Math.round(q.height) }; });
  return { dots, rail: b.classList.contains('wvrail'),
           strip: Math.round(parseFloat(b.style.getPropertyValue('--wv-left')) || 0),
           glassLeft: window.__voiceTunnel.glassNow().left, folded: b.classList.contains('wvfold'),
           shown: cards.filter((c) => getComputedStyle(c).display !== 'none').length, cards: cards.length,
           expanded: btn.getAttribute('aria-expanded'), onTop: at === btn || btn.contains(at), stored };
}"""


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 — the base class's own parameter name
        pass


@pytest.fixture
def page():
    pw = pytest.importorskip("playwright.sync_api")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(WEB)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pw.sync_playwright() as p:
            try:
                browser = browser_low.launch(p)
            except Exception as exc:  # noqa: BLE001
                no_chromium(exc)
            pg = browser.new_page(viewport={"width": 1600, "height": 1000})
            pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/index.html?mock=fleet")

            def ready():
                pg.wait_for_function("() => document.body.classList.contains('wvtree') && "
                                     "document.querySelectorAll('#orbs .laneorb').length > 0", timeout=30000)
                pg.wait_for_timeout(600)
            pg.evaluate("() => { try { localStorage.removeItem('command-bridge.tree.folded'); } catch (_) {} }")
            pg.reload()
            ready()
            pg.ready = ready
            yield pg
            browser.close()
    finally:
        srv.shutdown()


def _click(pg):
    pg.click("#treefold", timeout=3000)
    pg.wait_for_timeout(500)
    return pg.evaluate(STATE)


def _is_rail_of_dots(s):
    """Every lane a dot (17 px at most), one per lane, down the 36 px rail in the tree's reading order."""
    dots = s["dots"]
    assert s["rail"] and len(dots) == s["cards"] > 0, s
    assert len({d["lane"] for d in dots}) == len(dots), ("one dot per lane", dots)
    assert all(d["w"] <= 17 and d["h"] <= 17 and 0 < d["x"] < s["strip"] for d in dots), ("dots on the rail", dots)
    # from the top, just under the handle (40 px bar + 44 px padding + a dot), not centred down the rail
    assert min(d["y"] for d in dots) < 120, ("the dots start at the top of the rail", dots)
    by_order = sorted(dots, key=lambda d: d["order"])
    assert [d["lane"] for d in by_order] == [d["lane"] for d in sorted(dots, key=lambda d: d["y"])], \
        ("top to bottom in the tree's reading order", dots)


def test_the_fold_turns_the_cards_into_a_rail_of_dots_gives_back_the_width_and_is_remembered(page):
    """JJ, after asking for the fold: "the thin row of agent color dots like we did for mobile, but it will be
    vertical here." Mutation: hide the cards again when folded and this goes red."""
    s = page.evaluate(STATE)
    assert s["strip"] == 226 and s["shown"] == s["cards"] > 0 and s["expanded"] == "true" and not s["rail"], s
    s = _click(page)
    assert s["folded"] and s["strip"] == 36 and s["glassLeft"] == 36, s
    assert s["expanded"] == "false" and s["stored"] == "1", s
    _is_rail_of_dots(s)
    page.reload()
    page.ready()
    s = page.evaluate(STATE)
    assert s["folded"] and s["strip"] == 36, ("a reload keeps it folded", s)
    _is_rail_of_dots(s)
    s = _click(page)
    assert not s["folded"] and not s["rail"] and s["strip"] == 226 and s["shown"] == s["cards"], s
    assert s["stored"] == "0" and all(d["w"] > 100 for d in s["dots"]), ("the cards are back as cards", s)


RING = """() => {
  const live = [...document.querySelectorAll('#orbs .laneorb.live')];
  if (live.length !== 1) return { live: live.length };
  const el = live[0], b = getComputedStyle(el, '::before'), q = el.getBoundingClientRect();
  const probe = document.createElement('i');
  probe.style.color = getComputedStyle(el).getPropertyValue('--lane-c');
  document.body.appendChild(probe);
  const lane = getComputedStyle(probe).color;
  probe.remove();
  return { live: 1, lane: el.dataset.lane, content: b.content, style: b.borderTopStyle, width: b.borderTopWidth,
           color: b.borderTopColor, laneColor: lane, radius: b.borderTopLeftRadius,
           ringW: parseFloat(b.width), dotW: q.width };
}"""


def test_folded_the_live_agent_dot_carries_its_ring(page):
    """mizar R14 on 5d3b7ef (vela): folded, the live agent's ring on the rail was pinned by nothing.
    The rail shares the phone's ring rule (`.laneorb.live::before`, inset -6px, 2px in the lane's colour). Mutation:
    take `body.fleet.wvrail` out of that rule's selector and this goes red."""
    s = _click(page)
    assert s["folded"] and s["rail"], s
    r = page.evaluate(RING)
    assert r["live"] == 1, ("the mock has one live lane", r)
    assert r["content"] not in ("none", "normal", ""), ("the ring is drawn", r)
    assert r["style"] == "solid" and r["width"] == "2px" and r["radius"] == "50%", ("a 2 px round ring", r)
    assert r["color"] == r["laneColor"], ("in the live lane's own colour", r)
    assert r["ringW"] > r["dotW"], ("around the dot, not inside it", r)


def test_the_handle_works_over_an_open_agent_canvas(page):
    """mizar. Mutation: put #treefold back inside #stage and this goes red (the iframe wins the click)."""
    page.evaluate("() => document.body.classList.add('canvasopen')")
    page.wait_for_timeout(400)
    assert page.evaluate(STATE)["onTop"], "the handle is under the canvas"
    s = _click(page)
    assert s["folded"] and s["strip"] == 36 and s["onTop"], s
    s = _click(page)
    assert not s["folded"] and s["strip"] == 226, s
