"""Layout acceptance — is the bottom of the transcript actually on screen?

**Why this exists as its own harness.** `e2e.py` proves the pipeline carries audio and `uitest.py`
proves a real microphone reaches it. Neither looks at geometry, and geometry is where this page
has failed twice on a real phone in ways every green test missed:

    "your responses are not rendering properly on the UI. Usually the last one is cut off"
    "the bottom of the screen is usually not visible and I cannot scroll down to see it"

Both are measurable, and the measurement is two claims that must hold at EVERY viewport:

    1. the page does not overflow the viewport   body.scrollHeight <= innerHeight
    2. the last transcript row is inside it      row.bottom      <= innerHeight

Claim 2 without claim 1 is the exact failure mode reported: the content exists and is simply
below the fold, with `overflow:hidden` on the body and no scroll container anywhere to reach it.
Checking only "did the row render" would have passed throughout.

The viewport list is the point. A phone is not one size — Android Chrome's URL bar shows and
hides as you scroll, and the difference (915 vs 732 CSS px on a Pixel 7) is larger than most
desktop breakpoints. The bug only appeared in the shorter of the two, which is why it survived
being looked at on a laptop.

    <repo>/venv/Scripts/python scripts/layout.py            # exits non-zero on the first failure
    <repo>/venv/Scripts/python scripts/layout.py --shots DIR # also write a PNG per viewport
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

import browser_low

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# COMMAND BRIDGE'S SCRATCH PORTS ARE 8810-8819. 8794 sat inside Tokens Not Included's test ports (8788-8799), so a layout
# run could collide with a TNI suite running beside it; a port outside the range is refused.
SCRATCH_PORTS = range(8810, 8820)
PORT = 8810
TOKEN = "layout-check"

VIEWPORTS = [
    # label,                              w,    h
    ("pixel 7 portrait, url bar hidden", 412, 915),
    ("pixel 7 portrait, url bar shown",  412, 732),   # where the bug actually lived
    ("small phone portrait",             360, 640),
    ("pixel 7 landscape",                915, 412),
    # A phone held sideways whose landscape width is UNDER 760, so it stays on the stacked phone
    # layout at a short height — the case where the meeting canvas was crushed by an open transcript
    # (JJ: "test and fix ... a horizontal view"). 915x412 above is >= 760 and reflows to
    # the desktop split, so it never exercised the short-and-narrow budget.
    ("small phone landscape",            740, 360),
    ("desktop",                         1280, 900),
]

# The Android app's page: how the app loads it (`native`, its version and the path it came by), at the phone widths
# its header has to fit. 390x844 is where the version line was found covered by the tabs.
APP_QUERY = "&native=1&app=0.9.3&path=home"
IDLE_MS = 5000   # how long an app case watches an idle page for the bar re-placing itself
IDLE_PLACES_MAX = 2   # a settled bar re-places at most this often in IDLE_MS (a stray resize, the font landing)

# THE ANDROID WEBVIEW'S FONT (--font roboto). This machine's headless Chromium draws the bar in its system font, which
# is wider than Roboto, so a header that fits on his phone can overflow here and the other way round. The font is a
# test fixture (tests/fixtures/fonts/roboto, OFL, see its SOURCE.md), routed to the test page only, and forced on
# every frame; every family becomes Roboto, the monospace version line included, which is near the app, not equal.
FONT_FILE = os.path.join(ROOT, "tests", "fixtures", "fonts", "roboto", "Roboto-wdth-wght.ttf")
FONT_URL = "/__layout_font/roboto.ttf"
FONT_FORCE = ("(() => { const add = () => { const s = document.createElement('style');"
              " s.textContent = \"@font-face{font-family:'LayoutRoboto';src:url('" + FONT_URL + "') format('truetype');"
              "font-weight:100 900;font-stretch:75% 100%} *{font-family:'LayoutRoboto' !important}\";"
              " (document.head || document.documentElement).appendChild(s); };"
              " if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', add); else add(); })();")
FONT_LOADED = "() => !!document.fonts && document.fonts.status === 'loaded' && document.fonts.check('12px LayoutRoboto')"
APP_VIEWPORTS = [
    ("app, small phone",   360, 780),
    ("app, 390 phone",     390, 844),
    ("app, pixel 7",       412, 915),
]

# THE TRANSCRIPT FIXTURE IS SERVED AS THE PAGE'S OWN `/history`. It used to be appended to #log by
# POPULATE, 700 ms after load. But the page rebuilds #log from `/history` on every socket connect
# (`loadHistory` removes every .row first), so whenever the connect and fetch landed after POPULATE
# the fixture was wiped, and MEASURE read `rows[-1]` of nothing: the 740x360 crash of 2026-11-10
# ("Cannot read properties of undefined (reading 'getBoundingClientRect')"). Served this way, the
# page's own `addRow` draws the rows (the real two-column grid), a later rebuild redraws the same
# rows, and `main` waits for them instead of for a fixed delay.
_SAID = [
    ("you", "what is the status of the deploy right now"),
    ("agent", "That is running clean. 225 tests, no failures, and the tunnel is up."),
]


def _history_row(i: int) -> dict:
    """Row `i` in the shape the server's `/history` sends and `loadHistory` reads."""
    who, text = _SAID[i % 2]
    wall = f"2026-01-01T00:00:{i:02d}"
    if who == "you":
        return {"key": f"t:{i}", "from": "you", "id": i, "text": text, "lane": None,
                "addressed": True, "wall": wall}
    return {"key": f"c:fixture-{i}", "from": "agent", "text": text, "lane": None, "wall": wall}


FIXTURE_HISTORY = [_history_row(i) for i in range(12)]


# THE DEVICE PICKERS COME FROM THE PAGE'S OWN DECISION. POPULATE used to unhide a picker by hand, but
# the page's `refreshDevices("attach")` (enumerateDevices, applySink, applyPills) re-hides it from the
# real devices whenever it finishes, and headless Chromium has none. On a fresh browser's cold media
# stack it finished after POPULATE, so the first case of every run reported no picker (2026-11-12).
# Now `enumerateDevices` is answered with this fixture and `pillsView` decides, the same answer on
# every re-run. `grouped`: two headsets whose halves share a groupId, so the one combined pill shows.
# `split`: devices with no groupId, so the separate pickers show; a phone (under 480px) gets one
# output, because it cannot route audio per page and so has no output picker.
def device_fixture(layout_name: str, width: int) -> list:
    def dev(kind, did, label, group=""):
        return {"kind": kind, "deviceId": did, "groupId": group, "label": label}
    if layout_name == "grouped":
        return [dev("audioinput", "hs-in", "Headset (WH-1000XM4)", "g-hs"),
                dev("audioinput", "card-in", "Microphone Array (Realtek(R) Audio)", "g-card"),
                dev("audiooutput", "hs-out", "Headset (WH-1000XM4)", "g-hs"),
                dev("audiooutput", "card-out", "Speakers (Realtek(R) Audio)", "g-card")]
    outs = [dev("audiooutput", "hp-out", "Headphones (Realtek(R) Audio)")]
    if width >= 480:
        outs.append(dev("audiooutput", "spk-out", "Speakers (Realtek(R) Audio)"))
    return [dev("audioinput", "hs-mic", "Headset Microphone (Realtek(R) Audio)"),
            dev("audioinput", "array-mic", "Microphone Array (Realtek(R) Audio)")] + outs


# What `main` waits for before measuring: the picker the fixture should make the page show.
PICKER_SHOWN = {"grouped": "() => !document.getElementById('devpick').hidden",
                "split": "() => !document.getElementById('micpick').hidden"}

POPULATE = """([layout, laneCount, sharing]) => {
  const log = document.getElementById('log');
  // THE LANE STRIP, when the fixture asks for it (spec 012). It is `hidden` below two agent lanes,
  // so a run that never registers a second agent measures the page exactly as it was before the
  // feature existed — true, and not what that case is for. Driven through the page's own message
  // handler rather than by writing chips, so what gets measured is what the painter produces.
  if (laneCount >= 2) {
    const names = ['claude', 'codex', 'grok'].slice(0, laneCount);
    // `default_lane` is the live lane: the fixture's history rows carry no lane, so they fall on the
    // default lane, and the transcript shows only the live lane's rows (spec 026). Without this every
    // row was hidden in the lanes and meet cases and the newest-row check measured 0.
    window.__voiceTunnel.deliver({ type: 'ready', lanes: names, lane: names[0], default_lane: names[0],
      broadcast: 'everyone',
      // The WORST case on purpose: one lane holding a two-digit count and another mid-work, so the
      // row is measured at its widest and tallest rather than at rest.
      waiting: { [names[names.length - 1]]: 12 },
      lane_states: { [names[1]]: 'synthesizing' } });
  }
  document.getElementById('mute').setAttribute('aria-checked', 'false');
  // TWO LAYOUTS, AND EXACTLY ONE OF THEM IS EVER ON SCREEN: `grouped` (one pill for one physical
  // device) and `split` (the wider fallback). Neither is set here any more: the page shows the
  // pickers itself from `device_fixture`, which `main` hands it as `enumerateDevices`, and its own
  // `applyPills` also grants the wider two-pill cluster. `pillsShown` still catches a case that
  // measured no picker at all.
  // The transcript rows are not built here: they are FIXTURE_HISTORY, drawn by the page from /history.
  // THE MEETING LAYOUT (spec 016), when the fixture asks for it: `body.sharing` on a wide screen
  // reflows to the canvas-left / lanes-over-transcript-right grid. Set directly here (a lane count of
  // >= 2 is required, so the lane stack — not the solo orb — is what lands in the right column). The
  // SSE that normally toggles this is stubbed in this harness, so the class is ours to own.
  // In the FLEET HOME (spec 021) the page sets `sharing` itself for any lane count, so removing it
  // measured a state the page never renders. Only a page outside the fleet has the class removed.
  if (sharing) document.body.classList.add('sharing');
  else if (!document.body.classList.contains('fleet')) document.body.classList.remove('sharing');
  log.scrollTop = log.scrollHeight;
}"""

MEASURE = """() => {
  const R = (id) => {
    const el = document.getElementById(id);
    if (!el) return null;
    const b = el.getBoundingClientRect();
    return { x: Math.round(b.x), y: Math.round(b.y), w: Math.round(b.width),
             h: Math.round(b.height), top: Math.round(b.top), right: Math.round(b.right),
             bottom: Math.round(b.bottom), hidden: el.hidden,
             disp: getComputedStyle(el).display };
  };
  const log = document.getElementById('log');
  const rows = log.querySelectorAll('.row');
  // No rows is a FINDING (`problems()` reports it), never a TypeError that ends the whole sweep.
  const last = rows.length ? rows[rows.length - 1].getBoundingClientRect() : null;
  const lb = log.getBoundingClientRect();
  // THE TAP AREA, NOT THE DRAWN BOX (JJ: "make the spot you can tap bigger without
  // changing how they look"). Down a vertical line through the control's centre, how many px a tap lands on
  // it: the browser's own hit test, then the page's own rule for its row of dots (wvBandHit) where the hit is
  // the row itself. A control drawn 36px with a 44px tap area passes; a 36px one with none fails.
  const tapHeight = (el) => {
    if (!el) return 0;
    const b = el.getBoundingClientRect();
    if (!b.width || !b.height) return 0;
    const x = b.left + b.width / 2, cy = b.top + b.height / 2;
    const vt = window.__voiceTunnel || {};
    const band = document.body.classList.contains('wvband') && typeof vt.wvBandHit === 'function';
    let n = 0;
    for (let y = Math.floor(cy - 40); y <= Math.ceil(cy + 40); y++) {
      const hit = document.elementFromPoint(x, y);
      if (!hit) continue;
      let on = el.contains(hit);
      if (!on && band && hit.closest('#orbs') && !hit.closest('#orbs button')) on = vt.wvBandHit(x, y) === el;
      if (on) n++;
    }
    return n;
  };
  const ub = { height: tapHeight(document.getElementById('mute')) };
  // Zero when a pill is not rendered, which is the honest reading rather than a missing
  // measurement — `problems()` skips the touch check at 0 instead of failing it, and
  // `pillsShown` is what stops "skipped everything" from reading as "passed everything".
  // THE TAP AREA, as for the mute switch above (vela): on the 40 px desktop bar a picker is drawn
  // 36 px inside a 44 px box (a transparent border), so its drawn height is not what a finger gets.
  const pill = (wrap, sel) => document.getElementById(wrap).hidden
    ? 0 : tapHeight(document.getElementById(sel));
  const wraps = ['devpick', 'micpick', 'spkpick'];
  return {
    innerWidth: window.innerWidth,
    innerHeight: window.innerHeight,
    bodyScrollHeight: document.body.scrollHeight,
    bodyScrollWidth: document.body.scrollWidth,
    logBottom: Math.round(lb.bottom),
    logHeight: Math.round(lb.height),
    rowCount: rows.length,
    lastRowBottom: last ? Math.round(last.bottom) : null,
    logScrollsToEnd: Math.abs(log.scrollHeight - log.scrollTop - log.clientHeight) < 2,
    devTouchHeight: pill('devpick', 'dev'),
    micTouchHeight: pill('micpick', 'mic'),
    spkTouchHeight: pill('spkpick', 'spk'),
    muteTouchHeight: Math.round(ub.height),
    pillsShown: wraps.filter((id) => !document.getElementById(id).hidden).length,
    // THE MEETING GEOMETRY (spec 016 KD6): is the canvas the big left region, and are the lanes in
    // the right column ABOVE the transcript? Boxes for #sharecanvas, #orbs and #log, checked in
    // `problems()` only when `sharing` is on.
    sharing: document.body.classList.contains('sharing'),
    // THE FLEET HOME (spec 021): the objective graph is the default wide multi-agent view, so the
    // canvas is on-demand (hidden) rather than the centre. Checked in `problems()` with precedence
    // over the spec-016 meeting asserts, which now only describe the phone/canvas-open cases.
    fleet: document.body.classList.contains('fleet'),
    // THE APP'S VERSION LINE (spec 033 FR8): every place it is shown (#appver, or any [data-appver]), and whether
    // all of it is on screen. Cut means its text overflows its own box, or its box runs past an ancestor that
    // clips (the title cell is overflow:hidden). On a 390 px phone the tabs left the title a sliver.
    appVer: [...document.querySelectorAll('#appver, [data-appver]')].map((v) => {
      const r = v.getBoundingClientRect();
      if (v.hidden || !r.width || getComputedStyle(v).display === 'none') return { shown: false };
      let cut = v.scrollWidth > v.clientWidth + 1;
      for (let a = v.parentElement; a && a !== document.body; a = a.parentElement) {
        if (getComputedStyle(a).overflow === 'visible') continue;
        const b = a.getBoundingClientRect();
        if (r.left < b.left - 1 || r.right > b.right + 1) cut = true;
      }
      return { shown: true, cut, text: v.textContent, w: Math.round(r.width) };
    }),
    // THE TOP BAR'S CONTROLS NEVER LIE ON EACH OTHER: the power button, the session pill, the tabs, each control in
    // #controls and the version line, by their drawn boxes. On a 360 px app the tabs spilled over the power button and
    // the version; a clip check alone passed it, since nothing was clipped, only covered.
    headOverlaps: (() => {
      const h = document.getElementById('head'); if (!h) return [];
      const ctl = document.getElementById('controls');
      const parts = ['power', 'sesspick', 'repolayout', 'appver', 'appverline'].map((id) => document.getElementById(id))
        .concat(ctl && ctl.children ? [...ctl.children] : []).filter((e) => e && h.contains && h.contains(e) && !e.hidden);
      const boxes = parts.map((e) => ({ name: e.id || e.className || e.tagName, r: e.getBoundingClientRect(),
                                        shown: getComputedStyle(e).display !== 'none' }))
        .filter((b) => b.shown && b.r.width > 0 && b.r.height > 0);
      const out = [];
      for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
        const a = boxes[i].r, b = boxes[j].r;
        const w = Math.min(a.right, b.right) - Math.max(a.left, b.left), hh = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
        if (w > 1 && hh > 1) out.push([boxes[i].name, boxes[j].name, Math.round(w)]);
      }
      return out;
    })(),
    // The fleet graph is #fleetcanvas, which fills #stage; #orbs is only the cards' positioning layer.
    fleetBox: R('fleetcanvas'),
    // THE VIEW UNDER GLASS (JJ): the stage is the whole page, and the top bar, the transcript and the
    // tree's full-height strip are glass over it. Is each bar really over the view (the browser's own hit test at
    // its centre lands in it, not on the canvas), and is the strip glass and full height?
    headBox: R('head'),
    headOnTop: (() => { const h = document.getElementById('head'); if (!h) return false;
      const b = h.getBoundingClientRect(); const hit = document.elementFromPoint(b.left + 8, b.top + b.height / 2);
      return !!hit && h.contains(hit); })(),
    logOnTop: (() => { if (log.hidden) return null; const b = log.getBoundingClientRect(); if (!b.width) return null;
      const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
      return !!hit && log.contains(hit); })(),
    strip: (() => { const st = document.getElementById('stage'); if (!st) return null;
      const s = getComputedStyle(st, '::before'); if (s.content === 'none' || !s.content) return null;
      return { w: Math.round(parseFloat(s.width) || 0), top: Math.round(parseFloat(s.top) || 0),
               h: Math.round(parseFloat(s.height) || 0), fill: s.backgroundColor || '' }; })(),
    rowsHidden: Array.from(rows).filter((r) => r.classList.contains('offscope')).length,
    canvasBox: R('sharecanvas'),
    orbsBox: R('orbs'),
    logBoxR: R('log'),
    // 🔴 THE PER-AGENT CONTROL MOVED FROM THE CHIP STRIP TO THE ORB ROW (spec 014 FR4), so this
    // measures `#orbs` where it used to measure `#lanes`.
    //
    // ⚠ The REQUIREMENT is unchanged and so is every assertion below — at two or more agents there
    // must be a visible, tappable control per lane, one row where the viewport allows, 44px
    // minimum. What changed is which element carries it, because he asked for the badges to become
    // orbs. The strip is hidden whenever the row is shown, so leaving this pointed at `#lanes`
    // would have reported a clean sweep against nothing on screen — the exact vacuity the
    // `wantLanes` guard exists to catch, and it did catch it: 10 red the moment the row shipped.
    laneStripShown: !document.getElementById('orbs').hidden,
    laneChips: document.querySelectorAll('#orbs button').length,
    // Every card's tap area, the smallest reported: the dots on a phone are drawn 8-17px.
    laneTouchHeight: (() => {
      const hs = Array.from(document.querySelectorAll('#orbs button')).map(tapHeight).filter((h) => h > 0);
      return hs.length ? Math.min(...hs) : 0;
    })(),
    // Does the row stay ONE row? Wrapping is allowed and costs height; reporting it means a
    // silent second line shows up as a number rather than as a mystery inside the overflow check.
    laneRows: (() => {
      const tops = new Set(Array.from(document.querySelectorAll('#orbs button'))
                                .map((b) => Math.round(b.getBoundingClientRect().top)));
      return tops.size;
    })(),
  };
}"""


def fill_alpha(css) -> float | None:
    """The alpha of a computed background colour (`rgba(...)`, `rgb(...)`, `color(srgb ... / a)`), or None when it is
    not a colour this can read."""
    import re
    s = str(css or "").strip().lower()
    m = re.match(r"^(rgba?|color)\((.*)\)$", s)
    if not m:
        return None
    body = m.group(2)
    if "/" in body:
        a = body.split("/", 1)[1].strip()
    else:
        parts = [p for p in re.split(r"[\s,]+", body) if p]
        a = parts[3] if m.group(1) == "rgba" and len(parts) >= 4 else "1"
    try:
        return float(a[:-1]) / 100 if a.endswith("%") else float(a)
    except ValueError:
        return None


def problems(m: dict) -> list:
    out = []
    # +1 absorbs sub-pixel rounding; anything real is tens of pixels.
    if m["bodyScrollHeight"] > m["innerHeight"] + 1:
        out.append(f"page overflows the viewport by {m['bodyScrollHeight'] - m['innerHeight']}px "
                   f"— with overflow:hidden there is no way to scroll to what is below")
    if m["logBottom"] > m["innerHeight"] + 1:
        out.append(f"transcript bottom {m['logBottom']} is below the fold ({m['innerHeight']})")
    # THE TRANSCRIPT FIXTURE HAS TO BE THERE, or every row check below measured nothing (the same
    # vacuity guard as `pillsShown`). Its absence is what crashed the 740x360 case on 2026-11-10.
    if m.get("rowCount") != len(FIXTURE_HISTORY):
        out.append(f"the transcript holds {m.get('rowCount')} rows, not the fixture's "
                   f"{len(FIXTURE_HISTORY)} — the fixture measured nothing")
    elif m["lastRowBottom"] > m["innerHeight"] + 1:
        out.append(f"the newest row ends at {m['lastRowBottom']}, off screen")
    # A page that overflows sideways has the same defect as one that overflows down: with
    # `overflow:hidden` on the body there is no scroll container to reach the clipped edge. The
    # meeting layout's two columns are the case most likely to spill horizontally.
    if m["bodyScrollWidth"] > m["innerWidth"] + 1:
        out.append(f"page overflows horizontally by {m['bodyScrollWidth'] - m['innerWidth']}px")
    if not m["logScrollsToEnd"]:
        out.append("the transcript cannot scroll to its own end")
    # THE APP'S VERSION LINE (spec 033 FR8): in the app it is shown somewhere, and wherever
    # it is shown all of it is on screen. A version cut to "v0.9." tells him nothing about which build he is on.
    for a, b, w in m.get("headOverlaps") or []:
        out.append(f"top bar: {a} and {b} lie on each other ({w} px)")
    if m.get("app") and isinstance(m.get("placeHeadIdle"), int) and m["placeHeadIdle"] > IDLE_PLACES_MAX:
        out.append(f"the top bar re-placed itself {m['placeHeadIdle']} times in {IDLE_MS // 1000} s on an idle page "
                   f"(a resize loop)")
    if m.get("app"):
        shown = [v for v in m.get("appVer") or [] if v.get("shown")]
        if not shown:
            out.append("the app's version line is shown nowhere")
        for v in shown:
            if v.get("cut"):
                out.append(f"the app's version line \"{v.get('text')}\" is cut off ({v.get('w')} px shown)")
    # The verbose toggle was retired (2026-09-02) — it is the only mode now — so the "mute and
    # verbose share a row" assertion went with it. The mute switch is still the one that has to stay
    # a real touch target.
    if m["muteTouchHeight"] < 44:
        out.append(f"mute switch is {m['muteTouchHeight']}px tall, under the 44px touch minimum")
    # THE ASSERTION THAT WAS MISSING. A pill measured at 0 is skipped below, which is right when it
    # is genuinely not rendered — but it also means an unhidden-nothing fixture would sail through
    # every touch check by measuring none of them.
    if not m["pillsShown"]:
        out.append("no device picker is on screen at all — the fixture measured nothing")
    # THE SAME GUARD, FOR THE LANE STRIP. A case that asked for lanes and measured a hidden row
    # would pass every geometry check below by measuring a page the feature is not on — which is
    # the shape of "18 of 18 clean" against a selector that no longer exists.
    if m.get("wantLanes") and not m["laneStripShown"]:
        out.append("the lane strip was asked for and is not on screen — the fixture measured "
                   "nothing")
    # Outside the fleet the strip is hidden below two lanes (spec 012). THE FLEET HOME shows a card for
    # every agent, one included ("one agent too — the orb is retired", 2026-09-29), so there it is the
    # card that has to be there.
    if m.get("fleet"):
        if not m["laneStripShown"] or m["laneChips"] < 1:
            out.append("fleet: no agent card is on screen")
    elif not m.get("wantLanes") and m["laneStripShown"]:
        out.append("the lane strip is on screen with fewer than two agent lanes")
    if m["laneStripShown"] and m["laneTouchHeight"] < 44:
        out.append(f"lane chips are {m['laneTouchHeight']}px tall, under the 44px touch minimum — "
                   f"the same standard the device pickers are held to, and a control he has to "
                   f"aim at is worse than one costing a few pixels")
    # 0 means "not rendered in this layout", which is correct — see POPULATE. Only a pill that IS
    # on screen has to be tappable.
    for name, key in (("device picker", "devTouchHeight"),
                      ("microphone picker", "micTouchHeight"),
                      ("speaker picker", "spkTouchHeight")):
        if m[key] and m[key] < 44:
            out.append(f"{name} is {m[key]}px tall, under the 44px touch minimum")

    # -------------------------------------------------------- the meeting layout (spec 016, KD6)
    # `layout.py` set NO sharing case until this spec, so the whole meeting geometry shipped with
    # zero coverage. When the fixture turns `body.sharing` on (a wide viewport, >= 2 lanes), assert
    # the four claims of the redesign: the canvas is the big LEFT region, the lanes are in the RIGHT
    # column, the lanes sit ABOVE the transcript, and the transcript is in the right column too.
    if m.get("fleet") and m.get("sharing"):
        # THE FLEET HOME (spec 021 FR1/FR4/FR6): the objective fleet graph is the MAIN area, the
        # transcript is full-height on the right, and the canvas is NOT on screen by default (it is
        # on-demand — opened only on a click to an agent with a pointable frame). The agent cards
        # render over the fleet canvas; #orbs is only their positioning layer, so the graph measured
        # here is #fleetcanvas, which fills #stage.
        #
        # TWO ARRANGEMENTS, by the same media query as the page's CSS: side by side at >= 760px or in
        # landscape down to 560px (graph left, transcript a narrow full-height column right), and
        # stacked on a phone in portrait (graph full width, the transcript a capped panel below it that
        # the header toggle folds).
        c, g, lg = m["canvasBox"], m.get("fleetBox"), m["logBoxR"]
        landscape = m["innerWidth"] > m["innerHeight"]
        side_by_side = m["innerWidth"] >= 760 or (landscape and m["innerWidth"] >= 560)
        if c and c.get("disp") != "none" and c.get("w", 0) > 10:
            out.append("fleet: the canvas is on screen by default — it must be on-demand (FR6)")
        log_shown = lg and lg.get("disp") != "none" and not lg["hidden"]
        # THE VIEW UNDER GLASS (JJ): the graph is the WHOLE page, with no page
        # background showing beside or under it (the "white margins": 11 to 27 px right, 13 to 57 px under), and the
        # top bar and the transcript are glass over it, so they are measured on top of it rather than beside it.
        if not g or g.get("disp") == "none":
            out.append("fleet: the fleet graph is not on screen")
        else:
            gaps = {"left": g["x"], "top": g["top"], "right": m["innerWidth"] - g["right"],
                    "bottom": m["innerHeight"] - g["bottom"]}
            bare = {k: v for k, v in gaps.items() if v > 1}
            if bare:
                out.append(f"fleet: page background shows round the view {bare} px — it must fill the page")
            if not m.get("headOnTop"):
                out.append("fleet: the top bar is not over the view")
            hb = m.get("headBox")
            if side_by_side and hb and hb["h"] > 41:
                out.append(f"fleet: the top bar is {hb['h']}px tall — 40 px on a desktop")
        if side_by_side:
            if not log_shown:
                out.append("fleet: the transcript is not on screen")
            else:
                if lg["right"] < m["innerWidth"] - 1 or lg["x"] < m["innerWidth"] * 0.5:
                    out.append("fleet: the transcript is not a column on the right")
                if lg["h"] < m["innerHeight"] * 0.6:
                    out.append(f"fleet: the transcript is only {lg['h']}px tall of {m['innerHeight']} "
                               f"— not full height (FR4)")
                if m.get("logOnTop") is False:
                    out.append("fleet: the transcript is not over the view")
            st = m.get("strip")
            if not st or st["w"] < 100:
                out.append(f"fleet: no glass strip behind the agent cards ({st})")
            else:
                hb = m.get("headBox") or {"bottom": 0}
                if abs(st["top"] - hb["bottom"]) > 1 or st["top"] + st["h"] < m["innerHeight"] - 1:
                    out.append(f"fleet: the cards' glass strip is not full height under the top bar ({st})")
                # GLASS IS A TRANSLUCENT FILL, not a backdrop blur: the blur was taken off the page because it re-rendered
                # the view under it on every change (tests/test_no_backdrop_blur.py holds that). The strip is glass when
                # its fill is partly see-through, neither opaque nor missing.
                a = fill_alpha(st.get("fill"))
                if a is None or not 0 < a < 1:
                    out.append(f"fleet: the cards' strip is not glass (fill {st.get('fill')!r}, not a translucent colour)")
        elif log_shown and lg["bottom"] < m["innerHeight"] - 1:
            out.append("fleet/phone: the transcript panel is not at the bottom of the screen")
    elif m.get("sharing"):
        c, o, lg = m["canvasBox"], m["orbsBox"], m["logBoxR"]
        # WHICH LAYOUT is on screen, not merely which width (JJ). The desktop side-by-side
        # meeting layout runs at >= 760px OR in landscape down to 560px — a phone held sideways is wide
        # and short, so it takes the split (canvas left, lanes+transcript right), not the stacked column.
        # The stacked ("phone") layout is therefore only portrait-narrow (or a tiny sub-560 viewport).
        landscape = m["innerWidth"] > m["innerHeight"]
        side_by_side = m["innerWidth"] >= 760 or (landscape and m["innerWidth"] >= 560)
        phone = not side_by_side
        if not c or c["disp"] == "none" or c["w"] < 10:
            out.append("meeting: the canvas is not on screen")
        elif phone:
            # PHONE MEETING (2026-09-15). In portrait the canvas is STACKED under the lane cards, not
            # a left column. The bug this guards was the iframe collapsing to a sliver at the bottom
            # under a full-height transcript, because sharing turned it on with no grid row. Assert the
            # canvas spans the width and gets a real slice of the height — it is the flexible 1fr row;
            # the transcript legitimately takes up to 38dvh when open, so the floor is well under the
            # 0.6 the desktop column asserts — and that the lane CARDS render as the grid ABOVE it (not
            # the voice discs, JJ) with the transcript below.
            if c["w"] < m["innerWidth"] * 0.9:
                out.append(f"meeting/phone: the canvas is only {c['w']}px wide of {m['innerWidth']} "
                           f"— it should span the width")
            # Floor at 0.2, not the desktop 0.6: with the transcript open the canvas legitimately sits
            # near 0.31 on a small phone (it is the flexible row under a 38dvh transcript, and folds to
            # full height on a tap). The sliver bug drove it to ~0.05-0.10, so 0.2 separates the two
            # with margin rather than tracking the legit value one point away.
            if c["h"] < m["innerHeight"] * 0.2:
                out.append(f"meeting/phone: the canvas is only {c['h']}px tall of {m['innerHeight']} "
                           f"— it collapsed under the transcript")
            if o and not o["hidden"]:
                if o["bottom"] > c["top"] + 2:
                    out.append("meeting/phone: the lane cards are not above the canvas")
                if o["disp"] != "grid":
                    out.append(f"meeting/phone: the lanes render as '{o['disp']}', not the card grid "
                               f"— the phone is still showing the voice discs")
            else:
                out.append("meeting/phone: the lane cards are not on screen")
            if lg and lg.get("disp") != "none" and not lg["hidden"] and lg["top"] < c["bottom"] - 2:
                out.append("meeting/phone: the transcript is not below the canvas")
        else:
            # DESKTOP MEETING: the canvas is the big LEFT region, lanes + transcript in the RIGHT column.
            if c["w"] < m["innerWidth"] * 0.55:
                out.append(f"meeting: the canvas is only {c['w']}px wide of {m['innerWidth']} "
                           f"— not the majority of the width")
            if c["h"] < m["innerHeight"] * 0.6:
                out.append(f"meeting: the canvas is only {c['h']}px tall of {m['innerHeight']} "
                           f"— not the full content height")
            edge = c["right"] - 2
            if o and not o["hidden"]:
                if o["x"] < edge:
                    out.append("meeting: the lane stack is not in the right column "
                               "(it overlaps the canvas)")
                if o["bottom"] > lg["top"] + 2:
                    out.append("meeting: the lane stack is not above the transcript")
            else:
                out.append("meeting: the lane stack is not on screen")
            if lg["x"] < edge:
                out.append("meeting: the transcript is not in the right column")
    return out


def _wait_for_health(server, limit_s: float = 90.0) -> None:
    """Until our server answers /health (no auth), or it exits, or `limit_s` passes."""
    import urllib.request
    deadline = time.time() + limit_s
    while time.time() < deadline:
        if server.poll() is not None:
            raise SystemExit(f"the server exited before it was healthy (code {server.returncode})")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
                if json.loads(r.read().decode() or "{}").get("ok"):
                    return
        except Exception:
            pass
        time.sleep(0.3)
    raise SystemExit(f"the server was not healthy within {limit_s:.0f}s")


def main() -> int:
    global PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", default=None, help="directory to write one PNG per viewport")
    ap.add_argument("--only", choices=["app"], default=None,
                    help="run only these cases: `app` is the Android app's page at phone widths (a quick check of the "
                         "header; the full sweep still runs before a deploy)")
    ap.add_argument("--font", choices=["roboto"], default=None,
                    help="draw the page in the Android WebView's font (a test fixture), so phone-width cases measure "
                         "what the app shows")
    ap.add_argument("--port", type=int, default=PORT,
                    help=f"the scratch server's port, one of Command Bridge's scratch ports "
                         f"{SCRATCH_PORTS.start}-{SCRATCH_PORTS.stop - 1} (default {PORT}); check it is free first")
    args = ap.parse_args()
    if args.port not in SCRATCH_PORTS:
        print(json.dumps({"error": f"port {args.port} is not a Command Bridge scratch port",
                          "code": "port_outside_scratch",
                          "remedy": f"pass --port in {SCRATCH_PORTS.start}-{SCRATCH_PORTS.stop - 1}; other ranges "
                                    f"belong to other suites (TNI tests use 8788-8799)"}))
        return 2
    PORT = args.port
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)

    try:
        from pagesplit import ui_frame
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(json.dumps({"error": "playwright is not installed",
                          "remedy": f"{ROOT}/venv/Scripts/python -m pip install playwright "
                                    f"&& {ROOT}/venv/Scripts/python -m playwright install chromium"}))
        return 2

    # A scratch session dir, so a check never appends to a real turn log — AND a scratch HOME, so the
    # shared canvas file (`~/.command-bridge-canvas.json`) cannot leak a drawn frame in and silently
    # flip `body.sharing` on. The base cases must measure the base layout; the sharing case sets the
    # class itself (see STUB_SSE / POPULATE).
    iso_home = tempfile.mkdtemp(prefix="command-bridge-layout-home-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=tempfile.mkdtemp(prefix="command-bridge-layout-"),
               USERPROFILE=iso_home, HOME=iso_home, HOMEPATH=iso_home)
    server = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "bin", "command-bridge-run.py"), "serve",
         "--session", "layout", "--port", str(PORT), "--token", TOKEN],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
    )
    failures = []
    try:
        # UNTIL /health ANSWERS, not a fixed 6 s: model loading under load (other agents' runs, a GPU warm-up)
        # outran the sleep and the first viewport met a page with no server (vela).
        _wait_for_health(server)
        with sync_playwright() as p:
            browser = browser_low.launch(p)
            # EVERY VIEWPORT IN BOTH LAYOUTS. The grouped pill is what the page normally renders;
            # the split pair is the fallback and the wider of the two. Measuring only one of them
            # is how the two-picker row came to fit while the cluster check it broke went unrun.
            # AND EVERY ONE OF THEM TWICE: once as a single-agent session, which is the page as it
            # has always been, and once with THREE lanes so the strip is actually on screen. A
            # sweep that only ran the first would report the whole feature green while measuring a
            # row that is `hidden` — which is a harness passing against something that is not
            # there, the quietest failure this repo knows.
            cases = [(lay, n, False, lab, w, h)
                     for lay in ("grouped", "split")
                     for n in (0, 3)
                     for lab, w, h in VIEWPORTS]
            # THE MEETING LAYOUT (spec 016, + phone 2026-09-15). `body.sharing` needs the lane stack
            # (>= 2 lanes), and now reflows at EVERY width: the desktop right-column layout at >= 760px
            # and the stacked phone layout below it (cards on top, canvas, transcript folded under). So
            # the sharing case runs ALL viewports with three lanes — `problems()` branches the geometry
            # assertions on width. This geometry shipped with zero coverage until KD6; the phone half
            # was still uncovered until the cards came down to the phone.
            cases += [("grouped", 3, True, lab, w, h)
                      for lab, w, h in VIEWPORTS]
            # THE ANDROID APP (spec 033): the page as the app loads it, with its version and path, on the fleet home
            # at phone widths. Its version line was covered by the tabs at 390 px.
            runs = [(*c, False) for c in cases] + [("grouped", 3, False, lab, w, h, True) for lab, w, h in APP_VIEWPORTS]
            if args.only == "app":
                runs = [r for r in runs if r[-1]]
            for layout, lane_count, sharing, label, w, h, app in runs:
                top = browser.new_page(viewport={"width": w, "height": h})
                # The /events SSE toggles `body.sharing` from the canvas; stub it so THIS harness owns
                # the class deterministically (base cases off, the sharing case on) rather than
                # racing a canvas the server happens to hold. The page's render path is unchanged —
                # only the source of the class is — exactly as lanestrip.py stubs the WebSocket.
                top.add_init_script(
                    "window.EventSource = function () { this.addEventListener = function () {};"
                    "  this.close = function () {}; };")
                # The devices the page enumerates, in every frame (see device_fixture).
                top.add_init_script(
                    "(() => { const D = " + json.dumps(device_fixture(layout, w)) + ";"
                    "  if (navigator.mediaDevices) navigator.mediaDevices.enumerateDevices ="
                    "    async () => D.map((d) => Object.assign({}, d)); })();")
                # The transcript fixture is the page's /history (see FIXTURE_HISTORY), so the page's
                # own rebuild on connect draws it instead of wiping it.
                if args.font:
                    top.route("**" + FONT_URL, lambda route: route.fulfill(
                        status=200, content_type="font/ttf", body=open(FONT_FILE, "rb").read()))
                    top.add_init_script(FONT_FORCE)
                top.route("**/history*", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"rows": FIXTURE_HISTORY})))
                top.goto(f"http://127.0.0.1:{PORT}/?token={TOKEN}" + (APP_QUERY if app else ""), wait_until="load")
                # Spec 023: the layout is the UI frame's, which fills the shell's viewport exactly, so
                # its measurements are the page's.
                page = ui_frame(top)
                # Wait for the page to have drawn the fixture, not for a fixed delay: the old 700 ms
                # lost the race to the connect on a slow load. Times out (and the case fails loudly)
                # if the history never lands.
                page.wait_for_function("(n) => document.querySelectorAll('#log .row').length === n",
                                       arg=len(FIXTURE_HISTORY), timeout=15000)
                # And for the page to have enumerated the fixture devices and shown their picker.
                page.wait_for_function(PICKER_SHOWN[layout], timeout=15000)
                if args.font:   # measured in the font asked for, or not at all
                    page.wait_for_function(FONT_LOADED, timeout=15000)
                page.evaluate(POPULATE, [layout, lane_count, sharing])
                # The fixture's `ready` rebuilds the transcript from /history with the new lanes; wait
                # until the rows are back and on the live lane, not for a fixed delay.
                page.wait_for_function(
                    "(n) => { const r = document.querySelectorAll('#log .row');"
                    " return r.length === n && ![...r].some((x) => x.classList.contains('offscope')); }",
                    arg=len(FIXTURE_HISTORY), timeout=15000)
                page.wait_for_timeout(400)
                m = page.evaluate(MEASURE)
                m["wantLanes"] = lane_count >= 2
                m["app"] = app
                if app:   # the bar settles: placeHead calls on an idle page over IDLE_MS (a resize loop keeps counting)
                    c0 = page.evaluate("() => window.__cbPlaceHeadCalls || 0")
                    page.wait_for_timeout(IDLE_MS)
                    m["placeHeadIdle"] = page.evaluate("() => window.__cbPlaceHeadCalls || 0") - c0
                found = problems(m)

                mode = "app  " if app else "meet " if sharing else ("lanes" if lane_count >= 2 else "solo ")
                tag = f"{layout:8} {mode}"
                print(f"{'PASS' if not found else 'FAIL'}  {tag} {label} ({w}x{h})")
                print(f"      {json.dumps(m)}")
                for f in found:
                    print(f"      -> {f}")
                    failures.append(f"{tag} {label}: {f}")

                if args.shots:
                    name = f"layout-{'meet-' if sharing else ''}{layout}-{w}x{h}.png"
                    top.screenshot(path=os.path.join(args.shots, name))
                top.close()
            browser.close()
    finally:
        server.terminate()

    print()
    print("ALL PASS" if not failures else f"{len(failures)} FAILURES")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
