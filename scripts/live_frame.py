"""A live frame from start to his screen in three commands (the frame-apps card: "these frames, these apps ... built
quickly"). Each step is the code map's, made general, so a new frame starts where the code map ended:

    python scripts/live_frame.py new <name> <source dir>
        Copy scripts/live_template/ (live.json, action.py, index.html, test_frame.py, source.example.json) into
        <source dir>, named. Write `view` in action.py and `drawBody` in index.html; the channel, the protocol, the
        no-clock rule and the refusal are already done.

    python scripts/live_frame.py shot <source dir> <fixture.json> <out dir> [--size 1200x800]
        The page drawn with no CB server: a file:// harness posts <fixture.json> (the `state` view() would give, on
        GENERATED data only; for a frame `frame ship` built, the board its app.py printed as `data`) as CB's
        cb-live-data, with the size as its viewport, and writes page.png. It measures, in the page, what a look by eye
        misses: the size the page reports, its smallest visible text, text cut off by its box, text squeezed a letter
        or two a line (`too_narrow`), and the script errors the page posts up (cb-live-error). A browser run: ask for the slot first. The browser runs below normal, GPU
        process included (browser_low).

    python scripts/live_frame.py deploy <source dir> <lane> <source.json> [--session main]
        Copy the frame (no tests, no example) into <lane>'s canvas folder as <name>.live, write its source.json,
        `command-bridge live trust` it and run its first refresh. Prints the trust digest and the refresh result.

The frame's own tests: python -m pytest <source dir>/test_frame.py -q (protocol, no clock, refusal, manifest rules, the
page script parses, text only through textContent).
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "scripts" / "live_template"
FRAME_FILES = ("live.json", "action.py", "index.html")
"""What a frame needs at runtime; everything else in the source dir (tests, examples, fixtures) stays out of the lane."""
CB = REPO / "bin" / ("command-bridge.cmd" if sys.platform == "win32" else "command-bridge")


def new(name: str, dest: Path) -> list[str]:
    """The template copied into `dest`, `__NAME__` replaced with `name`. Refuses to write over an existing frame."""
    if dest.exists() and any(dest.iterdir()):
        raise SystemExit(f"{dest} is not empty: a new frame goes in a new folder")
    dest.mkdir(parents=True, exist_ok=True)
    written = []
    for f in sorted(TEMPLATE.iterdir()):
        if f.is_file() and f.suffix in (".json", ".py", ".html"):
            (dest / f.name).write_text(f.read_text(encoding="utf-8").replace("__NAME__", name), encoding="utf-8")
            written.append(f.name)
    return written


HARNESS = """<!doctype html><html><body style="margin:0;background:#0d1117">
<iframe id="f" src="%s" style="border:0;width:%dpx;height:%dpx"></iframe>
<script>
const data = %s;
window.sized = null; window.errors = [];
addEventListener("message", (e) => {
  if (!e.data) return;
  if (e.data.type === "cb-live-size") window.sized = e.data;
  if (e.data.type === "cb-live-error") window.errors.push(String(e.data.message));
});
// only postMessage crosses into the frame: a file:// page is its own origin, so its window can't be listened to
document.getElementById("f").addEventListener("load", () => {
  document.getElementById("f").contentWindow.postMessage(
      {type: "cb-live-data", data, version: 1, viewport: {width: %d, height: %d}}, "*");
});
</script></body></html>"""

MEASURE = """() => {
  const vis = [...document.querySelectorAll('body *')].filter(e => e.offsetWidth > 0 && e.offsetHeight > 0
      && [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()));
  const sizes = vis.map(e => parseFloat(getComputedStyle(e).fontSize));
  const cut = vis.filter(e => getComputedStyle(e).overflow !== 'visible' && e.scrollWidth > e.clientWidth + 1)
      .map(e => e.textContent.trim().slice(0, 40));
  // text wrapped a letter or two a line: three lines or more, under four letters a line. Nothing is cut, so cut_off
  // missed it: five board columns in a phone's width read "cut_off: []" one letter per line. Lines are the drawn
  // height over the line height; a short name on one line is never counted, however narrow its box.
  const narrow = vis.filter(e => { const cs = getComputedStyle(e), fs = parseFloat(cs.fontSize) || 1;
      const lh = parseFloat(cs.lineHeight) || fs * 1.3, lines = Math.round(e.getBoundingClientRect().height / lh);
      return lines >= 3 && e.textContent.trim().length / lines < 4; })
      .map(e => e.textContent.trim().slice(0, 40));
  return { smallest_text_px: sizes.length ? Math.min(...sizes) : null, text_elements: vis.length, cut_off: cut.slice(0, 10),
           too_narrow: narrow.slice(0, 10) };
}"""


def inline_json(data) -> str:
    """`data` as JSON safe inside an inline <script>: a "</script>" in its text (a frame showing code, say) would end the
    script there and the page would never get its data. "<\\/" is the same string to JSON and to JS."""
    return json.dumps(data).replace("</", "<\\/")


def harness_data(src: Path, data):
    """What the harness hands the page as cb-live-data, as CB would: the `data` its script printed. A template frame's
    script prints {state: ...} and its fixture is the state alone, so that is wrapped. A frame `frame ship` generated
    (its spec.json beside it) prints the board itself, so its fixture goes as it is: wrapped, the page found no board
    and never drew, and every shot of one timed out."""
    if (src / "spec.json").is_file():
        return data
    return data if isinstance(data, dict) and "state" in data else {"state": data}


def shot(src: Path, fixture: Path, out: Path, w: int, h: int) -> dict:
    from playwright.sync_api import sync_playwright
    sys.path.insert(0, str(REPO / "scripts"))
    import browser_low  # every Chromium a CB script launches stays below normal, its GPU process too
    out.mkdir(parents=True, exist_ok=True)
    data = harness_data(src, json.loads(fixture.read_text(encoding="utf-8")))
    with tempfile.TemporaryDirectory() as tmp:
        harness = Path(tmp) / "harness.html"
        harness.write_text(HARNESS % ((src / "index.html").as_uri(), w, h, inline_json(data), w, h), encoding="utf-8")
        with sync_playwright() as p:
            browser = browser_low.launch(p)
            try:
                page = browser.new_page(viewport={"width": w, "height": h})
                page.goto(harness.as_uri())
                page.wait_for_function("window.sized", timeout=10000)   # truthy: a harness that never ran stays falsy
                result = {"sized": page.evaluate("window.sized"), "errors": page.evaluate("window.errors"),
                          **page.frame_locator("#f").locator("body").evaluate(MEASURE)}
                page.screenshot(path=str(out / "page.png"))
                page.close()
            finally:
                browser.close()
    return {**result, "png": str(out / "page.png")}


def canvas_dir(session: str) -> Path:
    """`<CB's session dir>/<session>.canvas`, as the server and `live trust` resolve it (config.session_dir)."""
    sys.path.insert(0, str(REPO))
    from command_bridge import config
    return Path(config.session_dir()) / f"{session}.canvas"


def deploy(src: Path, lane: str, source: Path, session: str, lanes_dir: Path | None = None,
           cb: Path = CB) -> dict:
    """Copy the frame into the lane's canvas folder, write its source.json, trust it, run its first refresh. The canvas
    folder is CB's own (config.session_dir(): COMMAND_BRIDGE_DIR, else its home), never this script's checkout, so a
    deploy from a worktree lands where `live trust` looks. A source.json that isn't JSON is refused before any file is
    written, so a refused deploy leaves no half-made .live folder."""
    name = src.name
    json.loads(source.read_text(encoding="utf-8"))    # a broken source.json is refused before anything is written
    folder = (lanes_dir or canvas_dir(session)) / lane / f"{name}.live"
    folder.mkdir(parents=True, exist_ok=True)
    for f in FRAME_FILES:
        shutil.copyfile(src / f, folder / f)
    extra = [p.name for p in src.iterdir() if p.is_file() and p.suffix == ".py" and p.name not in FRAME_FILES
             and not p.name.startswith("test_")]
    for f in extra:                                   # modules the action imports, beside it
        shutil.copyfile(src / f, folder / f)
    shutil.copyfile(source, folder / "source.json")

    def cbrun(*args: str) -> dict:
        r = subprocess.run([str(cb), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
        try:
            return json.loads(r.stdout)
        except ValueError:
            return {"error": (r.stdout or r.stderr).strip()[:400], "exit": r.returncode}
    trusted = cbrun("live", "trust", name, "--lane", lane, "--session", session)
    first = cbrun("live", "act", name, "refresh", "--lane", lane, "--session", session) if trusted.get("trusted") else {}
    return {"folder": str(folder), "files": sorted(FRAME_FILES + tuple(extra)) + ["source.json"], "trust": trusted,
            "refresh": {k: first.get(k) for k in ("ok", "version", "changed", "error")}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="live_frame.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new")
    n.add_argument("name")
    n.add_argument("dest", type=Path)
    s = sub.add_parser("shot")
    s.add_argument("src", type=Path)
    s.add_argument("fixture", type=Path)
    s.add_argument("out", type=Path)
    s.add_argument("--size", default="1200x800")
    d = sub.add_parser("deploy")
    d.add_argument("src", type=Path)
    d.add_argument("lane")
    d.add_argument("source", type=Path)
    d.add_argument("--session", default="main")
    a = ap.parse_args(argv)
    if a.cmd == "new":
        out = {"written": new(a.name, a.dest), "dest": str(a.dest)}
    elif a.cmd == "shot":
        w, h = (int(x) for x in a.size.lower().split("x"))
        out = shot(a.src, a.fixture, a.out, w, h)
    else:
        out = deploy(a.src, a.lane, a.source, a.session)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
