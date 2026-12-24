"""Will this frame be refused on a phone? Asked before a lead shows it, with no phone and no live server.

    <python with playwright> scripts/phone_fit.py FRAME [FRAME ...] [--view 360x740 ...] [--shots DIR]

FRAME is a frame file as it would sit in a lane folder (.html .svg .mmd .md .txt .vl.json .anim.html or a picture; not a
.live folder). Each is drawn by the real canvas page in a headless browser whose canvas is exactly `--view` (default a
common phone's, 360x740; repeat it for more sizes), in the light theme and then the dark one. The verdict is the server's own,
the function that refuses a `say --show`. For each it prints the smallest text, the height in canvas heights (tall_x), the
worst text contrast and the verdict. `advice` lines are what the server would only mention.

Exit 0: none would be refused. Exit 1: at least one would, or the page never measured it, which is no pass. Exit 2: a file
that can't be read as a frame, or a bad size.

ISOLATED: its own folder and a free port on this machine only; the live server and your lane are not touched. Pictures a
frame names that lie beside it are copied along. One browser run: ask for the heavy slot when the team shares one.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
VIEW = "360x740"
LANE = "fit"
THEMES = ("light", "dark")
MEASURE_S = 20.0
"""How long the page gets to measure one frame in one theme."""
STEADY_S = 1.0
"""How long a reading must stay the same to count: a font or a picture still loading moves it."""


def size(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{2,5})x(\d{2,5})", text.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError(f"a size is WIDTHxHEIGHT, like {VIEW}, not {text!r}")
    return int(m[1]), int(m[2])


def isolate(folder: str) -> None:
    """Before command_bridge is imported: none of this machine's settings, and sessions in `folder`."""
    for k in [k for k in os.environ if k.startswith("COMMAND_BRIDGE_")]:
        del os.environ[k]
    os.environ.update(COMMAND_BRIDGE_DIR=folder, COMMAND_BRIDGE_ENV_FILE=os.path.join(folder, "none.env"))


class Canvas:
    """The canvas routes alone, on a free loopback port: no voice, no models."""

    def __init__(self) -> None:
        from aiohttp import web

        from command_bridge.canvas import aio
        self.loop = asyncio.new_event_loop()
        up = threading.Event()

        async def boot() -> None:
            app = web.Application()
            aio.setup(app)
            self.runner = web.AppRunner(app)
            await self.runner.setup()
            await web.TCPSite(self.runner, "127.0.0.1", 0).start()
            self.url = "http://127.0.0.1:%d" % self.runner.addresses[0][1]
            aio.init_canvas(fresh=True, follow=False)
            up.set()
        self.thread = threading.Thread(target=lambda: (self.loop.run_until_complete(boot()), self.loop.run_forever()),
                                       daemon=True)
        self.thread.start()
        if not up.wait(20):
            raise SystemExit("the canvas did not start")

    def status(self) -> dict[str, Any]:
        with urllib.request.urlopen(f"{self.url}/canvas/status?lane={LANE}", timeout=20) as r:
            return json.loads(r.read())

    def post(self, path: str, body: dict[str, Any]) -> None:
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).close()

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


def beside(frame: Path) -> list[Path]:
    """The files next to the frame that its text names: a picture it shows."""
    try:
        text = frame.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return [p for p in frame.parent.iterdir() if p.is_file() and p != frame and p.name in text]


def row_of(status: dict[str, Any], fid: str) -> dict[str, Any] | None:
    return next((f for f in (status.get("lanes") or {}).get(LANE) or [] if f.get("id") == fid), None)


def measured(row: dict[str, Any] | None) -> bool:
    """Has the page said anything about it? Its shape comes with every reading, a frame with no text included."""
    return bool(row and (row.get("render_error") or isinstance(row.get("tall_x"), (int, float))))


def judge(cv: Canvas, fid: str) -> dict[str, Any]:
    """Wait for a reading that has stopped moving, then the server's verdict on it."""
    from command_bridge import cli
    end, last, since = time.monotonic() + MEASURE_S, None, 0.0
    while time.monotonic() < end:
        status = cv.status()
        row = row_of(status, fid)
        verdict = cli._frame_gate(status, LANE, about=fid)
        now = {k: v for k, v in (row or {}).items() if k != "updated_s"}
        if now != last or not measured(row) or (verdict or {}).get("wait"):
            last, since = now, time.monotonic()
        elif time.monotonic() - since >= STEADY_S:
            advice = [{k: v for k, v in i.items() if k not in ("id", "file")}
                      for i in cli._canvas_issues(status, LANE) if i.get("id") == fid]
            return {"row": row, "refusal": verdict, "advice": advice[0] if advice and not verdict else {}}
        time.sleep(0.2)
    return {"row": last or {}, "refusal": {"reason": "not_measured", "error": f"the page gave no steady reading of it in "
                                           f"{MEASURE_S:g} s, so nothing is known"}, "advice": {}}


def check(cv: Canvas, browser: Any, frame: Path, view: tuple[int, int], theme: str, shots: Path | None) -> dict[str, Any]:
    from command_bridge.canvas import folder, server
    fid = folder.frame_id(frame.name)
    lane = server.state().store.lane_dir(LANE)
    shutil.rmtree(lane, ignore_errors=True)
    lane.mkdir(parents=True)
    for p in beside(frame):
        shutil.copy2(p, lane / p.name)
    end = time.monotonic() + 10
    while row_of(cv.status(), fid) and time.monotonic() < end:      # (the last theme's copy is gone from the canvas)
        time.sleep(0.1)
    shutil.copy2(frame, lane / frame.name)
    while not row_of(cv.status(), fid) and time.monotonic() < end:
        time.sleep(0.1)
    page = browser.new_page(viewport={"width": view[0], "height": view[1]}, color_scheme=theme)
    try:
        server.set_live(LANE)
        page.goto(f"{cv.url}/canvas?embed=1", wait_until="load")
        page.wait_for_selector("#view")
        w, h = page.evaluate("() => { const r = document.getElementById('view').getBoundingClientRect();"
                             " return [Math.round(r.width), Math.round(r.height)]; }")
        if (w, h) != view:                                          # the canvas itself is `view`, whatever is around it
            page.set_viewport_size({"width": 2 * view[0] - w, "height": 2 * view[1] - h})
        page.wait_for_selector(f'[data-frame="{fid}"]', timeout=10000)
        cv.post("/canvas/look", {"id": fid, "lane": LANE})
        got = judge(cv, fid)
        if shots:
            page.screenshot(path=str(shots / f"{fid}-{view[0]}x{view[1]}-{theme}.png"))
    except Exception as exc:  # noqa: BLE001 — a frame that breaks the page is a failure of that frame, said as one
        got = {"row": {}, "refusal": {"reason": "not_measured", "error": f"the page did not show it: {str(exc).splitlines()[0][:200]}"},
               "advice": {}}
    finally:
        page.close()
    return got


def line(frame: Path, view: tuple[int, int], theme: str, got: dict[str, Any]) -> str:
    row, no = got["row"], got["refusal"]
    con = row.get("contrast") if isinstance(row.get("contrast"), dict) else {}
    nums = [("text", row.get("min_font_px"), " px"), ("tall_x", row.get("tall_x"), ""), ("contrast", con.get("ratio"), " to 1")]
    out = f"{'REFUSED' if no else 'ok     '} {frame.name} {view[0]}x{view[1]} {theme}: " + ", ".join(
        f"{k} {v:g}{unit}" if isinstance(v, (int, float)) else f"{k} not measured" for k, v, unit in nums)
    if no:
        out += f"\n        {no['reason']}: {no['error'].removeprefix('HE DID NOT HEAR THAT — ')}"
        out += f"\n        {no['remedy']}" if no.get("remedy") else ""
    for k, v in got["advice"].items():
        out += f"\n        advice, {k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}"
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("frames", nargs="+", type=Path)
    ap.add_argument("--view", action="append", type=size, metavar="WxH", help=f"the canvas's size (default {VIEW})")
    ap.add_argument("--shots", type=Path, help="keep a picture of each here")
    a = ap.parse_args(argv)
    tmp = tempfile.mkdtemp(prefix="cb-phone-fit-")
    isolate(tmp)
    sys.path.insert(0, str(ROOT))
    from command_bridge.canvas import folder
    for f in a.frames:
        kind = folder.kind_of(f.name)
        if not f.is_file() or not kind or kind[0] == "live" or folder.ignored(f.name) or folder.bookkeeping(f.name):
            shutil.rmtree(tmp, ignore_errors=True)
            ap.error(f"{f} is not a frame file")                    # (exits 2)
    if a.shots:
        a.shots.mkdir(parents=True, exist_ok=True)
    from playwright.sync_api import sync_playwright

    from command_bridge import browser_low
    refused = 0
    cv = Canvas()
    try:
        with sync_playwright() as p:
            browser = browser_low.launch(p)
            try:
                for f in a.frames:
                    for view in a.view or [size(VIEW)]:
                        for theme in THEMES:
                            got = check(cv, browser, f, view, theme, a.shots)
                            refused += bool(got["refusal"])
                            print(line(f, view, theme, got), flush=True)
            finally:
                browser.close()
    finally:
        cv.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"{refused} of {len(a.frames) * len(a.view or [1]) * len(THEMES)} would be refused or were not measured"
          if refused else "none would be refused")
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
