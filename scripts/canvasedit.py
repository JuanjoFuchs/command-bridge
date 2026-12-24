"""Select-to-copy and edit-in-place on a canvas frame, on the real page.

JJ: "It'd be great if we could edit right in the canvas." · "it would also be great if I
could highlight text to copy it in the canvas as well." On the plan: "Yeah, I agree with both."

Starts its OWN server (port 8799, scratch session dir, token `probe`, sapi: no model loads), writes a markdown frame into
a scratch lane and drives a headless page, measuring in the page:
  E1 a drag on a frame pans and selects nothing; a double-click on the EMPTY canvas still fits it
  E2 a double-click makes the frame readable: a drag selects its text and does not pan; Esc leaves
  E3 edit shows the raw markdown; a drag inside the editor does not pan; Ctrl+S writes the file, closes the editor,
     shows his text, stamps `frame_edited`, and queues the `frame_edited` alert for the lane that owns it
  E4 the agent rewrites the file while he types: refused, the agent's text kept on disk, his kept in the box; save
     anyway then writes his
  E5 the agent deletes the file while he types: the card stays with his text and says so; cancel drops it
Stops what it starts. Never touches the live server.

    python scripts/canvasedit.py [--shots DIR]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import browser_low
import harness_voice

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT, TOKEN, LANE = 8799, "probe", "probe"
BASE = f"http://127.0.0.1:{PORT}"
RUN = os.path.join(ROOT, "bin", "command-bridge-run.py")
SHOTS = sys.argv[sys.argv.index("--shots") + 1] if "--shots" in sys.argv else None
CAM = "() => getComputedStyle(document.getElementById('stage')).transform"
SEL = "() => (getSelection() || '').toString()"
CARD = '.card[data-frame="plan"]'
results: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name, detail, flush=True)


def main() -> int:
    sdir = tempfile.mkdtemp(prefix="cbedit-")
    lane_dir = os.path.join(sdir, "main.canvas", LANE)
    os.makedirs(lane_dir)
    plan = os.path.join(lane_dir, "plan.md")
    env = dict(os.environ, COMMAND_BRIDGE_HOME=os.path.join(sdir, "home"), COMMAND_BRIDGE_DIR=sdir,
               COMMAND_BRIDGE_LIVE_HOME=os.path.join(sdir, "live"), **harness_voice.env(),
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"), PYTHONPATH=ROOT)

    def cli(*a: str) -> str:
        return subprocess.run([sys.executable, RUN, *a], capture_output=True, text=True, env=env, cwd=ROOT).stdout

    def text() -> str:
        return open(plan, encoding="utf-8").read()

    def wait_for(cond, s: float = 10.0) -> bool:
        end = time.time() + s
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.2)
        return cond()

    def shot(page, name: str) -> None:
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True)
            page.locator(CARD).screenshot(path=os.path.join(SHOTS, name))

    log = open(os.path.join(sdir, "serve.log"), "ab")
    server = subprocess.Popen([sys.executable, RUN, "serve", "--port", str(PORT), "--token", TOKEN],
                              stdout=log, stderr=subprocess.STDOUT, env=env, cwd=ROOT)
    print("server pid", server.pid, "dir", sdir, flush=True)
    try:
        for _ in range(240):
            try:
                urllib.request.urlopen(f"{BASE}/health", timeout=2)
                break
            except Exception:
                if server.poll() is not None:
                    raise RuntimeError("server exited: see " + sdir) from None
                time.sleep(0.5)
        cli("lane", "add", LANE)
        cli("lane", "switch", LANE)
        with open(plan, "w", encoding="utf-8") as f:
            f.write("# Plan\n\nAlpha beta gamma delta epsilon.\n\n- one\n- two\n")
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p)
            page = browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme="dark").new_page()
            page.goto(f"{BASE}/canvas?token={TOKEN}", wait_until="load")
            page.wait_for_selector(CARD + " .md p", timeout=30000)
            page.wait_for_timeout(1500)
            para = page.locator(CARD + " .md p").first

            def box():
                b = para.bounding_box()
                assert b is not None
                return b

            # E1
            b = box()
            cam0 = page.evaluate(CAM)
            page.mouse.move(b["x"] + 5, b["y"] + b["height"] / 2)
            page.mouse.down()
            page.mouse.move(b["x"] + 120, b["y"] + b["height"] / 2, steps=8)
            page.mouse.up()
            page.wait_for_timeout(300)
            check("E1 a drag on a frame pans", page.evaluate(CAM) != cam0)
            check("E1 and selects nothing", page.evaluate(SEL) == "", repr(page.evaluate(SEL)))
            cam_before_fit = page.evaluate(CAM)
            page.mouse.dblclick(5, 795)                        # the empty canvas, bottom-left
            page.wait_for_timeout(900)
            check("E1 a double-click on the empty canvas still fits it", page.evaluate(CAM) != cam_before_fit)
            check("E1 and reads no frame", page.locator(CARD + ".reading").count() == 0)
            # That fit zooms one small frame up to fill the screen; start the rest from a fresh camera, or every later
            # shot crops the card and E5's message falls outside it.
            page.reload(wait_until="load")
            page.wait_for_selector(CARD + " .md p", timeout=30000)
            page.wait_for_timeout(1500)
            # E2
            b = box()
            page.mouse.dblclick(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
            page.wait_for_timeout(300)
            check("E2 a double-click makes the frame readable", page.locator(CARD + ".reading").count() == 1)
            page.evaluate("getSelection().removeAllRanges()")
            cam1 = page.evaluate(CAM)
            b = box()
            page.mouse.move(b["x"] + 2, b["y"] + b["height"] / 2)
            page.mouse.down()
            page.mouse.move(b["x"] + b["width"] - 4, b["y"] + b["height"] / 2, steps=10)
            page.mouse.up()
            page.wait_for_timeout(300)
            sel = page.evaluate(SEL)
            check("E2 a drag selects its text", "beta gamma" in sel, repr(sel))
            check("E2 and does not pan", page.evaluate(CAM) == cam1)
            shot(page, "edit-1-reading.png")
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
            check("E2 Esc leaves", page.locator(CARD + ".reading").count() == 0)
            # E3
            page.locator(CARD + " > .bar .tools button", has_text="edit").click()
            ta = page.locator(CARD + " > .editor textarea")
            ta.wait_for(timeout=5000)
            check("E3 the box holds the frame's source", ta.input_value() == text())
            tb = ta.bounding_box()
            assert tb is not None
            cam2 = page.evaluate(CAM)
            page.mouse.move(tb["x"] + 20, tb["y"] + 20)
            page.mouse.down()
            page.mouse.move(tb["x"] + 200, tb["y"] + 40, steps=8)
            page.mouse.up()
            page.wait_for_timeout(300)
            check("E3 a drag inside the editor does not pan", page.evaluate(CAM) == cam2)
            ta.click()
            page.keyboard.press("Control+End")
            page.keyboard.type("- added by the harness\n")
            shot(page, "edit-2-editor.png")
            page.keyboard.press("Control+s")
            check("E3 Ctrl+S writes the file", wait_for(lambda: text().endswith("- two\n- added by the harness\n")),
                  repr(text()[-40:]))
            page.wait_for_timeout(1500)
            check("E3 the editor closed", page.locator(CARD + " > .editor").count() == 0)
            check("E3 the frame shows his text", "added by the harness" in page.locator(CARD + " .md").inner_text())
            lines = [json.loads(ln) for ln in open(os.path.join(sdir, "main.timing.jsonl"), encoding="utf-8")
                     if '"frame_edited"' in ln or '"liaison_alert"' in ln]
            check("E3 stamped frame_edited",
                  any(s.get("stage") == "frame_edited" and s.get("ok") for s in lines))
            check("E3 the owner's alert was queued",
                  any(s.get("stage") == "liaison_alert" and s.get("kind") == "frame_edited" and s.get("lead") == LANE
                      for s in lines))
            # E4
            page.locator(CARD + " > .bar .tools button", has_text="edit").click()
            ta = page.locator(CARD + " > .editor textarea")
            ta.wait_for(timeout=5000)
            with open(plan, "w", encoding="utf-8") as f:
                f.write("# Plan\n\nThe agent rewrote this.\n")
            ta.click()
            page.keyboard.press("Control+End")
            page.keyboard.type("his line\n")
            page.locator(CARD + " > .editor button.save").click()
            page.wait_for_timeout(1000)
            msg = page.locator(CARD + " > .editor .msg").inner_text()
            check("E4 refused, and says so", "changed this frame" in msg, repr(msg))
            check("E4 the agent's file is untouched", text() == "# Plan\n\nThe agent rewrote this.\n")
            check("E4 his text is still in the box", ta.input_value().endswith("his line\n"))
            shot(page, "edit-3-conflict.png")
            page.locator(CARD + " > .editor button.save", has_text="save anyway").click()
            check("E4 save anyway writes his", wait_for(lambda: text().endswith("his line\n")), repr(text()[-30:]))
            page.wait_for_timeout(1500)
            # E5
            page.locator(CARD + " > .bar .tools button", has_text="edit").click()
            ta = page.locator(CARD + " > .editor textarea")
            ta.wait_for(timeout=5000)
            ta.click()
            page.keyboard.press("Control+End")
            page.keyboard.type("unsaved words\n")
            os.remove(plan)
            page.wait_for_timeout(3000)
            check("E5 the card stays with his text", page.locator(CARD).count() == 1
                  and ta.input_value().endswith("unsaved words\n"))
            msg = page.locator(CARD + " > .editor .msg").inner_text()
            check("E5 and says the frame was removed", "removed" in msg, repr(msg))
            shot(page, "edit-4-removed.png")
            # E6: the agent writes the file again: the editor revives, and save checks against the new file
            with open(plan, "w", encoding="utf-8") as f:
                f.write("# Plan\n\nBack again.\n")
            page.wait_for_timeout(3000)
            msg = page.locator(CARD + " > .editor .msg").inner_text()
            check("E6 a frame that comes back revives the editor", "back" in msg and
                  page.locator(CARD + " > .editor button.save").is_enabled(), repr(msg))
            page.locator(CARD + " > .editor button", has_text="cancel").click()
            page.wait_for_timeout(1000)
            check("E6 and cancel keeps the frame that came back", page.locator(CARD).count() == 1)
            # E7: deleted again mid-edit, then cancelled: the card goes
            page.locator(CARD + " > .bar .tools button", has_text="edit").click()
            ta = page.locator(CARD + " > .editor textarea")
            ta.wait_for(timeout=5000)
            ta.click()
            page.keyboard.press("Control+End")
            page.keyboard.type("more\n")
            os.remove(plan)
            page.wait_for_timeout(3000)
            page.locator(CARD + " > .editor button", has_text="cancel").click()
            page.wait_for_timeout(500)
            check("E7 cancel on a removed frame drops it", page.locator(CARD).count() == 0)
            browser.close()
    finally:
        cli("stop")
        try:
            server.wait(timeout=20)
        except subprocess.TimeoutExpired:
            server.kill()
    ok = bool(results) and all(results)
    print("ALL PASS" if ok else f"{results.count(False)} FAIL", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
