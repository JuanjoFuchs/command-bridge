"""Shoot the code map's page on GENERATED data, with no Command Bridge server: a file:// harness loads index.html in an
iframe and posts it the map of demo_repo, as CB would ({type: cb-live-data, data, version}); then a full shot, and
one zoomed into a minimap so its code can be read. A browser run: ask for the slot first.

    python scripts/codemap/shot.py <out dir>        # writes map.png, zoom.png, and prints the page's reported size
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))     # scripts/, for browser_low: every CB browser launch goes through it

import browser_low  # noqa: E402
import codemap  # noqa: E402
import demo_repo  # noqa: E402

HARNESS = """<!doctype html><html><body style="margin:0;background:#0d1117">
<iframe id="f" src="%s" style="border:0;width:%dpx;height:%dpx"></iframe>
<script>
const data = %s;
window.sized = null;
addEventListener("message", (e) => { if (e.data && e.data.type === "cb-live-size") window.sized = e.data; });
document.getElementById("f").addEventListener("load", () => {
  document.getElementById("f").contentWindow.postMessage({type: "cb-live-data", data, version: 1}, "*");
});
</script></body></html>"""


CHECKS = """() => [...document.querySelectorAll('.cm-col')].map(col => {
  const body = col.querySelector('.cm-body').getBoundingClientRect();
  const ticks = [...col.querySelectorAll('.cm-tick, .cm-size')].map(t => t.getBoundingClientRect().bottom);
  return { name: col.querySelector('.cm-name').textContent,
           marker_clear_px: Math.round((body.top - Math.max(...ticks)) * 10) / 10,
           body_h: Math.round(col.getBoundingClientRect().bottom - body.top) };
})"""
"""Per column, measured in the page: how far the change-marker bar's lowest tick sits above the first code line (must
be >= 0), and the body's height (a short file must not draw as a strip)."""


FILL = """() => {
  const cols = [...document.querySelectorAll('.cm-col')].map(c => c.getBoundingClientRect());
  const right = Math.max(...cols.map(r => r.right)), bottom = Math.max(...cols.map(r => r.bottom));
  return { scale: window.cmScale, width_used: Math.round(100 * right / innerWidth),
           height_used: Math.round(100 * bottom / innerHeight) };
}"""
"""How much of the frame the minimaps use, in percent of its width and height, and the scale the page chose."""


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    out.mkdir(parents=True, exist_ok=True)
    from playwright.sync_api import sync_playwright
    with tempfile.TemporaryDirectory() as tmp:
        paths, started = demo_repo.make(Path(tmp) / "shop-repo")
        state = {"lane": "lane-a", "commit": "", "lanes": ["lane-a", "lane-b"], **codemap.build(paths, started)}
        page_url = (HERE / "index.html").as_uri()
        w, h = 1400, 900
        harness = Path(tmp) / "harness.html"
        harness.write_text(HARNESS % (page_url, w, h, json.dumps({"state": state}).replace("</", "<\\/")), encoding="utf-8")
        with sync_playwright() as p:
            # The shared launcher: the whole browser tree below normal for its life, Chrome's own raise of its GPU
            # process caught (its own one-shot lowering missed a later raise).
            browser = browser_low.launch(p)
            try:
                page = browser.new_page(viewport={"width": w, "height": h})
                page.goto(harness.as_uri())
                page.wait_for_function("window.sized", timeout=10000)
                sized = page.evaluate("window.sized")
                checks = page.frame_locator("#f").locator("body").evaluate(CHECKS)
                fill = page.frame_locator("#f").locator("body").evaluate(FILL)
                page.screenshot(path=str(out / "map.png"))
                frame = page.frame_locator("#f")
                col = frame.locator(".cm-col").nth(1)
                box = col.bounding_box()
                if box:
                    page.set_viewport_size({"width": w, "height": h})
                    # the same frame size (so the page fits as it does on the canvas), drawn at 4x, clipped to the top
                    # of one minimap inside the viewport
                    zoom = browser.new_page(viewport={"width": w, "height": h}, device_scale_factor=4)
                    zoom.goto(harness.as_uri())
                    zoom.wait_for_function("window.sized", timeout=10000)
                    zbox = zoom.frame_locator("#f").locator(".cm-col").nth(1).bounding_box()
                    if zbox:
                        x, y = max(0.0, zbox["x"]), max(0.0, zbox["y"])
                        zoom.screenshot(path=str(out / "zoom.png"),
                                        clip={"x": x, "y": y, "width": max(1.0, min(zbox["width"], 300, w - x)),
                                              "height": max(1.0, min(zbox["height"], 300, h - y))})
                    zoom.close()
                page.close()
            finally:
                browser.close()
    print(json.dumps({"sized": sized, "checks": checks, "fill": fill, "map": str(out / "map.png"), "zoom": str(out / "zoom.png"),
                      "files": sum(len(r["files"]) for r in state["repos"]),
                      "links": sum(len(r["links"]) for r in state["repos"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
