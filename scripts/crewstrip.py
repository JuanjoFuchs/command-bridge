"""The AGENT-STATE STRIP along the bottom of the fleet view (spec 052), in a real browser.

**Why this harness exists.** The strip is canvas pixels fed by a small amount of logic: which state a
lane is in (`crewState`), which order the rows go in (`crewOrder`) and how the once-a-second samples
become runs (`crewRuns`). None of it is visible to pytest or e2e, and a dashed run drawn solid, a row
in the wrong lane's colour or a sampling gap painted over all render without an error. So the PURE
functions are checked against hand-worked answers, then `?mock=crew` is rendered and the strip's own
pixels are read back and classified (solid / dashed / dotted, and in which colour).

**The negative control is the point (AC5).** The pixel classifier is also run against doctored pixel
rows (a dashed run drawn solid, dots drawn as dashes, the wrong colour) and must report each.

**Safe during a live session.** Like `repotree.py`, it serves `command_bridge/web/` over a plain
`http.server` on an ephemeral loopback port and never starts, touches or stops a `command-bridge`
server; it imports no part of the package. The end checks that the listener set on the tunnel's port
is unchanged and that no command-bridge child process was spawned.

Run: `python scripts/crewstrip.py [-v] [--shots DIR]`
"""
import functools
import http.server
import json
import os
import pathlib
import re
import socketserver
import sys
import threading

import browser_low

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "command_bridge", "web")
VERBOSE = "-v" in sys.argv
SHOTS = sys.argv[sys.argv.index("--shots") + 1] if "--shots" in sys.argv else None
_PORT = re.search(r"^DEFAULT_PORT\s*=\s*(\d+)",
                  pathlib.Path(ROOT, "command_bridge", "config.py").read_text(encoding="utf-8"), re.M)
assert _PORT, "config.py no longer defines DEFAULT_PORT"
DEFAULT_PORT = int(_PORT.group(1))

fails = []


def check(ok, label, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail and (VERBOSE or not ok) else ""))
    if not ok:
        fails.append(label)
    return ok


# ------------------------------------------------------------------ the static server + watch
# Duplicated from repotree.py on purpose: each harness that claims live-session safety proves it itself.


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 — the base class's own parameter name
        pass


def serve(root):
    httpd = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=root))
    port = httpd.server_address[1]
    assert port != DEFAULT_PORT, "the OS handed out the tunnel's port; refusing to bind it"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def listeners(port):
    import psutil
    return {c.pid or 0 for c in psutil.net_connections(kind="inet")
            if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port}


def tunnel_children():
    import psutil
    hits = {}
    for p in psutil.Process(os.getpid()).children(recursive=True):
        try:
            cmd = " ".join(p.cmdline() or []).lower()
        except Exception:
            continue
        if any(e in cmd for e in ("command-bridge-run.py", "-m command_bridge", "command_bridge.cli",
                                  "command-bridge.cmd")):
            hits[p.pid] = cmd
    return hits


# ------------------------------------------------------------------ AC1-AC3: the pure functions

PURE = """() => {
  const V = window.__voiceTunnel;
  const st = (row, on) => V.crewState(row, on);
  const states = {
    heldOffLane:      st({ status: 'idle', waitingRegular: 1, live: false }, true),
    heldOffLaneBusy:  st({ status: 'thinking', waitingRegular: 2, live: false }, true),
    heldLiveOn:       st({ status: 'speaking', waitingRegular: 1, live: true }, true),
    heldLiveOff:      st({ status: 'listening', waitingRegular: 1, live: true }, false),
    intentOnly:       st({ status: 'idle', waitingRegular: 0, waitingIntent: 2, live: false }, true),
    listening:        st({ status: 'listening', waitingRegular: 0, live: true }, true),
    idle:             st({ status: 'idle', waitingRegular: 0, live: false }, true),
    thinking:         st({ status: 'thinking', waitingRegular: 0, live: false }, true),
    speaking:         st({ status: 'speaking', waitingRegular: 0, live: true }, true),
    transcribing:     st({ status: 'transcribing', waitingRegular: 0, live: true }, true),
    synthesizing:     st({ status: 'synthesizing', waitingRegular: 0, live: false }, true),
  };
  const lanes = ['magnus', 'phoenix', 'kepler', 'atlas', 'sirius', 'vega', 'orion'];
  const order = {
    liaison: V.crewOrder(lanes, { magnus: ['kepler', 'sirius'], phoenix: ['atlas', 'vega'] }),
    none: V.crewOrder(lanes, {}),
  };
  const S = (t, s) => ({ t, s });
  const round = (rs) => rs.map((r) => [Math.round(r.t0 * 100) / 100, Math.round(r.t1 * 100) / 100, r.state]);
  const runs = {
    merge: round(V.crewRuns([S(100, { a: 'working' }), S(101, { a: 'working' }), S(102, { a: 'idle' }),
                             S(103, { a: 'idle' }), S(104, { a: 'idle' }), S(105, { a: 'waiting' })],
                            'a', 105.5, 600, 3)),
    clip: round(V.crewRuns([S(985, { a: 'working' }), S(988, { a: 'working' }), S(991, { a: 'idle' }),
                            S(994, { a: 'idle' }), S(997, { a: 'idle' })], 'a', 999, 10, 3)),
    gap: round(V.crewRuns([S(100, { a: 'working' }), S(110, { a: 'working' })], 'a', 110.5, 600, 3)),
    absent: round(V.crewRuns([S(100, { a: 'working' }), S(101, { b: 'idle' }), S(102, { a: 'working' })],
                             'a', 102.5, 600, 3)),
    empty: round(V.crewRuns([], 'a', 100, 600, 3)),
  };
  // The CARD state the strip samples. The agent-state file decides (TNI spec 002 FR11; the mapping is
  // pinned in tests/test_agent_state.py); the card only words it. One lane, 'x', not live unless
  // said; `work` is its `fleet_state` answer ('unavailable' when the file is missing or stale).
  const card = ({ work, watching = false, live = false, reported = '' }) =>
    V.laneOrbsView({ lanes: ['x', 'y'], live: live ? 'x' : 'y', waiting: {}, states: reported ? { x: reported } : {},
                     watching: watching ? ['x'] : [],
                     work: (n) => (n === 'x' ? work : undefined) }).rows[0].status;
  const cards = {
    workingNoWatch:   card({ work: 'working' }),
    workingBgWatch:   card({ work: 'working', watching: true }),             // phoenix: backgrounded watch
    idleNoWatch:      card({ work: 'idle' }),                                // deneb, polaris: never watch
    idleWatch:        card({ work: 'idle', watching: true }),                // kepler
    idleLive:         card({ work: 'idle', watching: true, live: true }),
    blocked:          card({ work: 'blocked' }),
    off:              card({ work: 'off' }),
    offStaleReport:   card({ work: 'off', reported: 'thinking' }),
    reportedSpeaking: card({ work: 'idle', reported: 'speaking' }),
    reportedThinking: card({ work: 'idle', reported: 'thinking' }),
    unknownNoWatch:   card({ work: 'unknown' }),
    unknownWatch:     card({ work: 'unknown', watching: true }),
    noAnswerNoWatch:  card({ work: undefined }),
    noAnswerWatch:    card({ work: undefined, watching: true }),
    unavailable:      card({ work: 'unavailable', reported: 'thinking' }),
    unavailableLive:  card({ work: 'unavailable', watching: true, live: true }),
  };
  const blockedWaits = V.crewState({ status: 'blocked', waitingRegular: 0, live: false }, true);
  const unknownDraws = V.crewState({ status: 'unavailable', waitingRegular: 0, live: false }, true);
  return { states, order, runs, cards, blockedWaits, unknownDraws };
}"""


def pure_checks(page):
    r = page.evaluate(PURE)
    s = r["states"]
    check(s["heldOffLane"] == "waiting", "AC1: held speech on a lane he is not on -> waiting", str(s))
    check(s["heldOffLaneBusy"] == "waiting", "AC1: waiting outranks working (a held clip is what he can act on)")
    check(s["heldLiveOn"] == "working", "AC1: held speech on the live lane with his channel on is playing to him -> not waiting")
    check(s["heldLiveOff"] == "waiting", "AC1: the same with his channel off -> waiting")
    check(s["intentOnly"] == "idle", "AC1: intent-only held clips do not count as waiting on him")
    check(s["listening"] == "idle" and s["idle"] == "idle", "AC1: listening / idle -> idle")
    busy = [k for k in ("thinking", "speaking", "transcribing", "synthesizing") if s[k] != "working"]
    check(not busy, "AC1: thinking, speaking, transcribing, synthesizing -> working", str(busy))
    o = r["order"]
    # orion is claimed by no lead, so it belongs to the first one (liaisonGroups' rule, spec 038).
    check(o["liaison"] == ["magnus", "kepler", "sirius", "orion", "phoenix", "atlas", "vega"],
          "AC2: each lead followed by its workers, in the lane strip's order", str(o["liaison"]))
    check(o["none"] == ["magnus", "phoenix", "kepler", "atlas", "sirius", "vega", "orion"],
          "AC2: with no liaisons, registration order", str(o["none"]))
    u = r["runs"]
    check(u["merge"] == [[100, 102, "working"], [102, 105, "idle"], [105, 105.5, "waiting"]],
          "AC3: equal samples merge into one run, and the last run ends at now", str(u["merge"]))
    check(u["clip"] == [[989, 991, "working"], [991, 999, "idle"]],
          "AC3: runs are clipped to the window", str(u["clip"]))
    check(u["gap"] == [[100, 103, "working"], [110, 110.5, "working"]],
          "AC3: a sampling gap longer than CREW_GAP_S is left empty", str(u["gap"]))
    check(u["absent"] == [[100, 101, "working"], [102, 102.5, "working"]],
          "AC3: a sample without the lane draws nothing for it", str(u["absent"]))
    check(u["empty"] == [], "AC3: no samples, no runs")
    c = r["cards"]
    check(c["workingNoWatch"] == "thinking" and c["workingBgWatch"] == "thinking",
          "AC7: the server's working reads thinking, watch or no watch", str(c))
    check(c["idleNoWatch"] == "idle" and c["idleWatch"] == "idle", "AC7: the server's idle reads idle")
    check(c["idleLive"] == "listening", "AC7: ... and in a watch on the live lane, listening")
    check(c["blocked"] == "blocked" and r["blockedWaits"] == "waiting",
          "AC7: blocked -> 'blocked' on the card, waiting on him on the strip", f"{c['blocked']} {r['blockedWaits']}")
    check(c["off"] == "off" and c["offStaleReport"] == "off",
          "a closed lane's card reads off, over a stale reported thinking", str(c))
    check(c["reportedSpeaking"] == "speaking", "AC7: the tunnel's own stage (speaking) still wins")
    check(c["reportedThinking"] == "idle", "AC7: the server's idle outranks a stale reported thinking")
    check(c["unknownNoWatch"] == "unknown" and c["unknownWatch"] == "unknown"
          and c["noAnswerNoWatch"] == "unknown" and c["noAnswerWatch"] == "unknown",
          "TNI 002 FR11: with no agent state for the lane the card says unknown; a watch decides nothing", str(c))
    check(c["unavailable"] == "unavailable" and c["unavailableLive"] == "listening",
          "FR12: a missing or stale file reads unavailable (his own live lane still listening)", str(c))
    check(r["unknownDraws"] == "", "and the strip draws nothing for it", repr(r["unknownDraws"]))


# ------------------------------------------------------------------ AC4: the pixels

# ?mock=crew, written out by hand here (an independent source, not read from the page): the strip's
# row order, each lane's colour, and stretches (seconds ago, from -> to) where its state is known.
ROWS = ["magnus", "kepler", "sirius", "deneb", "polaris", "phoenix", "atlas", "vega"]
HUES = {"magnus": "#7ea0f0", "kepler": "#a98ae0", "sirius": "#c9c27a", "deneb": "#d070c8",
        "polaris": "#aab3c4", "phoenix": "#e0a060", "atlas": "#5cc08a", "vega": "#e070a0"}
PROBES = [  # (lane, state, seconds-ago from, to) — 5 s clear of every run boundary in the mock
    ("magnus", "waiting", 415, 365), ("magnus", "idle", 355, 305), ("magnus", "working", 295, 5),
    ("kepler", "working", 595, 305), ("kepler", "idle", 295, 5),
    ("sirius", "idle", 595, 245), ("sirius", "working", 235, 5),
    ("deneb", "idle", 595, 5),
    ("polaris", "working", 595, 5),
    ("phoenix", "working", 595, 245), ("phoenix", "waiting", 235, 5),
    ("atlas", "working", 595, 5),
    ("vega", "working", 595, 425), ("vega", "idle", 415, 5),
]

READ = """(probes) => {
  const F = window.__voiceTunnel.fleet, c = F.canvas, dpr = c.width / c.clientWidth;
  const W = c.clientWidth, H = c.clientHeight, nowS = Date.now() / 1000, WIN = 600;
  const G = F.crewGeom, SH = G.rows * G.rh;
  const xAt = (ago) => W - ago / WIN * W;
  const row = (y, xa, xb) => {
    const d = F.ctx.getImageData(Math.round(xa * dpr), Math.round(y * dpr), Math.max(1, Math.round((xb - xa) * dpr)), 1).data;
    const px = []; for (let i = 0; i < d.length; i += 4) px.push([d[i], d[i + 1], d[i + 2]]);
    return px;
  };
  return { W, H, dpr, geom: { rh: G.rh, rows: G.rows, H, top: G.y0 }, out: probes.map(([i, n, from, to]) => {
    const rh = G.rh, top = H - SH + i * rh, xa = Math.ceil(xAt(from)), xb = Math.floor(xAt(to));
    // centre: a pixel row wholly inside a 2px line centred in the row. edge: the row's first whole pixel row.
    return { centre: row(Math.floor(top + rh / 2), xa, xb), edge: row(Math.ceil(top), xa, xb), edgeInside: Math.ceil(top) + 1 <= top + rh / 2 - 1 };
  }) };
}"""


def rgb(hexs):
    h = hexs.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def shape(px, hue):
    """Classify one pixel row against a lane colour: fraction on, longest on-run, longest off-run."""
    c = rgb(hue)
    on = [sum(abs(a - b) for a, b in zip(p, c, strict=True)) < 45 for p in px]   # both RGB
    runs, cur, val = [], 0, None
    for v in on:
        if v == val:
            cur += 1
        else:
            if val is not None:
                runs.append((val, cur))
            val, cur = v, 1
    if val is not None:
        runs.append((val, cur))
    return {"frac": sum(on) / max(1, len(on)), "on": max([n for v, n in runs if v] or [0]),
            "off": max([n for v, n in runs if not v] or [0]), "n": len(on)}


def looks(state, centre, edge, edge_inside):
    """Empty list when the pixels look like `state` (spec 052 FR4), else what is wrong."""
    out = []
    if centre["n"] < 20:
        return [f"only {centre['n']} px to judge"]
    if state == "working":
        if centre["frac"] < 0.97:
            out.append(f"working should be solid, centre is {centre['frac']:.0%} on")
    elif state == "idle":
        if not (0.5 < centre["frac"] < 0.8 and 6 <= centre["on"] <= 9 and 2 <= centre["off"] <= 6):
            out.append(f"idle should be 8-on/4-off dashes, centre {centre}")
        if edge_inside and edge["frac"] > 0.03:
            out.append(f"idle is a 2px line, but the row's top edge is {edge['frac']:.0%} on")
    elif state == "waiting":
        if not (0.3 < centre["frac"] < 0.7 and 2 <= centre["on"] <= 4 and 2 <= centre["off"] <= 4):
            out.append(f"waiting should be 3-on/3-off dots, centre {centre}")
        if edge_inside and not (0.3 < edge["frac"] < 0.7):
            out.append(f"waiting dots are full height, but the top edge is {edge['frac']:.0%} on")
    return out


def pixel_checks(page):
    n = len(ROWS)
    probes = [[ROWS.index(lane), n, frm, to] for lane, _, frm, to in PROBES]
    got = page.evaluate(READ, probes)
    for (lane, state, frm, to), px in zip(PROBES, got["out"], strict=True):   # one reading per probe
        c, e = shape(px["centre"], HUES[lane]), shape(px["edge"], HUES[lane])
        bad = looks(state, c, e, px["edgeInside"])
        check(not bad, f"AC4: {lane} (row {ROWS.index(lane)}) {frm}-{to}s ago is {state}, in its own colour",
              "; ".join(bad))
    return got


def negative_controls(page):
    """AC5: the classifier must report doctored pixel rows, or its passes mean nothing."""
    hue = HUES["kepler"]
    on, off = list(rgb(hue)), [10, 12, 18]
    solid = [on] * 120
    dashes = ([on] * 8 + [off] * 4) * 10
    dots = ([on] * 3 + [off] * 3) * 20
    blank = [off] * 120
    cases = {
        "an idle run drawn solid": ("idle", solid, blank),
        "a waiting run drawn as dashes": ("waiting", dashes, dashes),
        "a working run drawn dashed": ("working", dashes, blank),
        "waiting dots only on the centre line": ("waiting", dots, blank),
        "an idle line drawn full height": ("idle", dashes, dashes),
        "a run in another lane's colour": ("working", [list(rgb(HUES["atlas"]))] * 120, blank),
    }
    for what, (state, centre, edge) in cases.items():
        bad = looks(state, shape(centre, hue), shape(edge, hue), True)
        check(bool(bad), f"AC5 (control): {what} is caught", bad[0] if bad else "NOT CAUGHT")
    for what, (state, centre, edge) in {"dashes": ("idle", dashes, blank), "dots": ("waiting", dots, dots),
                                        "solid": ("working", solid, blank)}.items():
        check(not looks(state, shape(centre, hue), shape(edge, hue), True),
              f"AC5 (control): a clean synthetic {what} row passes")


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(json.dumps({"error": "playwright is not installed", "code": "no_playwright",
                          "remedy": "python -m pip install playwright && python -m playwright install chromium"}))
        return 2
    before = listeners(DEFAULT_PORT)
    httpd, port = serve(WEB)
    url = f"http://127.0.0.1:{port}/index.html?mock=crew"
    with sync_playwright() as p:
        browser = browser_low.launch(p)
        for vw, vh in ((1280, 800), (412, 915)):
            ctx = browser.new_context(viewport={"width": vw, "height": vh}, device_scale_factor=1)
            page = ctx.new_page()
            console = []
            # this viewport's list, bound now: a late error must not land in the next viewport's
            page.on("pageerror", lambda e, console=console: console.append(str(e)))
            page.goto(url, wait_until="load")
            page.wait_for_timeout(1200)
            print(f"--- {vw}x{vh} ------------------------------------------------------------------")
            if vw == 1280:
                pure_checks(page)
            got = pixel_checks(page)
            check(got["H"] > 48, f"the fleet canvas is up ({got['W']}x{got['H']})")
            g = got["geom"]
            # 3 px a row since (JJ: "Half the current size should be enough")
            check(g["rows"] == len(ROWS) and g["rh"] == 3 and g["H"] - g["top"] == 3 * len(ROWS),
                  f"the strip is one 3px row per lane, no taller ({g})")
            check(not console, "no page errors", "; ".join(console[:3]))
            if SHOTS:
                os.makedirs(SHOTS, exist_ok=True)
                page.screenshot(path=os.path.join(SHOTS, f"crewstrip-{vw}.png"))
            ctx.close()
        browser.close()
    httpd.shutdown()
    print("--- AC5: negative controls -----------------------------------------------------------")
    negative_controls(None)
    print("--- no command-bridge server was started --------------------------------------------")
    check(listeners(DEFAULT_PORT) == before, f"the listeners on {DEFAULT_PORT} are unchanged", str(sorted(before)))
    check(not tunnel_children(), "no command-bridge child process was spawned")
    print()
    print("ALL PASS" if not fails else f"{len(fails)} FAILURES")
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
