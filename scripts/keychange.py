"""A page left open while the server restarts, in a real browser: with the same key it reconnects on its own; with a new
key it says so and stops trying.

    python scripts/keychange.py [--port 8813]

An isolated server (its own folders and home, on a port from 8810 to 8819; 8765 is refused) and one headless Chromium with
a silent microphone. `tests/test_reconnect_page.py` drives the same functions under node; this is the page itself.

One JSON object on stdout, `failed` naming what did not hold; exit 0 when all held, 1 when not, 2 when it could not run.
"""
import argparse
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
SESSION = "keychange"
QUIET_S = 30
SILENT_MIC = """(() => {
  if (!navigator.mediaDevices) return;
  navigator.mediaDevices.getUserMedia = async () => {
    const ctx = new AudioContext(), to = ctx.createMediaStreamDestination(), osc = ctx.createOscillator(), g = ctx.createGain();
    g.gain.value = 0; osc.connect(g); g.connect(to); osc.start();
    return to.stream;
  };
})();"""


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8813)
    port = ap.parse_args(argv).port
    if not 8810 <= port <= 8819:
        print("the port must be one from 8810 to 8819", file=sys.stderr)
        return 2
    from pagesplit import ui_frame
    from playwright.sync_api import sync_playwright
    base = f"http://127.0.0.1:{port}"
    work, home = tempfile.mkdtemp(prefix="cb-key-"), tempfile.mkdtemp(prefix="cb-key-home-")
    env = dict(os.environ, COMMAND_BRIDGE_DIR=work, COMMAND_BRIDGE_HOME=home, COMMAND_BRIDGE_LIVE_HOME=home, HOME=home,
               USERPROFILE=home, HOMEPATH=home, **harness_voice.env())
    log = open(os.path.join(work, "server.log"), "w", encoding="utf-8")       # noqa: SIM115 (open as long as the server)
    seen: dict = {}

    def ask(path: str, key: str) -> dict:
        with urllib.request.urlopen(f"{base}{path}?token={key}&session={SESSION}", timeout=5) as r:
            return json.loads(r.read().decode())

    def serve(key: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, f"{ROOT}/bin/command-bridge-run.py", "serve", "--session", SESSION,
                              "--port", str(port), "--token", key], stdout=log, stderr=log, env=env)
        end = time.monotonic() + 90
        while time.monotonic() < end and p.poll() is None:
            try:
                if ask("/health", key).get("ok"):
                    return p
            except OSError:
                time.sleep(0.3)
        stop(p)
        raise RuntimeError(f"the server was not up in 90 s: see {log.name}")

    def stop(p: subprocess.Popen) -> None:
        p.terminate()
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(10)

    def wait(what, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if what():
                return True
            page.wait_for_timeout(250)
        return False

    server = serve("first")
    try:
        with sync_playwright() as pw:
            browser = browser_low.launch(pw, args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                                   "--autoplay-policy=no-user-gesture-required"])
            page = browser.new_page()
            errors: list = []                                 # a script of the page that threw, in either document
            page.on("pageerror", lambda e: errors.append(str(e)[:200]))
            page.add_init_script(SILENT_MIC)
            sockets: list = []                                # when each one was asked for
            live: list = []                                   # those open now
            page.on("websocket", lambda ws: (sockets.append(time.monotonic()), live.append(ws),
                                             ws.on("close", lambda w: live.remove(w) if w in live else None)))
            page.goto(f"{base}/?token=first", wait_until="load")
            ui_frame(page)
            ui = page.frame_locator("#ui")
            ui.locator("#power").click()
            connected = lambda key: bool(ask("/status", key).get("clients"))                      # noqa: E731
            said = lambda: page.frame_locator("#ui").locator("body").inner_text()                 # noqa: E731
            seen["it connects"] = wait(lambda: connected("first"), 20)

            stop(server)
            server = serve("first")
            seen["same key: it reconnects by itself"] = wait(lambda: connected("first"), 40)

            stop(server)
            server = serve("second")
            seen["new key: it says so"] = wait(lambda: "key has changed" in said(), 40)
            page.wait_for_timeout(1000)
            before = len(sockets)
            page.wait_for_timeout(QUIET_S * 1000)
            seen["new key: no attempt for 30 s"] = len(sockets) == before
            # (the page reports itself once a minute)
            seen["status calls it refused"] = wait(
                lambda: any(p.get("refused") for p in ask("/status", "second").get("pages") or []), 65)

            before = len(sockets)
            page.evaluate("window.dispatchEvent(new Event('pageshow'))")
            page.wait_for_timeout(8000)
            seen["back in front: one more try, no loop"] = len(sockets) == before + 1
            seen["and it still says so"] = "key has changed" in said()
            seen["no script of the page threw"] = not errors
            browser.close()
    finally:
        stop(server)
        log.close()
    failed = [k for k, ok in seen.items() if not ok]
    print(json.dumps({"failed": failed, "seen": seen, "page_errors": errors[:5], "server_log": log.name}, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (RuntimeError, ImportError) as exc:
        print(json.dumps({"error": str(exc)}))
        sys.exit(2)
