"""The session picker (spec 059 FR4/FR7, AC7-AC9 page side), in a real browser on an ISOLATED server.

**What it proves.** Choosing a session in the header re-points everything that belongs to a
conversation — the transcript (`/history`), the canvas iframe and its `/events` stream, and the cards
(a `resync` on the voice socket) — to `?session=<active>`, within NFR2's 2 s, WITHOUT reloading the audio
shell or the UI frame; choosing the first session again brings its turns and canvas frames back
exactly; a refusal (`user_speaking`) is shown briefly and switches nothing; a switch made elsewhere
(the server's `session` push) is followed the same way.

**Everything is real, nothing is stubbed**: a `serve` on port 8799 with a scratch COMMAND_BRIDGE_DIR,
token `probe` and the zero-install voice; each session's own turn log and a frame file in each
session's lane folder; `POST /session` to create and switch; his speech for the refusal pushed through
the shell's real socket (`signal` + `pushAudio`, as scripts/channel.py does); and a switch made from
outside the page (the CLI's `POST /session`) arriving as the server's real `session` push.

Never the live server: port 8799, its own session dir, and the server it starts is stopped at the end.

    PYTHONPATH=<repo> <venv>/python scripts/sessionpicker.py [--shots DIR]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

import browser_low
import harness_voice

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 8799
TOKEN = "probe"
BASE = f"http://127.0.0.1:{PORT}"
sys.path.insert(0, ROOT)
from command_bridge.config import DEFAULT_SESSION as DEFAULT  # noqa: E402

OTHER = "tinkerers"

fails: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail else ""))
    if not ok:
        fails.append(label)


def post_session(name: str, purpose: str | None = None) -> dict:
    """What `command-bridge session <name> [--purpose]` sends."""
    body = {"name": name, **({"purpose": purpose} if purpose else {})}
    req = urllib.request.Request(f"{BASE}/session?token={TOKEN}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def canvas_clients(session: str) -> int:
    with urllib.request.urlopen(f"{BASE}/canvas/status?session={session}", timeout=10) as r:
        return json.loads(r.read())["clients"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", default="", help="write PNGs here")
    args = ap.parse_args()

    sdir = tempfile.mkdtemp(prefix="command-bridge-sessions-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=sdir, **harness_voice.env(),
               COMMAND_BRIDGE_ENV_FILE=os.path.join(sdir, "no-such.env"))
    # Each session's own canvas frame and the default session's own turn, on disk before `serve`.
    for sess, fid, text in ((DEFAULT, "main-plan", "# Main plan"), (OTHER, "tk-plan", "# Tinkerers plan")):
        d = os.path.join(sdir, f"{sess}.canvas", "main")
        os.makedirs(d)
        with open(os.path.join(d, f"{fid}.md"), "w", encoding="utf-8") as f:
            f.write(text)
    os.environ.update(COMMAND_BRIDGE_DIR=sdir)
    from command_bridge import store
    now = time.time()
    store.append_turn(session=DEFAULT, text="Main only: the everyday conversation.", t_start=now,
                      t_end=now, addressed=True)
    store.append_turn(session=OTHER, text="Tinkerers only: hello from the demo.", t_start=now,
                      t_end=now, addressed=True)

    log = open(os.path.join(sdir, "serve.log"), "wb")
    print(f"isolated server on :{PORT}, session dir {sdir}")
    server = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "bin", "command-bridge-run.py"), "serve",
         "--port", str(PORT), "--token", TOKEN],
        stdout=log, stderr=subprocess.STDOUT, env=env)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"{BASE}/health", timeout=2)
                break
            except Exception:  # noqa: BLE001 — not up yet
                time.sleep(0.5)
        # Two sessions with purposes, the default active — what `command-bridge session` would leave.
        post_session(OTHER, "AI Tinkerers demo, 10/21")
        post_session(DEFAULT, "Everyday work")
        from playwright.sync_api import sync_playwright

        posts: list[dict] = []
        sent: list[str] = []
        readies: list[str] = []
        requests: list[str] = []

        def on_request(r):
            requests.append(r.url)
            if r.method == "POST" and urlsplit(r.url).path == "/session":
                posts.append(json.loads(r.post_data or "{}"))

        with sync_playwright() as p:
            browser = browser_low.launch(p)
            page = browser.new_page(viewport={"width": 1280, "height": 800}, color_scheme="dark")
            page.on("request", on_request)
            sockets = []

            def on_ws(ws):
                sockets.append(ws)
                ws.on("framesent", lambda payload: sent.append(payload if isinstance(payload, str) else ""))
                ws.on("framereceived", lambda payload: readies.append(payload) if isinstance(payload, str)
                      and payload.startswith('{"type": "ready"') else None)
            page.on("websocket", on_ws)

            page.goto(f"{BASE}/?token={TOKEN}", wait_until="load")
            page.wait_for_function("() => window.cbShell && window.cbShell.state.connected", timeout=20000)
            ui = next(f for f in page.frames if "/ui" in f.url)
            ui.wait_for_function("() => !document.body.classList.contains('booting')", timeout=20000)
            page.evaluate("() => { window.__shellMark = 'kept'; }")
            ui.evaluate("() => { window.__uiMark = 'kept'; }")

            def rows() -> list[str]:
                return ui.evaluate("() => [...document.querySelectorAll('#log .row')].map(r => r.textContent)")

            def wait_row(text: str, timeout: int) -> None:
                """Wait for a transcript row holding `text`. On a timeout, print what every /history
                load answered (`__voiceTunnel.history`: status, rows, session, time) before failing:
                the first row came late in 2 of 3 runs on 2026-11-10 with nothing to say why."""
                try:
                    ui.wait_for_function(
                        "(t) => [...document.querySelectorAll('#log .row')].some(r => r.textContent.includes(t))",
                        arg=text, timeout=timeout)
                except Exception:
                    hist = ui.evaluate("() => (window.__voiceTunnel && window.__voiceTunnel.history) || null")
                    print(f"TIMEOUT waiting for a row with {text!r} after {timeout} ms")
                    print(f"      rows now: {rows()}")
                    print(f"      __voiceTunnel.history: {json.dumps(hist)}")
                    raise

            def canvas_frames() -> list[str]:
                cf = next((f for f in page.frames if "/canvas" in f.url), None)
                if cf is None:
                    return []
                try:
                    return cf.evaluate("() => [...document.querySelectorAll('[data-frame]')].map(n => n.dataset.frame)")
                except Exception:  # noqa: BLE001 — the iframe is mid-navigation
                    return []

            def canvas_url() -> str:
                return ui.evaluate("() => document.getElementById('sharecanvas').src")

            # ---- boot: the picker is filled from GET /session --------------------------------------
            ui.wait_for_function("() => !document.getElementById('sesspick').hidden", timeout=10000)
            opts = ui.evaluate("() => [...document.querySelectorAll('#sess option')].map(o => [o.value, o.textContent])")
            check([o[0] for o in opts] == [DEFAULT, OTHER], "the picker lists both sessions", str(opts))
            check(any("AI Tinkerers demo" in o[1] for o in opts), "each option carries its purpose")
            check(ui.evaluate("() => document.getElementById('sess').value") == DEFAULT,
                  "the picker shows the active session")
            wait_row("Main only", 10000)
            # Wait for the canvas iframe to show main's frame, not a fixed 1.5 s: it read [] once in
            # three runs on 2026-11-12 when the iframe had not rendered yet.
            deadline = time.time() + 10
            while time.time() < deadline and "main-plan" not in canvas_frames():
                time.sleep(0.2)
            main_frames = canvas_frames()
            check("main-plan" in main_frames and "tk-plan" not in main_frames,
                  "the canvas shows the default session's frame only", str(main_frames))
            if args.shots:
                page.screenshot(path=os.path.join(args.shots, "sessions-1-main.png"))

            # ---- choose tinkerers ------------------------------------------------------------------
            sent.clear()
            t0 = time.time()
            ui.select_option("#sess", OTHER)
            wait_row("Tinkerers only", 5000)
            dt = time.time() - t0
            check(dt < 2.0, "choosing tinkerers shows its transcript within 2 s (NFR2)", f"{dt:.2f}s")
            check(posts[-1:] == [{"name": OTHER}], "the pick POSTs /session {name}", str(posts))
            check(not any("Main only" in r for r in rows()), "and main's turns are gone from the transcript")
            check(f"session={OTHER}" in canvas_url(), "the canvas iframe is re-pointed", canvas_url())
            check(any("/history?" in u and f"session={OTHER}" in u for u in requests),
                  "/history is asked for tinkerers")
            check(any('"resync"' in s for s in sent), "the cards are asked for again (resync on the socket)")
            deadline = time.time() + 3
            while time.time() < deadline and not any(json.loads(r).get("session") == OTHER for r in readies):
                time.sleep(0.1)
            check(any(json.loads(r).get("session") == OTHER for r in readies),
                  "and the server answers with tinkerers' room (a ready for tinkerers)",
                  str([json.loads(r).get("session") for r in readies]))
            deadline = time.time() + 5
            while time.time() < deadline and "tk-plan" not in canvas_frames():
                time.sleep(0.2)
            tk_frames = canvas_frames()
            check("tk-plan" in tk_frames and "main-plan" not in tk_frames,
                  "the canvas now shows tinkerers' frame and not main's (AC8)", str(tk_frames))
            time.sleep(1.0)
            check(canvas_clients(OTHER) == 2, "both page streams follow to tinkerers' canvas",
                  f"clients={canvas_clients(OTHER)}")
            # A closed stream leaves the server's subscriber list at its next write — the 15 s
            # keep-alive at the latest — so poll rather than read once.
            deadline = time.time() + 20
            while time.time() < deadline and canvas_clients(DEFAULT) != 1:
                time.sleep(1)
            check(canvas_clients(DEFAULT) == 1, "only the shell's reload stream stays on the default",
                  f"clients={canvas_clients(DEFAULT)}")
            if args.shots:
                page.screenshot(path=os.path.join(args.shots, "sessions-2-tinkerers.png"))

            # ---- a frame written to the inactive session does not paint -----------------------------
            with open(os.path.join(sdir, f"{DEFAULT}.canvas", "main", "main-late.md"), "w", encoding="utf-8") as f:
                f.write("# Written to main while tinkerers is shown")
            time.sleep(2.5)
            check("main-late" not in canvas_frames(), "a frame drawn on main stays off tinkerers' screen (AC8)")

            # ---- back to main: exactly as before ----------------------------------------------------
            t0 = time.time()
            ui.select_option("#sess", DEFAULT)
            wait_row("Main only", 5000)
            check(time.time() - t0 < 2.0, "choosing main again shows its turns within 2 s",
                  f"{time.time() - t0:.2f}s")
            check(not any("Tinkerers only" in r for r in rows()), "and tinkerers' turn is gone")
            deadline = time.time() + 5
            while time.time() < deadline and "main-late" not in canvas_frames():
                time.sleep(0.2)
            back = canvas_frames()
            check({"main-plan", "main-late"} <= set(back) and "tk-plan" not in back,
                  "main's canvas frames are back, including the one drawn while away", str(back))

            # ---- refused while he is speaking (AC9 page side) ---------------------------------------
            # His voice on the real socket: capturing + speaking + PCM frames, or the server's guard
            # rightly reads a speaking flag with no audio as a frozen page (see scripts/channel.py).
            # THE CHANNEL OPENS FIRST, as his orb tap does. Since 619c40e ("nothing he switched off
            # is heard") the server drops audio and the speaking flag while the channel is closed, and
            # this headless page never tapped the orb: the fake voice reached nothing, the switch was
            # not refused, and the run died here waiting for the note (2026-11-12, measured on /status:
            # speech_active stayed false; with the channel open it rises at once and POST /session
            # answers 409 user_speaking).
            page.evaluate("""() => {
              const d = window.cbShell.diag;
              d.signal('channel', true);
              d.signal('muted', false); d.signal('capturing', true); d.signal('speaking', true);
              d.pushAudio(600);
              window.__pump = setInterval(() => d.pushAudio(200), 150);
            }""")
            time.sleep(0.5)
            n = len(posts)
            ui.select_option("#sess", OTHER)
            ui.wait_for_function("() => !document.getElementById('sessnote').hidden", timeout=3000)
            msg = ui.evaluate("() => document.getElementById('sessnote').textContent")
            check("speaking" in msg, "a refusal is shown", msg)
            # ON TOP, not merely present: the fleet cards once covered the error line entirely.
            top = ui.evaluate("""() => { const b = document.getElementById('sessnote').getBoundingClientRect();
                                       const el = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
                                       return el && el.id; }""")
            check(top == "sessnote", "and nothing covers it", f"topmost={top}")
            check(len(posts) == n + 1 and ui.evaluate("() => document.getElementById('sess').value") == DEFAULT,
                  "and nothing switched: the picker is back on main")
            shown = ui.evaluate("""() => [...document.querySelectorAll('#log .row')]
                                   .filter(r => r.offsetParent !== null).map(r => r.textContent)""")
            check(any("Main only" in r for r in shown), "main's transcript is still on screen", str(shown))
            if args.shots:
                page.screenshot(path=os.path.join(args.shots, "sessions-3-refused.png"))
            page.evaluate("() => { clearInterval(window.__pump); window.cbShell.diag.signal('speaking', false); }")
            ui.wait_for_function("() => document.getElementById('sessnote').hidden", timeout=6000)
            check(True, "the refusal clears itself")
            # He stops and switches the orb off: closing the channel closes his open utterance on the
            # server (the privacy rule), which puts the page back where the rest of this run starts.
            # Then wait for the server to say so rather than a fixed 2.5 s, which an open channel
            # outlasted (2026-11-12: the CLI switch below was refused 409 user_speaking).
            page.evaluate("() => window.cbShell.diag.signal('channel', false)")
            st: dict = {}
            deadline = time.time() + 10
            while time.time() < deadline:
                with urllib.request.urlopen(f"{BASE}/status?token={TOKEN}", timeout=5) as r:
                    st = json.loads(r.read())
                if not (st.get("speech_active") or st.get("utterance_open") or st.get("speech_pending")):
                    break
                time.sleep(0.2)
            check(not (st.get("speech_active") or st.get("utterance_open") or st.get("speech_pending")),
                  "the server hears him stop", json.dumps({k: st.get(k) for k in
                                                           ("speech_active", "utterance_open", "speech_pending")}))

            # ---- a switch made elsewhere (the CLI) arrives as the server's push and is followed -----
            post_session(OTHER)
            ui.wait_for_function("() => document.getElementById('sess').value === 'tinkerers'", timeout=3000)
            wait_row("Tinkerers only", 3000)
            check(True, "a `session` push moves the page with no pick")

            # ---- the audio shell never reloaded -----------------------------------------------------
            check(page.evaluate("() => window.__shellMark") == "kept", "the audio shell did not reload")
            check(ui.evaluate("() => window.__uiMark") == "kept", "nor did the UI frame")
            check(len(sockets) == 1, "one voice socket the whole time", f"sockets={len(sockets)}")
            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()

    print()
    print("ALL PASS" if not fails else f"{len(fails)} FAILURES: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
