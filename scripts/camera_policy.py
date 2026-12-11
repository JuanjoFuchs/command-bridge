"""Only the shell may open his camera, in a real browser (vela 2026-11-18 14:23 / 14:31: "it's a camera in his home").

`tests/test_camera_policy.py` checks the header and the iframe attributes as text; this checks what a real Chromium
does with them. An aiohttp app on ISOLATED 127.0.0.1:8799 (never 8765, never a command-bridge server) with the REAL
hook, `server._permissions_policy`, and the iframes as the shell and the canvas make them. Chromium runs headless with
a fake camera and the permission prompt auto-accepted, so a refusal can only come from the policy.

What must hold (proved 2026-11-18 on 7d8b470, each lock alone):
* the shell at `/` gets the camera: its own photo is not blocked by its own policy;
* the real anim frame (sandbox allow-scripts + allow none) is refused (SecurityError: its opaque origin);
* a same-origin frame protected by the HEADER ALONE is refused (NotAllowedError);
* the /ui frame as the shell makes it is refused;
* CONTROL, without the hook: the header-only frame gets the camera, so this probe can fail.

Run it only in the browser slot: `python scripts/camera_policy.py`. Below-normal priority, a 4.5 min cap. Exit 0 = PASS.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import pathlib
import sys

import browser_low

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from aiohttp import web  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402

from command_bridge import server  # noqa: E402

PORT = 8799
REFUSED = ("NotAllowedError", "SecurityError")      # either is the browser saying no
NO_MEDIA = "camera 'none'; microphone 'none'; display-capture 'none'"
ASK = """<!doctype html><script>
navigator.mediaDevices.getUserMedia({video: true}).then(
  s => { s.getTracks().forEach(t => t.stop()); parent.postMessage({who: WHO, got: "allowed"}, "*"); },
  e => parent.postMessage({who: WHO, got: e.name}, "*"));
</script>"""
SHELL = f"""<!doctype html><title>shell</title><script>
window.results = {{}};
addEventListener("message", e => {{ if (e.data && e.data.who) results[e.data.who] = e.data.got; }});
navigator.mediaDevices.getUserMedia({{video: true}}).then(
  s => {{ s.getTracks().forEach(t => t.stop()); results.shell = "allowed"; }}, e => {{ results.shell = e.name; }});
</script>
<iframe sandbox="allow-scripts" allow="{NO_MEDIA}" src="/canvas/frames/x.anim.html?who=anim"></iframe>
<iframe src="/canvas/frames/x.anim.html?who=header_only"></iframe>
<iframe allow="{NO_MEDIA}" src="/ui?who=ui"></iframe>
"""


async def _run(with_hook: bool) -> dict:
    app = web.Application()
    if with_hook:
        app.on_response_prepare.append(server._permissions_policy)

    async def shell(_request):
        return web.Response(text=SHELL, content_type="text/html")

    async def framed(request):
        return web.Response(text=ASK.replace("WHO", json.dumps(request.query.get("who", "?"))),
                            content_type="text/html")
    app.router.add_get("/", shell)
    app.router.add_get("/ui", framed)
    app.router.add_get("/canvas/frames/x.anim.html", framed)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PORT).start()
    try:
        async with async_playwright() as p:
            browser = await browser_low.launch_async(p, headless=True, args=[
                "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"])
            try:
                page = await browser.new_page()
                await page.goto(f"http://127.0.0.1:{PORT}/")
                await page.wait_for_function("Object.keys(window.results).length >= 4", timeout=20000)
                return await page.evaluate("window.results")
            finally:
                await browser.close()
    finally:
        await runner.cleanup()


async def main() -> int:
    hooked = await _run(True)
    control = await _run(False)
    checks = {
        "shell keeps its camera": hooked.get("shell") == "allowed",
        "anim frame refused": hooked.get("anim") in REFUSED,
        "header alone refuses a same-origin frame": hooked.get("header_only") in REFUSED,
        "ui frame refused": hooked.get("ui") in REFUSED,
        "control: without the header that frame gets it": control.get("header_only") == "allowed",
    }
    print(json.dumps({"with_hook": hooked, "control_without_hook": control, "checks": checks}, indent=1))
    ok = all(checks.values())
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)  # BELOW_NORMAL
    sys.exit(asyncio.run(asyncio.wait_for(main(), 270)))
