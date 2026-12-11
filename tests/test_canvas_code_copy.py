"""Every code block in a frame has its own copy button, which copies only that block.

JJ: "Whenever there is code in a frame in Command Bridge, I would like that code
section to have a copy button as well." Prompted by the `winget upgrade` command magnus put on a frame
for him to run: the frame's own copy button copies the whole source, markdown and all.

The real canvas page in real Chromium, fed by the real canvas ops (as test_canvas_skyline.py), with
clipboard permission so the test reads back what a click actually copied.
"""
import asyncio
import threading

import pytest

from command_bridge import browser_low
from command_bridge.canvas import aio
from command_bridge.canvas import server as canvas
from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")
LANE = "_codecopy"

MD = """# Update the CLI

Run this first:

```powershell
winget upgrade --id Anthropic.ClaudeCode
```

then this:

```
claude --version
```

```mermaid
flowchart LR
  a --> b
```
"""


@pytest.fixture(scope="module")
def page_url():
    from aiohttp import web
    loop = asyncio.new_event_loop()
    started = threading.Event()
    box = {}

    async def boot():
        app = web.Application()
        aio.setup(app)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        box["port"] = site._server.sockets[0].getsockname()[1]   # type: ignore[union-attr]
        started.set()

    t = threading.Thread(target=lambda: (loop.run_until_complete(boot()), loop.run_forever()), daemon=True)
    t.start()
    started.wait(10)
    yield f"http://127.0.0.1:{box['port']}"
    from tests.aio_loop import stop_loop  # cancel the handlers so /events lets go
    stop_loop(loop)


@pytest.fixture
def page(page_url):
    canvas.set_live(LANE)
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        ctx = b.new_context(permissions=["clipboard-read", "clipboard-write"])
        pg = ctx.new_page()
        yield pg
        b.close()
    canvas.state().lanes.pop(LANE, None)


def put(fid, kind, content):
    code, body = canvas.apply("/frame", {"id": fid, "kind": kind, "content": content, "lane": LANE})
    assert code == 200, body


def test_each_code_block_copies_only_its_own_code(page, page_url):
    put("howto", "markdown", MD)
    page.goto(page_url + "/canvas")
    page.wait_for_function("() => document.querySelectorAll('[data-frame=\"howto\"] pre').length >= 2",
                           timeout=20000)
    btns = page.locator('[data-frame="howto"] pre > button.codecopy')
    assert btns.count() == 2, "one per code block, and none on the mermaid diagram"
    btns.nth(0).click()
    page.wait_for_timeout(200)
    # exactly the command, and no trailing newline: pasted into a terminal it must not run by itself
    assert clip(page) == "winget upgrade --id Anthropic.ClaudeCode"
    btns.nth(1).click()
    page.wait_for_timeout(200)
    assert clip(page) == "claude --version"
    assert "copied" in btns.nth(1).inner_text()


def clip(page) -> str:
    """The clipboard's text; Windows hands \\n back as \\r\\n, which is the OS, not the page."""
    return page.evaluate("navigator.clipboard.readText()").replace("\r\n", "\n")


def test_an_html_frames_pre_gets_one_and_a_plain_text_frame_does_not(page, page_url):
    put("snippet", "html", "<h2>Run</h2><pre><code>npm run build</code></pre>")
    put("notes", "text", "just text, the whole frame is one block")
    page.goto(page_url + "/canvas")
    page.wait_for_function("() => document.querySelector('[data-frame=\"snippet\"] pre')"
                           " && document.querySelector('[data-frame=\"notes\"] pre')", timeout=20000)
    assert page.locator('[data-frame="snippet"] pre > button.codecopy').count() == 1
    assert page.locator('[data-frame="notes"] button.codecopy').count() == 0   # the frame's copy covers it
    page.locator('[data-frame="snippet"] pre > button.codecopy').click()
    page.wait_for_timeout(200)
    assert clip(page) == "npm run build"
