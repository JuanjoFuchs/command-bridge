"""The repo canvas's TREE layout and its sunflower|tree toggle (spec 046), in a real browser.

**Why this harness exists.** The tree is geometry plus one rule about emphasis, and neither is
visible to pytest or e2e: a dot drawn on top of another, a folder chain left uncollapsed, a folder
pie that does not add up, or two highlighted paths all render without an error. So the PURE layout
(`diag.fleetTreeLayout`) is swept over fixtures here and every claim of spec 046 is checked on the
numbers it returns; then the real page is driven through its own message handler and its own
toggle.

**The negative control is the point (AC2).** A checker that has never been seen to fail is
indistinguishable from one that cannot. So each claim is also run against a deliberately doctored
copy of a real layout, and must report it.

**Safe during a live session (AC4).** Like `devicepills.py`, this serves `command_bridge/web/` over a
plain `http.server` on an ephemeral loopback port and never starts, touches or stops a
`command-bridge` server; it imports no part of the package. The end checks that the listener set on
the tunnel's port is unchanged and that no command-bridge child process was spawned.

Run: `python scripts/repotree.py [-v] [--shots DIR] [--column]` (`--column`: only the landscape tree column and the
unchanged desktop/portrait layouts)
"""
import copy
import functools
import http.server
import json
import math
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
DEFAULT_PORT = int(re.search(
    r"^DEFAULT_PORT\s*=\s*(\d+)",
    pathlib.Path(ROOT, "command_bridge", "config.py").read_text(encoding="utf-8"), re.M).group(1))

fails = []


def check(ok, label, detail: object = ""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail and (VERBOSE or not ok) else ""))
    if not ok:
        fails.append(label)
    return ok


# ------------------------------------------------------------------ fixtures


def item(path, touches, t, lanes=("magnus",), in_repo=True):
    lt = {}
    for i, ln in enumerate(lanes):
        lt[ln] = touches + i
    tot = sum(lt.values())
    return {"path": path, "dotR": 2.4 + min(8, math.log2(1 + tot) * 2), "t": t, "age": 1000 - t,
            "laneTouch": lt, "in_repo": in_repo}


CB = "D:/dev/command-bridge/"
COMPANION = CB + "android/app/src/main/java/dev/commandbridge/companion/"
FIXTURES = {
    # Mock v7's shape: a deep single-folder chain, siblings at several depths, root-level files.
    "mock-v7": ("command-bridge", [
        item(COMPANION + "MainActivity.kt", 9, 999, ("magnus", "vega", "atlas")),
        item(COMPANION + "BridgeService.kt", 4, 990, ("magnus", "vega")),
        item(COMPANION + "Pairing.kt", 3, 980, ("magnus", "vega", "atlas")),
        item(COMPANION + "Audio.kt", 8, 970, ("magnus", "vega")),
        item(COMPANION + "Net.kt", 9, 960, ("magnus", "atlas")),
        item(CB + "android/app/src/main/res/layout/main.xml", 5, 950, ("vega",)),
        item(CB + "android/app/src/test/PairingTest.kt", 2, 940),
        item(CB + "android/app/build.gradle", 7, 930),
        item(CB + "command_bridge/web/index.html", 30, 998, ("magnus", "atlas")),
        item(CB + "command_bridge/server.py", 12, 920, ("magnus", "vega")),
        item(CB + "command_bridge/fleet.py", 6, 910, ("magnus", "vega", "atlas")),
        item(CB + "command_bridge/cli.py", 3, 900),
        item(CB + "scripts/layout.py", 2, 890, ("vega",)),
        item(CB + "specs/046-repo-canvas-tree-toggle.md", 2, 995, ("magnus", "atlas")),
        item(CB + "README.md", 1, 880, ("vega",)),
        item(CB + "AGENTS.md", 4, 870, ("magnus", "vega")),
    ]),
    "one-file": ("zt", [item("D:/dev/zt/run.py", 4, 942)]),
    "flat-80": ("flat", [item(f"D:/dev/flat/f{i:02}.py", 1 + i % 30, 900 + i) for i in range(80)]),
    "deep-chain": ("deep", [item("D:/dev/deep/a/b/c/d/e/f/g/x.py", 3, 999),
                            item("D:/dev/deep/a/b/c/d/e/f/g/y.py", 1, 990)]),
    # Every file under src/: the root is still the repo, not src/.
    "all-under-src": ("svc", [item("D:/dev/svc/src/a.py", 3, 999), item("D:/dev/svc/src/b.py", 2, 990),
                              item("D:/dev/svc/src/sub/c.py", 1, 980)]),
    # A command box: "⌘ /git/status" paths, its root the command.
    "command-box": ("⌘ git", [item("⌘ /git/status", 20, 999), item("⌘ /git/commit", 5, 990),
                              item("⌘ /git/diff", 9, 980), item("⌘ /git/log", 2, 970)]),
    # The no-repo box: files from unrelated roots, so the common directory is the drive or less.
    "no-repo": ("· no repo ·", [
        item("C:/Users/jj/AppData/Local/Temp/claude/scratch/a.txt", 2, 999, in_repo=False),
        item("C:/Users/jj/AppData/Local/Temp/claude/scratch/b.json", 1, 995, in_repo=False),
        item("D:/Downloads/report.pdf", 1, 990, in_repo=False)]),
    # REAL DATA: the command-bridge box as the live page held it on 2026-10-14 — 122 files, 6 deep,
    # big single-folder fans. The first fixed-point version of the tight rings DIVERGED on exactly
    # this (ring 4 ran out to 3447 world px), so it stays as the regression.
    "live-command-bridge": ("command-bridge", json.loads(pathlib.Path(
        ROOT, "tests", "fixtures", "repotree-command-bridge-2026-10-14.json").read_text(encoding="utf-8"))),
}


# ------------------------------------------------------------------ the claims (spec 046 AC1)


def problems(name, items, L):
    """Every claim the layout must satisfy. Returns a list of strings; empty = clean."""
    out = []
    if not L:
        return [f"{name}: no layout returned"]
    nodes = {n["id"]: n for n in L["nodes"]}
    kids, parent = {}, {}
    for link in L["links"]:
        if link["from"] not in nodes or link["to"] not in nodes:
            out.append(f"dangling link {link['from']} -> {link['to']}")
            continue
        kids.setdefault(link["from"], []).append(link["to"])
        parent[link["to"]] = link["from"]
    # every file seated, and exactly once
    files = [n for n in L["nodes"] if n["kind"] == "file"]
    if sorted(n["path"] for n in files) != sorted(i["path"] for i in items):
        out.append("the file nodes are not exactly the input files")
    if sorted(L["seats"]) != sorted(i["path"] for i in items):
        out.append("not every file has a seat")
    for f in files:
        s = L["seats"].get(f["path"])
        if s and (abs(s[0] - f["x"]) > 1e-6 or abs(s[1] - f["y"]) > 1e-6):
            out.append(f"seat of {f['path']} is not its node")
    # one root, a tree: every non-root has a parent, links = nodes - 1
    roots = [n for n in L["nodes"] if n["kind"] == "root"]
    if len(roots) != 1:
        out.append(f"{len(roots)} roots")
    if len(L["links"]) != len(L["nodes"]) - 1:
        out.append("links != nodes - 1 (not a tree)")
    if roots and (abs(roots[0]["x"]) > 1e-6 or abs(roots[0]["y"]) > 1e-6):
        out.append("the root is not at the box centre")
    # no two dots overlap
    ns = L["nodes"]
    for i in range(len(ns)):
        for j in range(i + 1, len(ns)):
            a, b = ns[i], ns[j]
            d = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
            if d < a["r"] + b["r"]:
                out.append(f"overlap: {a['id'] or 'root'} and {b['id'] or 'root'} ({d:.1f} < {a['r'] + b['r']:.1f})")
    # chains collapsed: no non-root folder whose only child is a folder
    for n in L["nodes"]:
        if n["kind"] == "folder":
            ch = kids.get(n["id"], [])
            if not ch:
                out.append(f"empty folder {n['id']}")
            if len(ch) == 1 and nodes[ch[0]]["kind"] == "folder":
                out.append(f"uncollapsed chain at {n['name']}")
    # folder pies = the sum of their children
    for n in L["nodes"]:
        if n["kind"] == "file":
            continue
        want = {}
        for c in kids.get(n["id"], []):
            for ln, v in nodes[c]["lt"].items():
                want[ln] = want.get(ln, 0) + v
        if want != n["lt"]:
            out.append(f"pie of {n['name']} is {n['lt']}, its files sum to {want}")
    # exactly one highlighted path: the newest file and its ancestors
    newest = max(items, key=lambda i: i["t"])["path"]
    hl_files = [n for n in files if n["hl"]]
    if [n["path"] for n in hl_files] != [newest]:
        out.append(f"highlighted files {[n['path'] for n in hl_files]}, want only {newest}")
    chain, cur = set(), "file:" + newest
    while cur is not None:
        chain.add(cur)
        cur = parent.get(cur)
    got = {n["id"] for n in L["nodes"] if n["hl"]}
    if got != chain:
        out.append(f"highlighted nodes {sorted(got)} are not the root-to-file path {sorted(chain)}")
    hl_links = {link["to"] for link in L["links"] if link["hl"]}
    if hl_links != chain - {roots[0]["id"] if roots else ""}:
        out.append("highlighted links are not exactly the root-to-file path")
    if L.get("hot") != newest:
        out.append(f"hot is {L.get('hot')}, want {newest}")
    out += slack(L)
    return out


GAP = 4   # TREE.GAP in index.html


def slack(L):
    """LEVEL SPACING SCALES TO THE CONTENT, not a fixed large step (JJ: "the distance
    between the different depths of the tree ... is too big"). Every ring must be BOUND by something:
    either it sits at the minimum that clears the ring inside it (its own and the inner ring's biggest
    dots + GAP), or two neighbours on it are touching-close (the chord forced it out). A ring with
    neither is wasted space. Measured on the returned positions, not on the layout's own bookkeeping."""
    out = []
    s = L.get("scale", 1) or 1
    rings = {}
    for n in L["nodes"]:
        rings.setdefault(n["depth"], []).append(n)
    if not rings:
        return out
    D = max(rings)
    # A crowded ring staggers into close rows, so a ring is a BAND: inner edge = its nearest node,
    # outer edge = its farthest. The gap is from the inner ring's outer edge to this ring's inner edge.
    lo = {d: min(math.hypot(n["x"], n["y"]) for n in rings[d]) for d in rings}
    hi = {d: max(math.hypot(n["x"], n["y"]) for n in rings[d]) for d in rings}
    rmax = {d: max(n["r"] for n in rings[d]) for d in rings}
    for d in range(1, D + 1):
        if d not in rings or d - 1 not in rings:
            continue
        band = hi[d] - lo[d]
        if band > 4 * (2 * rmax[d] + GAP) * s + 1:
            out.append(f"ring {d}'s rows spread {band:.1f}, more than five rows a dot-width apart")
        gap = lo[d] - hi[d - 1]
        # THE FLOOR IS 0.7 of the blanket clearance (JJ: "shortened a bit more"); anything
        # wider must be FORCED by a real pair — two dots on this ring, or one here and one on either
        # of the two rings inside, touching-close.
        sep = 0.7 * (rmax[d - 1] + rmax[d] + GAP)
        if gap <= sep * s + 1:
            continue
        ring = rings[d]
        inner = rings.get(d - 1, []) + rings.get(d - 2, [])
        def close(a, b):
            return math.hypot(a["x"] - b["x"], a["y"] - b["y"]) <= (a["r"] + b["r"] + GAP) * s + 1.5
        tight = any(close(a, b) for i, a in enumerate(ring) for b in ring[i + 1:]) or \
            any(close(a, b) for a in ring for b in inner)
        if not tight:
            out.append(f"ring {d} is {gap:.1f} out from ring {d - 1} where {sep:.1f} clears it, and nothing "
                       f"on it is crowded — wasted space")
    return out


def doctored(L):
    """Broken copies of a real layout; each must be reported (AC2)."""
    out = {}
    nodes = L["nodes"]
    files = [n for n in nodes if n["kind"] == "file"]
    a = copy.deepcopy(L)
    fa = [n for n in a["nodes"] if n["kind"] == "file"]
    fa[1]["x"], fa[1]["y"] = fa[0]["x"] + 0.5, fa[0]["y"]
    a["seats"][fa[1]["path"]] = [fa[1]["x"], fa[1]["y"]]
    out["overlap"] = a
    b = copy.deepcopy(L)
    [n for n in b["nodes"] if n["kind"] == "file" and not n["hl"]][0]["hl"] = True
    out["two highlighted files"] = b
    c = copy.deepcopy(L)
    fol = [n for n in c["nodes"] if n["kind"] == "folder"][0]
    k = next(iter(fol["lt"]))
    fol["lt"][k] += 1
    out["folder pie off by one"] = c
    d = copy.deepcopy(L)
    tgt = [n for n in d["nodes"] if n["kind"] == "folder"][0]
    link = next(ln for ln in d["links"] if ln["to"] == tgt["id"])
    fake = {**tgt, "id": tgt["id"] + "#x", "name": "x", "x": tgt["x"] * 3 + 500, "y": tgt["y"] * 3 + 500}
    d["nodes"].append(fake)
    d["links"].append({**link, "from": fake["id"]})
    link["to"] = fake["id"]
    out["uncollapsed chain"] = d
    e = copy.deepcopy(L)
    e["nodes"] = [n for n in e["nodes"] if not (n["kind"] == "file" and n["path"] == files[-1]["path"])]
    out["a file left out"] = e
    # The first cut's shape: every ring pushed out by one uniform factor (step 124 for a 6-deep repo).
    f = copy.deepcopy(L)
    for n in f["nodes"]:
        n["x"] *= 1.6
        n["y"] *= 1.6
    f["seats"] = {k: [v[0] * 1.6, v[1] * 1.6] for k, v in f["seats"].items()}
    out["rings spaced wider than their content"] = f
    return out


# ------------------------------------------------------------------ the static server + watch


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def serve(root):
    httpd = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=root))
    port = httpd.server_address[1]
    assert port != DEFAULT_PORT, "the OS handed out the tunnel's port; refusing to bind it"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def listeners(port):
    import psutil
    return {c.pid for c in psutil.net_connections(kind="inet")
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


# ------------------------------------------------------------------ the page


def activity():
    """A richer lane_activity than ?mock=fleet's, so the trees have folders worth looking at."""
    lanes = {"magnus": {"files": {}}, "atlas": {"files": {}}, "kepler": {"files": {}},
             "dexter": {"files": {}}, "orion": {"files": {}}, "vega": {"files": {}}}
    _, fx = FIXTURES["mock-v7"]
    for it in fx:
        for ln, v in it["laneTouch"].items():
            if ln in lanes:
                lanes[ln]["files"][it["path"]] = {"read": 1, "edit": v, "write": 0, "t": it["t"],
                                                  "repo": "command-bridge", "in_repo": True,
                                                  "dirty": it["t"] > 960}
    lanes["atlas"]["files"].update({
        "D:/dev/notes/Guide.md": {"read": 8, "edit": 3, "t": 991, "repo": "notes", "in_repo": True, "dirty": True},
        "D:/dev/notes/notes/topic.md": {"read": 6, "t": 968, "repo": "notes", "in_repo": True},
        "D:/dev/notes/notes/deep/one.md": {"read": 2, "t": 960, "repo": "notes", "in_repo": True}})
    lanes["dexter"]["files"].update({
        "D:/dev/notes/blog/draft.md": {"read": 1, "edit": 10, "write": 1, "t": 999, "repo": "notes", "in_repo": True, "dirty": True},
        "D:/dev/notes/notes/topic.md": {"read": 3, "t": 950, "repo": "notes", "in_repo": True}})
    lanes["kepler"]["files"]["D:/dev/zt/run.py"] = {"read": 4, "t": 942, "repo": "zt", "in_repo": True}
    return {"type": "lane_activity", "server_epoch": 1000, "lanes": lanes}


STATE = """() => {
  const F = window.__voiceTunnel.fleet, el = document.getElementById('repolayout');
  const b = el ? el.getBoundingClientRect() : null;
  const pressed = el ? [...el.querySelectorAll('button')].filter(x => x.getAttribute('aria-pressed') === 'true').map(x => x.dataset.mode) : [];
  const repos = F.nodes.filter(n => n.type === 'repo');
  let seatedTree = 0, filesInTree = 0;
  for (const r of repos) { if (!r.tree) continue;
    for (const f of F.nodes) { if (f.type !== 'file' || f.repoId !== r.id) continue; filesInTree++;
      const s = r.tree.seats[f.path]; if (s && Math.hypot(r.x + s[0] - f.x, r.y + s[1] - f.y) < 0.5) seatedTree++; } }
  return { mode: F.mode, pressed, visible: !!b && b.width > 20 && b.height > 10 && getComputedStyle(el).display !== 'none',
           box: b && { x: b.x, y: b.y, w: b.width, h: b.height, r: b.right, btm: b.bottom },
           vw: innerWidth, vh: innerHeight, sh: document.body.scrollHeight, sw: document.body.scrollWidth, stored: (() => { try { return localStorage.getItem('command-bridge.repoLayout'); } catch (_) { return 'THROWS'; } })(),
           repos: repos.length, treed: repos.filter(r => r.tree).length, filesInTree, seatedTree,
           errors: (window.__voiceTunnel.errors || []).slice() };
}"""


TARGETS = """() => {
  // Client coordinates of: a file that is NOT the default-lit one, and a non-root folder NOT on the
  // default path, in the command-bridge tree. Plus each one's expected root path, read off the links.
  const F = window.__voiceTunnel.fleet, rn = F.byId.get('repo:command-bridge'), T = rn.tree;
  const r = F.canvas.getBoundingClientRect(), par = new Map(T.links.map(l => [l.to, l.from]));
  const pathOf = (id) => { const s = []; for (let x = id; x != null; x = par.get(x)) s.push(x); return s.sort(); };
  const at = (n) => ({ x: r.left + F.view.cx + (rn.x + n.x) * F.view.k, y: r.top + F.view.cy + (rn.y + n.y) * F.view.k });
  const file = T.nodes.find(n => n.kind === 'file' && !n.hl);
  const folder = T.nodes.find(n => n.kind === 'folder' && !n.hl);
  const fnode = F.byId.get(file.id);   // the real dot (it eases to its seat; aim at where it IS)
  const fat = { x: r.left + F.view.cx + fnode.x * F.view.k, y: r.top + F.view.cy + fnode.y * F.view.k };
  return { file: { id: file.id, at: fat, path: pathOf(file.id) },
           folder: { id: folder.id, at: at(folder), path: pathOf(folder.id) },
           dflt: T.nodes.filter(n => n.hl).map(n => n.id).sort(), blank: { x: r.left + 4, y: r.top + 4 } };
}"""


def hover_checks(page):
    """Hovering a dot in tree mode lights ITS path to the root (spec 046 FR7); leaving restores the
    default (the newest file's path). Driven with the real mouse, through the page's own handlers."""
    t = page.evaluate(TARGETS)
    def lit():
        return page.evaluate("() => window.__voiceTunnel.fleetTreeLitIds('command-bridge')")
    check(lit() == t["dflt"], "tree hover: at rest the lit path is the newest file's")
    page.mouse.move(t["file"]["at"]["x"], t["file"]["at"]["y"])
    page.wait_for_timeout(150)
    got = lit()
    check(got == t["file"]["path"], "tree hover: a FILE lights its own path to the root",
          f"lit {len(got or [])} nodes, want {len(t['file']['path'])}")
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, "repotree-hover-file.png"))
    edges = page.evaluate("() => window.__voiceTunnel.fleet.hover && window.__voiceTunnel.fleet.hover.id")
    check(edges == t["file"]["id"], "tree hover: the file is the hover target (its agent lines light as before)")
    page.mouse.move(t["folder"]["at"]["x"], t["folder"]["at"]["y"])
    page.wait_for_timeout(150)
    got = lit()
    check(got == t["folder"]["path"], "tree hover: a FOLDER lights its own path to the root",
          f"lit {got}, want {t['folder']['path']}")
    nf = page.evaluate("() => { const h = window.__voiceTunnel.fleet.hover; return h && h.files ? h.files.size : 0; }")
    check(nf > 0, f"tree hover: a folder's agent lines are those of the {nf} files under it")
    page.mouse.move(t["blank"]["x"], t["blank"]["y"])
    page.wait_for_timeout(150)
    check(lit() == t["dflt"], "tree hover: moving off restores the newest file's path")
    # Negative control: the check must be able to fail — a folder's path is not the file's.
    check(t["folder"]["path"] != t["file"]["path"], "(control) the two hover targets have different paths")


def retention_checks(page):
    """Spec 051 AC4: with `retain_since` in the payload, a repo file touched before it is not drawn in
    EITHER view, and one touched after it is. A payload without it keeps the old 24h rule. Driven
    through the page's own `lane_activity` handler."""
    act = activity()
    tmax = {}
    for ln in act["lanes"].values():
        for p, f in ln["files"].items():
            tmax[p] = max(tmax.get(p, 0), f["t"])   # a file's newest touch across lanes decides
    since = 965.0
    old = sorted(p for p, t in tmax.items() if t < since)
    new = sorted(p for p, t in tmax.items() if t >= since)
    drawn = """() => window.__voiceTunnel.fleet.nodes.filter(n => n.type === 'file').map(n => n.path)"""
    # The tree only: the old `sunflower` tab, the other view `lane_activity` fed, was retired, and its
    # successor `sunflower ²` (mode "gatherer") draws only what `/fleet/gatherer` hands over, so this rule isn't its.
    for mode in ("tree",):
        page.evaluate("(m) => window.__voiceTunnel.setRepoLayout(m)", mode)
        page.evaluate("(m) => window.__voiceTunnel.deliver(m)", {**act, "retain_since": since})
        page.wait_for_timeout(200)
        got = set(page.evaluate(drawn))
        gone = [p for p in old if p in got]
        check(not gone and old, f"retention ({mode}): the {len(old)} files touched before retain_since are not drawn",
              f"still drawn: {gone[:3]}")
        kept = [p for p in new if p not in got]
        check(not kept and new, f"retention ({mode}): the {len(new)} files touched after it are drawn",
              f"missing: {kept[:3]}")
    page.evaluate("(m) => window.__voiceTunnel.deliver(m)", act)   # no retain_since: the 24h rule
    page.wait_for_timeout(200)
    got = set(page.evaluate(drawn))
    check(all(p in got for p in old), "retention: a payload without retain_since keeps the 24h rule")
    page.evaluate("() => window.__voiceTunnel.setRepoLayout('tree')")


BAND = """() => {
  const F = window.__voiceTunnel.fleet, b = document.body, head = document.getElementById('head');
  const orbs = document.getElementById('orbs'), hr = head.getBoundingClientRect(), cr = F.canvas.getBoundingClientRect();
  const cards = [...orbs.querySelectorAll('.laneorb')].filter(e => getComputedStyle(e).display !== 'none');
  const boxes = cards.map(e => { const r = e.getBoundingClientRect();
    return { lane: e.dataset.lane, x0: r.left, x1: r.right, y0: r.top, y1: r.bottom }; });
  const reading = boxes.slice().sort((p, q) => (Math.abs(p.y0 - q.y0) > 4 ? p.y0 - q.y0 : p.x0 - q.x0)).map(p => p.lane);
  let x0 = 1e9, y0 = 1e9; for (const n of F.nodes) if (n.box) { x0 = Math.min(x0, n.box.x0); y0 = Math.min(y0, n.box.y0); }
  const wv = window.__voiceTunnel.wvBandOrder(window.__voiceTunnel.wvTree());
  const tip = document.getElementById('wvname'), h1 = head.querySelector('h1');
  // where each agent's file lines start, against the bottom of its dot (canvas coordinates)
  const origin = cards.map(e => { const n = F.byId.get('agent:' + e.dataset.lane), r = e.getBoundingClientRect();
    return n ? { lane: e.dataset.lane, dx: n._sx - (r.left + r.width / 2 - cr.left), dy: n._sy - (r.bottom - cr.top) } : null; })
    .filter(Boolean);
  return { band: b.classList.contains('wvband'), inHead: orbs.parentNode === head,
           onStage: orbs.parentNode === document.getElementById('stage'), headH: hr.height,
           wordmark: !!h1 && getComputedStyle(h1).display !== 'none', repoY0: y0, origin,
           tip: tip && !tip.hidden ? tip.textContent : null,
           wv: Object.fromEntries(cards.map(e => [e.dataset.lane, [e.dataset.wv, e.dataset.depth,
                 e.classList.contains('live'), (e.querySelector('.lanecount') || {}).textContent || '']])),
           wvleft: getComputedStyle(b).getPropertyValue('--wv-left').trim(), boxes, reading,
           want: wv.map(o => o.lane), headBottom: hr.bottom, canvasTop: cr.top, canvasW: cr.width,
           vw: innerWidth, repoX0: x0, sw: document.body.scrollWidth,
           live: ((window.__voiceTunnel.laneOrbs || {rows: []}).rows.find(r => r.live) || {}).name || null };
}"""


def phone_band_checks(browser, url_base):
    """The work view on a phone in portrait (JJ: "your idea of using dots? With the
    colours, but on horizontal mode"; 12:23: "I would like to see the dots below the top bar, so in the
    repo canvas, so that the lines can draw"): the tree is one row of dots along the top of the repo
    canvas, the header is the header again, the repos fit below the row, and each agent's file lines
    start at its dot. A lead switches on a tap, any dot names itself; landscape keeps the tree on the
    left."""
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    page = ctx.new_page()
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.goto(url_base + "?mock=workview", wait_until="load")
    # THE TREE VIEW: the default is `sunflower ²`, which draws only what the gatherer hands over, so
    # on a mock it drew no repo at all and the repo checks below passed on nothing (repo x0 1e9).
    page.evaluate("() => window.__voiceTunnel.setRepoLayout('tree')")
    page.wait_for_timeout(1200)
    s = page.evaluate(BAND)
    check(s["band"] and s["onStage"] and not s["inHead"] and s["wvleft"] == "0px",
          "phone portrait: the dots sit on the repo canvas, not in the top bar, --wv-left 0",
          f"band={s['band']} onStage={s['onStage']} inHead={s['inHead']} wvleft={s['wvleft']}")
    check(s["wordmark"], "phone portrait: the header shows the wordmark again")
    check(len(s["boxes"]) == 12 and s["reading"] == s["want"], "phone portrait: every agent, in the tree's reading order",
          f"{s['reading']} vs {s['want']}")
    bx = s["boxes"]
    mids = [(p["y0"] + p["y1"]) / 2 for p in bx]
    check(max(mids) - min(mids) < 1.5, "phone portrait: twelve agents on ONE row", f"centres {min(mids):.0f}..{max(mids):.0f}")
    check(s["headH"] <= 64, f"phone portrait: the bar keeps the old header's height ({s['headH']:.0f}px)")
    # THE LIVE CARD HAS A FIXED WIDTH (JJ: "it's too wide and it's pushing sometimes some
    # agents on a new line"): a longer state word must not resize it or wrap the row.
    live_w = page.evaluate("() => { const e = document.querySelector('#orbs .laneorb.live');"
                           " return e ? e.getBoundingClientRect().width : null; }")
    page.evaluate("() => { const s = document.querySelector('#orbs .laneorb.live .stat');"
                  " if (s) s.textContent = 'synthesizing 123.4s'; }")
    s2 = page.evaluate(BAND)
    live_w2 = page.evaluate("() => document.querySelector('#orbs .laneorb.live').getBoundingClientRect().width")
    mids2 = [(p["y0"] + p["y1"]) / 2 for p in s2["boxes"]]
    check(live_w is not None and live_w <= 90 and abs(live_w2 - live_w) < 0.5 and max(mids2) - min(mids2) < 1.5,
          "phone portrait: the live card is at most 90px and a longer state word neither widens it nor wraps the row",
          f"width {live_w} -> {live_w2}, centres {min(mids2):.0f}..{max(mids2):.0f}")
    clash = [(a["lane"], c["lane"]) for i, a in enumerate(bx) for c in bx[i + 1:]
             if a["x0"] < c["x1"] - 0.5 and c["x0"] < a["x1"] - 0.5 and a["y0"] < c["y1"] - 0.5 and c["y0"] < a["y1"] - 0.5]
    check(not clash, "phone portrait: no two dots overlap", str(clash[:3]))
    check(all(p["x1"] <= s["vw"] and p["x0"] >= 0 for p in bx) and s["sw"] <= s["vw"] + 1,
          "phone portrait: the row fits the width (no horizontal overflow)")
    w = s["wv"]
    size = {p["lane"]: p["x1"] - p["x0"] for p in bx}
    check(size["magnus"] > size["rigel"] and size["phoenix"] > size["atlas"], "phone portrait: a lead's dot is the bigger one")
    check(w["phoenix"][0] == "waiting" and w["phoenix"][3] == "2" and w["rigel"][0] == "idle"
          and w["dexter"][0] == "working" and w["magnus"][2],
          "phone portrait: each dot carries its card's state, the lead's held clips and the live lane", json.dumps(w))
    # FULL-BLEED GLASS (JJ): the canvas is the whole page, under the glass bar, so it starts at the
    # page's top; what must sit below the bar is the dot row and the repos (the two checks after this one).
    check(abs(s["canvasTop"]) <= 1 and s["repoX0"] < 60,
          "phone portrait: the repo canvas fills the page under the glass and its repos start at the left edge",
          f"canvas top {s['canvasTop']:.0f}, head bottom {s['headBottom']:.0f}, repo x0 {s['repoX0']:.0f}")
    row_top, row_bot = min(p["y0"] for p in bx), max(p["y1"] for p in bx)
    check(row_top >= s["headBottom"] - 1, "phone portrait: the dot row is on the canvas, below the bar",
          f"row top {row_top:.0f}, head bottom {s['headBottom']:.0f}")
    # repo boxes are in canvas coordinates, the dots in the viewport's
    check(s["repoY0"] >= row_bot - s["canvasTop"] - 1, "phone portrait: every repo sits below the dot row",
          f"top repo {s['repoY0']:.0f}, row bottom {row_bot - s['canvasTop']:.0f} (canvas px)")
    far = [o for o in s["origin"] if abs(o["dx"]) > 1.5 or abs(o["dy"]) > 1.5]
    check(s["origin"] and not far, "phone portrait: each agent's file lines start at the bottom of its dot",
          json.dumps(far[:3]))
    d = next(p for p in bx if p["lane"] == "dexter")
    page.mouse.click((d["x0"] + d["x1"]) / 2, (d["y0"] + d["y1"]) / 2)   # a worker: not a lane, but named
    page.wait_for_timeout(150)
    s = page.evaluate(BAND)
    check(s["tip"] == "dexter · working" and s["live"] == "magnus", "phone portrait: a tap on a worker's dot names it, switches nothing",
          f"tip={s['tip']!r} live={s['live']}")
    page.click('#orbs .laneorb[data-lane="phoenix"]')
    page.wait_for_timeout(200)
    s = page.evaluate(BAND)
    check(s["live"] == "phoenix" and s["tip"] and s["tip"].startswith("phoenix"),
          "phone portrait: a tap on a lead's dot switches to it and names it", f"live={s['live']} tip={s['tip']!r}")
    page.set_viewport_size({"width": 844, "height": 390})
    page.wait_for_timeout(400)
    s = page.evaluate(BAND)
    check(not s["band"] and not s["inHead"] and s["wvleft"] != "0px",
          "landscape: the cards go back to the stage, the tree on the left as on desktop")
    check(not errs, "phone band: no page errors", "; ".join(errs[:3]))
    ctx.close()


# ------------------------------------------------------------------ the tree column on a landscape phone

STARS = ["magnus", "rigel", "sirius", "capella", "dexter", "bellatrix", "orion", "polaris", "lyra",
         "phoenix", "atlas", "vega", "deneb", "altair", "castor", "mizar"]

# What a finger sees of one lane's card in the tree column, and everything a drag on the column must NOT
# move: the page, the visual viewport, the repo canvas's camera, the open agent canvas.
COLUMN = """(lane) => {
  const V = window.__voiceTunnel, F = V.fleet, orbs = document.getElementById('orbs');
  const st = document.getElementById('stage').getBoundingClientRect(), o = orbs.getBoundingClientRect();
  const sc = document.getElementById('sharecanvas'), sr = sc.getBoundingClientRect();
  const crew = parseFloat(getComputedStyle(document.body).getPropertyValue('--crew-h')) || 34;
  // The column is the TREE's (--wv-left wide from the stage's left), whatever #orbs' own box is: on main #orbs
  // is full-bleed, and measuring by it would put the repo canvas's drag point off the canvas.
  const wl = parseFloat(getComputedStyle(document.body).getPropertyValue('--wv-left')) || 0;
  const card = lane && orbs.querySelector(`button[data-lane="${lane}"]`);
  let c = null;
  if (card) { const r = card.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
    const el = document.elementFromPoint(x, y);
    c = { x, y, top: r.top, bottom: r.bottom, left: r.left, right: r.right,
          on: !!(el && el.closest(`button[data-lane="${lane}"]`)) && y > st.top && y < st.bottom - crew }; }
  const vv = window.visualViewport || {};
  return { card: c, live: ((V.laneOrbs || {rows: []}).rows.find(r => r.live) || {}).name || null,
           scroll: orbs.scrollTop, scrollH: orbs.scrollHeight, clientH: orbs.clientHeight,
           col: { left: o.left, right: Math.min(o.right, st.left + wl), top: Math.max(o.top, st.top), bottom: Math.min(o.bottom, st.bottom - crew) },
           stage: { left: st.left, right: st.right, top: st.top, bottom: st.bottom },
           page: [scrollX, scrollY, (document.scrollingElement || {}).scrollTop || 0,
                  Math.round(vv.offsetTop || 0), Math.round(vv.pageTop || 0), vv.scale || 1],
           cam: [Math.round(F.view.cx * 10) / 10, Math.round(F.view.cy * 10) / 10, Math.round(F.view.k * 1000) / 1000],
           open: document.body.classList.contains('canvasopen'),
           canvas: sc.offsetWidth ? { left: sr.left, right: sr.right, top: sr.top, bottom: sr.bottom } : null,
           wvleft: getComputedStyle(document.body).getPropertyValue('--wv-left').trim() };
}"""


UNDER = """([x, y]) => { const el = document.elementFromPoint(x, y), b = el && el.closest('button[data-lane]');
  return { lane: b ? b.dataset.lane : null, el: el ? el.tagName + (el.id ? '#' + el.id : '') : null,
           scroll: document.getElementById('orbs').scrollTop }; }"""
TAPLOG = """() => { window.__cbTaps = [];
  if (window.__cbTapLog) return; window.__cbTapLog = true;
  for (const t of ['touchstart', 'touchend', 'pointerdown', 'pointerup', 'click'])
    document.addEventListener(t, (e) => { const b = e.target.closest && e.target.closest('button[data-lane]');
      const p = e.changedTouches ? e.changedTouches[0] : e;
      window.__cbTaps.push([t, b ? b.dataset.lane : (e.target.id || e.target.tagName), Math.round(p.clientX),
        Math.round(p.clientY), document.getElementById('orbs').scrollTop, Math.round(performance.now())]); }, true); }"""


def ready(names):
    act = activity()
    return {"type": "ready", "verbose": 1, "wake": names[0], "lanes": names, "lane": names[0],
            "default_lane": names[0], "lane_states": {}, "watching_lanes": [], "waiting": {},
            "waiting_split": {}, "lane_consumed": {}, "liaisons": {}, "teams": {},
            "lane_activity": {"server_epoch": act["server_epoch"], "lanes": act["lanes"]}}


def touch_drag(cdp, page, x, y0, y1, steps=10):
    """A real one-finger drag, through the compositor, so the browser decides what scrolls (CDP touch)."""
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y0}]})
    for i in range(1, steps + 1):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y0 + (y1 - y0) * i / steps}]})
        page.wait_for_timeout(16)
    page.wait_for_timeout(120)   # hold before lifting: a drag, not a fling
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    page.wait_for_timeout(250)


def touch_pinch(cdp, page, x, y, d0, d1, steps=10):
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [
        {"x": x - d0 / 2, "y": y, "id": 1}, {"x": x + d0 / 2, "y": y, "id": 2}]})
    for i in range(1, steps + 1):
        d = d0 + (d1 - d0) * i / steps
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
            {"x": x - d / 2, "y": y, "id": 1}, {"x": x + d / 2, "y": y, "id": 2}]})
        page.wait_for_timeout(16)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    page.wait_for_timeout(250)


def reach(cdp, page, lane, drift):
    """Drag the column with a finger until `lane`'s card is on screen and on top. Returns its state or None.
    Every drag's effect on the page, the repo canvas and the agent canvas goes into `drift`."""
    stuck = 0
    for _ in range(40):
        s = page.evaluate(COLUMN, lane)
        c = s["card"]
        if c and c["on"]:
            return s
        if not c:
            return None
        col = s["col"]
        x, mid = (col["left"] + col["right"]) / 2, (col["top"] + col["bottom"]) / 2
        span = max(30, min(110, (col["bottom"] - col["top"]) * 0.35))
        y0, y1 = (mid + span, mid - span) if c["y"] > mid else (mid - span, mid + span)
        touch_drag(cdp, page, x, y0, y1)
        t = page.evaluate(COLUMN, lane)
        for k in ("page", "cam", "open", "canvas"):
            if t[k] != s[k]:
                drift.append({"lane": lane, k: [s[k], t[k]]})
        stuck = stuck + 1 if abs(t["card"]["y"] - c["y"]) < 1 else 0
        if stuck >= 2:   # the finger moves nothing in the column: unreachable
            return None
    return None


def landscape_column_checks(browser, url_base):
    """THE TREE COLUMN SCROLLS ON A LANDSCAPE PHONE (mizar, 2026-11-07: with many agents up, the lanes below
    the fold could not be reached). JJ's rules: "never cover the agent cards"; magnus: "the open
    canvas must leave the lane row visible and tappable". Real touch through CDP, so the browser decides
    what a finger scrolls. Every lane is a lead here (no liaisons), so every card is a lane he can switch to."""
    for shape, w, h in (("844x390", 844, 390), ("915x412", 915, 412), ("667x375", 667, 375)):
        for n in (6, 11, 16):
            names = STARS[:n]
            ctx = browser.new_context(viewport={"width": w, "height": h}, has_touch=True, is_mobile=True,
                                      device_scale_factor=2)
            page = ctx.new_page()
            errs = []
            # this context's list, bound now: a late error must not land in the next context's
            page.on("pageerror", lambda e, errs=errs: errs.append(str(e)))
            page.goto(url_base + "?mock=fleet", wait_until="load")
            page.wait_for_timeout(600)
            page.evaluate("(m) => window.__voiceTunnel.deliver(m)", ready(names))
            page.wait_for_timeout(700)
            cdp = ctx.new_cdp_session(page)
            tag = f"landscape {shape}, {n} lanes"
            s = page.evaluate(COLUMN, None)
            check(s["wvleft"] not in ("", "0px"), f"{tag}: the tree is the left column", s["wvleft"])
            # 1) every lane reachable by a finger on the column, and a tap there switches to it
            drift, missed, wrong, kept, switched_scrolled = [], [], [], [], [False]
            for lane in names[1:] + names[:1]:   # the first lane last, so the tap is always a real switch
                r = reach(cdp, page, lane, drift)
                if not r:
                    missed.append(lane)
                    continue
                switched_scrolled[0] = switched_scrolled[0] or r["scroll"] > 0
                under = page.evaluate(UNDER, [r["card"]["x"], r["card"]["y"]])
                page.evaluate(TAPLOG)
                page.touchscreen.tap(r["card"]["x"], r["card"]["y"])
                page.wait_for_timeout(200)
                t = page.evaluate(COLUMN, lane)
                if t["live"] != lane:
                    # A rare miss (2 of ~170 taps here, a lower card's tap went to the TOP card,
                    # only in long runs). It has not reproduced since (0 of 324), so when it does, it brings
                    # what was under the finger, the scroll on both sides of the tap, and where each event went.
                    wrong.append({"lane": lane, "went": t["live"], "at": [round(r["card"]["x"]), round(r["card"]["y"])],
                                  "under_before": under, "scroll": [r["scroll"], t["scroll"]],
                                  "events": page.evaluate("() => window.__cbTaps || []")})
                if abs(t["scroll"] - r["scroll"]) > 1:
                    kept.append((lane, r["scroll"], t["scroll"]))
            check(not missed and not wrong, f"C1 {tag}: every lane reachable by scrolling the column, a tap switches to it",
                  f"unreachable {missed}, tap went wrong {wrong}")
            # 2) the column's own scroll moved nothing else
            check(not drift, f"C2 {tag}: scrolling the column moves no page, repo canvas or agent canvas", drift[:3])
            # 5a) a lane switch keeps the column where it was
            # ...and it must have been scrolled when switched, or a column that never moves passes vacuously
            s5 = page.evaluate(COLUMN, None)
            over = s5["scrollH"] > s5["clientH"] + 1
            check(not kept and (not over or switched_scrolled[0]),
                  f"C5 {tag}: the column's scroll survives a lane switch made while it was scrolled",
                  {"moved": kept[:3], "switched_scrolled": switched_scrolled[0], "overflows": over})
            # 2b) the repo canvas's own touch pan and pinch still work, and leave the column alone
            s = page.evaluate(COLUMN, None)
            cx = (s["col"]["right"] + s["stage"]["right"]) / 2
            cy = (s["stage"]["top"] + s["col"]["bottom"]) / 2
            touch_drag(cdp, page, cx, cy - 40, cy + 40)
            t = page.evaluate(COLUMN, None)
            check(t["cam"][1] - s["cam"][1] > 30 and abs(t["scroll"] - s["scroll"]) <= 1 and t["page"] == s["page"],
                  f"C2 {tag}: a drag on the repo canvas still pans it, and only it", {"cam": [s["cam"], t["cam"]],
                  "scroll": [s["scroll"], t["scroll"]]})
            touch_pinch(cdp, page, cx, cy, 40, 120)
            u = page.evaluate(COLUMN, None)
            check(u["cam"][2] > t["cam"][2] * 1.3 and u["page"] == t["page"] and abs(u["scroll"] - t["scroll"]) <= 1,
                  f"C2 {tag}: a pinch on the repo canvas still zooms it, not the page", {"k": [t["cam"][2], u["cam"][2]],
                  "page": [t["page"], u["page"]]})
            # 3) the agent canvas open (it stays open until closed): clear of the column, which still scrolls and taps
            live = page.evaluate(COLUMN, None)["live"]
            page.evaluate("(l) => window.dispatchEvent(new CustomEvent('cb-canvas-show', { detail: { lane: l, action: 'open' } }))", live)
            page.wait_for_timeout(500)
            o = page.evaluate(COLUMN, None)
            check(o["open"] and o["canvas"] and o["canvas"]["left"] >= o["col"]["right"] - 1,
                  f"C3 {tag}: the open agent canvas sits right of the column, never over it",
                  {"canvas": o["canvas"], "col": o["col"]})
            drift3, miss3 = [], []
            for lane in (names[0], names[-1], names[n // 2]):
                r = reach(cdp, page, lane, drift3)
                if not r:
                    miss3.append(lane)
                    continue
                if lane == page.evaluate(COLUMN, None)["live"]:
                    continue
                page.touchscreen.tap(r["card"]["x"], r["card"]["y"])
                page.wait_for_timeout(250)
                t = page.evaluate(COLUMN, lane)
                if t["live"] != lane or not t["open"]:
                    miss3.append((lane, t["live"], t["open"]))
            check(not miss3 and not drift3, f"C3 {tag}: with the agent canvas open the column still scrolls and taps, "
                  "and the canvas stays open", {"missed": miss3, "drift": drift3[:3]})
            if SHOTS and n == 16:
                page.screenshot(path=os.path.join(SHOTS, f"column-{shape}-{n}-open.png"))
            page.evaluate("() => window.dispatchEvent(new CustomEvent('cb-canvas-show', "
                          "{ detail: { lane: window.__voiceTunnel.laneOrbs.rows.find(r => r.live).name, action: 'close' } }))")
            page.wait_for_timeout(300)
            # 5b) the column's scroll survives the UI frame reloading (canvasstays.py L pushes a real one)
            r = reach(cdp, page, names[-1], [])
            before = page.evaluate(COLUMN, names[-1])
            if SHOTS and n == 16:
                page.screenshot(path=os.path.join(SHOTS, f"column-{shape}-{n}.png"))
            page.reload(wait_until="load")
            page.wait_for_timeout(600)
            page.evaluate("(m) => window.__voiceTunnel.deliver(m)", ready(names))
            page.wait_for_timeout(700)
            after = page.evaluate(COLUMN, names[-1])
            need = before["scrollH"] > before["clientH"] + 1
            check(bool(r) and (not need or before["scroll"] > 0) and abs(after["scroll"] - before["scroll"]) <= 1,
                  f"C5 {tag}: the column's scroll survives the page reloading",
                  {"before": before["scroll"], "after": after["scroll"], "overflows": need})
            check(not errs, f"{tag}: no page errors", "; ".join(errs[:3]))
            ctx.close()


UNCHANGED = """() => {
  const st = document.getElementById('stage').getBoundingClientRect();
  return [...document.querySelectorAll('#orbs .laneorb')].filter(e => getComputedStyle(e).display !== 'none').map(e => {
    const r = e.getBoundingClientRect();
    return [e.dataset.lane, Math.round(r.left - st.left), Math.round(r.top - st.top), Math.round(r.width), Math.round(r.height)]; });
}"""


def unchanged_checks(browser, url_base):
    """Desktop and a portrait phone must not move: every card where it was. The card boxes go to
    unchanged-<shape>.json beside the shots, to compare a run on main with one on the branch."""
    for shape, w, h in (("desktop-1440x900", 1440, 900), ("portrait-390x844", 390, 844)):
        ctx = browser.new_context(viewport={"width": w, "height": h})
        page = ctx.new_page()
        page.goto(url_base + "?mock=workview", wait_until="load")
        page.wait_for_timeout(900)
        boxes = page.evaluate(UNCHANGED)
        o = page.evaluate("() => { const e = document.getElementById('orbs'); return [e.scrollTop, e.scrollHeight - e.clientHeight]; }")
        check(len(boxes) == 12 and o[0] == 0, f"{shape}: all twelve agents placed, nothing scrolled", {"n": len(boxes), "scroll": o})
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, f"unchanged-{shape}.png"))
            pathlib.Path(SHOTS, f"unchanged-{shape}.json").write_text(json.dumps(boxes, indent=0), encoding="utf-8")
        ctx.close()


VIEWS_STATE = """() => { const c = document.getElementById('fleetcanvas'), d = window.__voiceTunnel;
  let inked = 0;
  try { const t = document.createElement('canvas'); t.width = c.width; t.height = c.height;
        const x = t.getContext('2d'); x.drawImage(c, 0, 0);
        const px = x.getImageData(0, 0, t.width, t.height).data;
        for (let i = 3; i < px.length; i += 4) if (px[i]) inked++; } catch (_) { inked = -1; }
  const f = document.querySelector('#colony iframe'), w = f && f.contentWindow;
  return { open: document.body.classList.contains('canvasopen'), colony: document.body.classList.contains('colony'),
           draws: Object.assign({}, d.viewDraws || {}), frames: d.fleetFrames || 0, inked, tni: w && w.__cbHeard ? w.__cbHeard.slice() : null }; }"""
# what the colony frame is told (pause / resume), heard inside it: the frame is a 404 page on this static server, so
# a listener is put in it once it has loaded
TNI_EARS = """() => { const f = document.querySelector('#colony iframe'), w = f && f.contentWindow;
  if (!w || w.__cbHeard) return !!w; w.__cbHeard = [];
  w.addEventListener('message', (e) => { if (e.data && e.data.tni) w.__cbHeard.push(e.data.tni); }); return true; }"""
# the canvas opened the way an agent's `canvas open` does, on whichever lane is live
OPEN_CANVAS = """() => { for (const b of document.querySelectorAll('button[data-lane]')) {
    window.dispatchEvent(new CustomEvent('cb-canvas-show', { detail: { lane: b.dataset.lane, action: 'open' } }));
    if (document.body.classList.contains('canvasopen')) return b.dataset.lane; } return null; }"""
CLOSE_CANVAS = "() => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); }"


def views_checks(browser, url_base):
    """A VIEW THAT IS NOT SHOWN DRAWS NOTHING (`viewShown` in index.html). JJ, on the phone app: with the colony picked,
    opening the canvas showed the sunflower rendering underneath (its lines to the agent dots) and the frames
    flickered; then: "I would like to make sure that the same is not happening with the tree". The sunflower drew at
    the full frame rate on the colony tab, only hidden by CSS that stopped matching once the canvas opened. Every tab
    (sunflower ², tree, colony), the canvas closed and open, phone and desktop: over 1.5 s, the page's own count of
    each repo view's frames (`diag.viewDraws`) moves only for the view shown, the colony is told to pause whenever it
    isn't shown, and nothing is left on the hidden canvas on the colony tab. The shown view drawing is the control."""
    for vw, vh, shape in ((390, 844, "phone"), (1440, 900, "desktop")):
        for tab in ("gatherer", "tree", "colony"):
            ctx = browser.new_context(viewport={"width": vw, "height": vh})
            ctx.add_init_script(f"localStorage.setItem('command-bridge.repoLayout', '{tab}');")
            page = ctx.new_page()
            console = []
            page.on("pageerror", lambda e, console=console: console.append(str(e)))
            page.goto(url_base + "?mock=fleet", wait_until="load")
            page.wait_for_timeout(600)
            page.evaluate("(m) => window.__voiceTunnel.deliver(m)", activity())
            page.wait_for_timeout(800)
            if tab == "colony":
                check(page.evaluate(TNI_EARS), f"{shape} {tab}: (fixture) the colony frame is there to listen in")
            for state in ("closed", "open", "closed again"):
                if state == "open":
                    lane = page.evaluate(OPEN_CANVAS)
                    check(lane is not None, f"{shape} {tab}: (fixture) the canvas opens on lane {lane}")
                elif state == "closed again":
                    page.evaluate(CLOSE_CANVAS)
                page.wait_for_timeout(400)
                a = page.evaluate(VIEWS_STATE)
                page.wait_for_timeout(1500)
                b = page.evaluate(VIEWS_STATE)
                # (every key the page counts under: a frame of the repo view counted under anything but the view
                # shown, the open canvas included, is a hidden view drawing)
                keys = set(a["draws"]) | set(b["draws"]) | {"gatherer", "tree"}
                moved = {v: b["draws"].get(v, 0) - a["draws"].get(v, 0) for v in keys}
                check(b["open"] == (state == "open"), f"{shape} {tab} {state}: (fixture) the canvas is {state.split()[0]}")
                shown = "canvas" if state == "open" else tab
                hidden = {v: n for v, n in moved.items() if n and not (v == shown and v in ("gatherer", "tree"))}
                check(not hidden, f"{shape} {tab} {state}: no hidden view draws a frame", json.dumps(hidden))
                if shown in ("gatherer", "tree"):
                    check(moved[shown] > 0, f"{shape} {tab} {state}: (control) the view shown draws", json.dumps(moved))
                if shown == "colony":
                    # (its canvas hidden under TNI: no frame at all, not even the agent tree's, and nothing left on it)
                    check(b["frames"] == a["frames"], f"{shape} {tab} {state}: the hidden canvas asks for no frame",
                          f"{b['frames'] - a['frames']} frames")
                    check(b["inked"] == 0, f"{shape} {tab} {state}: nothing left on the hidden canvas",
                          f"{b['inked']} inked pixels")
                if tab == "colony":
                    told = (b["tni"] or [])[-1:] or ["nothing"]
                    want = "resume" if shown == "colony" else "pause"
                    check(told[0] == want or (want == "resume" and told[0] == "nothing"),
                          f"{shape} {tab} {state}: the colony was last told {want}", json.dumps(b["tni"]))
                if SHOTS:
                    page.screenshot(path=os.path.join(SHOTS, f"repotree-views-{shape}-{tab}-{state.replace(' ', '-')}.png"))
            check(not console, f"{shape} {tab}: no page errors", "; ".join(console[:3]))
            ctx.close()


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(json.dumps({"error": "playwright is not installed", "code": "no_playwright",
                          "remedy": "python -m pip install playwright && python -m playwright install chromium"}))
        return 2
    try:     # BELOW_NORMAL, inherited by the browser: this is JJ's working machine (as canvasstays.py)
        import ctypes
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)  # type: ignore[attr-defined]
    except AttributeError:
        pass
    before = listeners(DEFAULT_PORT)
    httpd, port = serve(WEB)
    url = f"http://127.0.0.1:{port}/index.html?mock=fleet"
    with sync_playwright() as p:
        browser = browser_low.launch(p)
        if "--views" in sys.argv:   # only: a view that is not shown draws nothing
            if SHOTS:
                os.makedirs(SHOTS, exist_ok=True)
            views_checks(browser, f"http://127.0.0.1:{port}/index.html")
            browser.close()
            httpd.shutdown()
            print("ALL PASS" if not fails else f"{len(fails)} FAILURES")
            return 0 if not fails else 1
        if "--column" in sys.argv:   # only the landscape tree column and the unchanged layouts
            if SHOTS:
                os.makedirs(SHOTS, exist_ok=True)
            landscape_column_checks(browser, f"http://127.0.0.1:{port}/index.html")
            unchanged_checks(browser, f"http://127.0.0.1:{port}/index.html")
            browser.close()
            httpd.shutdown()
            print("ALL PASS" if not fails else f"{len(fails)} FAILURES")
            return 0 if not fails else 1
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        console = []
        page.on("pageerror", lambda e: console.append(str(e)))
        page.goto(url, wait_until="load")
        page.wait_for_timeout(600)

        print("--- AC1: the pure layout, swept over fixtures ---------------------------------------")
        layouts = {}
        for name, (repo, items) in FIXTURES.items():
            L = page.evaluate("([r, it]) => window.__voiceTunnel.fleetTreeLayout(r, it)", [repo, items])
            layouts[name] = L
            found = problems(name, items, L)
            folders = [n for n in (L or {}).get("nodes", []) if n["kind"] == "folder"]
            gaps = ",".join(f"{g:.0f}" for g in (L or {}).get("gaps", []))
            check(not found, f"{name}: {len(items)} files, {len(folders)} folders, every claim holds "
                             f"(level gaps {gaps})", "; ".join(found[:6]))
        v7 = layouts["mock-v7"]
        chain = [n["name"] for n in v7["nodes"] if n["kind"] == "folder" and "/" in n["name"]]
        check("java/dev/commandbridge/companion" in chain,
              "mock-v7: the single-folder chain collapses to java/dev/commandbridge/companion", str(chain))
        src = layouts["all-under-src"]
        check(any(n["kind"] == "folder" and n["name"] == "src" and n["depth"] == 1 for n in src["nodes"]),
              "all-under-src: the root is the repo, src/ is a folder under it")
        w = v7["bbox"]["x1"] - v7["bbox"]["x0"]
        check(w < 260, f"mock-v7: the tree is compact ({w:.0f} world px across for 16 files; first cut 256)")
        fl = layouts["flat-80"]["gaps"][0]
        check(fl < 120, f"flat-80: 80 files on one ring stagger into rows (radius {fl:.0f}; one circle would be 333)")
        lv = layouts["live-command-bridge"]
        lr = max(math.hypot(n["x"], n["y"]) for n in lv["nodes"])
        # 743 was the first cut's radius on this data (step 124/level), 478 after the first tightening;
        # with per-ring rows it is ~371. The bar holds the gain, and a runaway ring (3447) fails it 8x.
        check(lr < 420, f"live-command-bridge: radius {lr:.0f} for 118 files (first cut: 743)",
              f"gaps {[round(g) for g in lv['gaps']]}")

        print()
        print("--- AC2: the negative control — doctored layouts must be reported -------------------")
        for what, bad in doctored(v7).items():
            found = problems("mock-v7", FIXTURES["mock-v7"][1], bad)
            check(bool(found), f"doctored ({what}) is caught", found[0] if found else "NOT CAUGHT")

        print()
        print("--- AC3: the real page and its toggle -----------------------------------------------")
        s = page.evaluate(STATE)
        check(s["visible"], "the toggle is on screen on the repo canvas", json.dumps(s["box"]))
        # `sunflower ²` (mode "gatherer") since the old `sunflower` tab was retired (JJ)
        check(s["mode"] == "gatherer" and s["pressed"] == ["gatherer"],
              "sunflower ² is the default, and the only option pressed", f"{s['mode']} {s['pressed']}")
        check(s["box"] and s["box"]["r"] <= s["vw"] and s["box"]["btm"] <= s["vh"] - 34,
              "the toggle sits inside the stage, clear of the agent-state strip", json.dumps(s["box"]))
        page.evaluate("(m) => window.__voiceTunnel.deliver(m)", activity())
        page.wait_for_timeout(300)
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True)
            page.screenshot(path=os.path.join(SHOTS, "repotree-sunflower.png"))
        page.click("#repolayout button[data-mode=tree]")
        page.wait_for_timeout(1500)
        s = page.evaluate(STATE)
        check(s["mode"] == "tree" and s["pressed"] == ["tree"], "a click on tree switches the layout",
              f"{s['mode']} {s['pressed']}")
        check(s["stored"] == "tree", "the pick is remembered in localStorage", str(s["stored"]))
        check(s["treed"] == s["repos"] and s["repos"] >= 3, f"every repo box has a tree ({s['treed']}/{s['repos']})")
        check(s["filesInTree"] > 0 and s["seatedTree"] == s["filesInTree"],
              f"every file dot sits on its tree seat ({s['seatedTree']}/{s['filesInTree']})")
        check(s["sh"] <= s["vh"] + 1 and s["sw"] <= s["vw"] + 1, "desktop: the page does not overflow (layout.py's claim)",
              f"{s['sw']}x{s['sh']} in {s['vw']}x{s['vh']}")
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, "repotree-tree.png"))
        hover_checks(page)
        retention_checks(page)
        page.reload(wait_until="load")
        page.wait_for_timeout(600)
        s = page.evaluate(STATE)
        check(s["mode"] == "tree" and s["pressed"] == ["tree"], "the pick survives a reload", s["mode"])
        page.click("#repolayout button[data-mode=gatherer]")
        page.wait_for_timeout(300)
        s = page.evaluate(STATE)
        check(s["mode"] == "gatherer" and s["treed"] == 0 and s["stored"] == "gatherer",
              "and back to sunflower ²: no box keeps a tree")
        check(not console, "no page errors", "; ".join(console[:3]))
        ctx.close()

        # Storage that THROWS (a private window, blocked site data): default, and the toggle still works.
        # Only THIS feature's key throws: older page code reads other keys unguarded, so throwing on every
        # key would kill the page before this feature ran and measure something else.
        ctx = browser.new_context(viewport={"width": 412, "height": 915})
        ctx.add_init_script("""(() => { const K = 'command-bridge.repoLayout';
          const g = Storage.prototype.getItem, s = Storage.prototype.setItem;
          Storage.prototype.getItem = function (k) { if (k === K) throw new DOMException('blocked', 'SecurityError'); return g.call(this, k); };
          Storage.prototype.setItem = function (k, v) { if (k === K) throw new DOMException('blocked', 'SecurityError'); return s.call(this, k, v); };
        })();""")
        page = ctx.new_page()
        console = []
        page.on("pageerror", lambda e: console.append(str(e)))
        page.goto(url, wait_until="load")
        page.wait_for_timeout(600)
        s = page.evaluate(STATE)
        check(s["stored"] == "THROWS", "(fixture) localStorage really throws in this context")
        check(s["mode"] == "gatherer" and s["visible"], "throwing storage: the page renders, sunflower ², toggle shown")
        page.click("#repolayout button[data-mode=tree]")
        page.wait_for_timeout(500)
        s = page.evaluate(STATE)
        check(s["mode"] == "tree" and s["treed"] == s["repos"], "throwing storage: the toggle still switches to tree")
        check(s["box"] and s["box"]["r"] <= s["vw"], "phone width: the toggle is inside the viewport", json.dumps(s["box"]))
        check(s["sh"] <= s["vh"] + 1 and s["sw"] <= s["vw"] + 1, "phone: the page does not overflow (layout.py's claim)",
              f"{s['sw']}x{s['sh']} in {s['vw']}x{s['vh']}")
        check(not console, "no page errors with throwing storage", "; ".join(console[:3]))
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, "repotree-phone-tree.png"))
        ctx.close()

        print()
        print("--- the work view on a phone: the tree as dots in the top bar (2026-10-28) ---------")
        phone_band_checks(browser, f"http://127.0.0.1:{port}/index.html")

        print()
        print("--- a view that is not shown draws nothing, every tab, the canvas open or closed (2026-12-05)")
        views_checks(browser, f"http://127.0.0.1:{port}/index.html")

        print()
        print("--- the tree column on a landscape phone scrolls (2026-11-07) ----------------------")
        landscape_column_checks(browser, f"http://127.0.0.1:{port}/index.html")
        unchanged_checks(browser, f"http://127.0.0.1:{port}/index.html")
        browser.close()
    httpd.shutdown()

    print()
    print("--- AC4: no command-bridge server was started ---------------------------------------")
    check(listeners(DEFAULT_PORT) == before, f"the listeners on {DEFAULT_PORT} are unchanged", str(sorted(before)))
    check(not tunnel_children(), "no command-bridge child process was spawned")
    print()
    print("ALL PASS" if not fails else f"{len(fails)} FAILURES")
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
