"""Full-page screenshot of the live Command Bridge page, in its own headless browser.

**Why this exists rather than "drive the browser you already have".** An agent that
screenshots through the human's logged-in browser competes for the tab he is reading, and
another agent doing the same takes it back. So `shot` drives its OWN headless browser on a
throwaway context, captures, and exits. It contends with nothing and works whether or not
anyone has the page open. (Ported from tunnel-vision's `shot`; the reason is the same.)

**Two things this fixes versus the donor.** The donor captured a fixed 900x560 crop, which
clips the meeting layout; here the capture is **full-page** at a real, configurable viewport
(FR2). And the donor used a bare `--screenshot` flag whose shutter fires on `load` — too early
for a page that renders from a live socket. Playwright lets the shutter wait until the page has
actually rendered, which is the settle the live WebSocket needs (an open socket never reaches
network-idle, so that is not the wait to use).

Never raises: an agent that cannot screenshot should be TOLD so, in the same `{error, code,
remedy}` shape every other command uses, and carry on rather than crash mid-session.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import browser_low

# The load's headroom past what the page itself holds it for: the server's answer, the page's scripts and its
# libraries over a slow link. Was the whole timeout (8 s) before.
LOAD_MARGIN_MS = 8000


def _python() -> str:
    """This install's Python, ready to paste. Double quotes, and only round a space: they hold in cmd and in a POSIX
    shell, where single quotes (`shlex.quote`, on every Windows path) would not run in cmd."""
    return f'"{sys.executable}"' if " " in sys.executable else sys.executable


def browser_remedy() -> str:
    """The command that downloads the headless browser, run by THIS install's Python: an installed copy's `playwright`
    command is not on PATH, and another environment's may fetch a browser this one's version can't use."""
    return f"{_python()} -m playwright install chromium"


def install_remedy() -> str:
    """One line that puts Playwright into the environment this command runs from, and its browser beside it.

    `pip install -e .[dev]` was the advice, which only fits a checkout: run anywhere else it leaves the installed command
    as it was. pipx and uv mark the environments they make, and uv's hold no pip."""
    if os.path.exists(os.path.join(sys.prefix, "pipx_metadata.json")):
        add = f"pipx inject {os.path.basename(sys.prefix)} playwright"
    elif os.path.exists(os.path.join(sys.prefix, "uv-receipt.toml")):
        add = f"uv pip install --python {_python()} playwright"
    else:
        add = f"{_python()} -m pip install playwright"
    return f"{add} && {browser_remedy()}"


def load_timeout_ms(settle_ms: int) -> int:
    """How long the page load may take. `?shot=<settle>` makes the canvas page hold its load event for up to
    one settle window (the `/settle` script), and its `?look`/`?point` polls run to two, so the goto has to
    outlast both, plus the margin. A fixed 8 s could never see `--settle 8000` load, and a lane slow to settle
    failed below it (regulus, 390x844: a live server reported as down)."""
    return 2 * max(0, int(settle_ms)) + LOAD_MARGIN_MS


def server_answers(url: str, timeout_s: float = 3.0) -> bool:
    """Whether anything answers HTTP at `url`'s origin. Any status counts (a wrong token or an unknown route
    is still a server): only silence, a refused or timed-out connection, means there is none."""
    parts = urlsplit(url)
    try:
        with urllib.request.urlopen(f"{parts.scheme}://{parts.netloc}/", timeout=timeout_s):
            return True
    except urllib.error.HTTPError:
        return True
    except Exception:                                      # noqa: BLE001 — refused, reset, timed out
        return False


def load_failure(answers: bool, url: str, timeout_ms: int, detail: str = "") -> dict:
    """The failure for a page that did not load: `page_slow` when the server answered (the page or its lane
    is what's slow, so the remedy is about the page), `page_unreachable` only when nothing answered. The old
    single shape told an agent to `serve` a server that was already up."""
    if answers:
        return {"error": f"the server answered, but the page did not load in {timeout_ms} ms",
                "code": "page_slow",
                "remedy": "lower --settle, or check the lane's frames with `command-bridge canvas-doctor --lane <lane>`",
                "url": url, "detail": detail}
    return {"error": "could not load the page — is the server up?",
            "code": "page_unreachable",
            "remedy": "start it with `command-bridge serve`, or pass --url",
            "url": url, "detail": detail}


def ready_selector(lane: str) -> str:
    """What the shutter waits for on the canvas page: the lane it stamps on `<html>` once the stream's first
    sync has applied the `?lane` pin (canvas/page.py). A fixed pause after load shot a narrow page still
    connecting, as "Connecting to the canvas…" on lane main (regulus)."""
    return f'html[data-shot-lane="{lane}"]' if lane else "html[data-shot-lane]"


WAIT_FOR_MS_DEFAULT = 30000
"""How long `--wait-for` waits for its condition by default. A story page sits black under its pre-roll for some
seconds (magnus), so the default outlasts a pre-roll with room, and a condition that never comes
true still ends in half a minute with a reason."""


def wait_for_js(expr: str) -> str:
    """The predicate `--wait-for` hands the page: true once `expr` is truthy. A throw reads as not yet, so a condition
    on something the page defines later (`window.__story.black === false` before `__story` exists) waits instead of
    failing at once."""
    return f"() => {{ try {{ return !!({expr}); }} catch (e) {{ return false; }} }}"


def read_js(expr: str) -> str:
    """What `expr` reads now, as text, for the failure: its JSON, or the error it throws."""
    return (f"() => {{ try {{ const v = ({expr}); return v === undefined ? 'undefined' : JSON.stringify(v); }} "
            f"catch (e) {{ return 'threw: ' + (e && e.message || e); }} }}")


def capture(url: str, out: str | Path, viewport: tuple[int, int] = (390, 844),
            lane: str = "", settle_ms: int = 4000,
            wait_selector: str = "", color_scheme: str = "", point: str = "",
            look: str = "", wait_for: str = "", wait_for_ms: int = WAIT_FOR_MS_DEFAULT) -> dict:
    """Render `url` in a private headless browser and write a full-page PNG to `out`.

    `viewport` is a real device size (a phone by default), not a crop — the whole document is
    captured, so a layout taller than the viewport is not clipped. `lane` shoots a specific
    lane's view by passing `?lane=` (the page decides what that means). `color_scheme`
    ('dark'/'light') emulates `prefers-color-scheme`, so a page whose theme (or an embedded frame's)
    follows the system setting can be shot in the theme it will actually be seen in — the meeting
    page is dark, so its embedded canvas must be shot dark too. `point` (spec 020) applies ONE
    highlight, purely LOCALLY to this private render (`?point=<selector>`), the same trick the page
    already uses for `?look=` in shot mode — it never touches the live `/point` verb, so it never
    hits that verb's live-lane-only refusal and never disturbs what anyone else sees. `look` (a
    frame id) focuses the camera on THAT frame instead of fitting the whole canvas — and, just as
    important on a lane with several other frames already on it, it is what scopes `point`'s OWN
    search to inside that frame first (`findEl`'s "the focused frame, before anything else on the
    canvas" rule): without it, a bare mermaid-node selector like `A` is resolved against the WHOLE
    stage and can light the wrong frame's node, or none at all, on a busy canvas (reported live
    on the real `magnus` lane). `wait_for` (a JavaScript expression) replaces the fixed settle pause:
    the shutter waits until it is truthy, up to `wait_for_ms`, and a condition that never comes true is
    `wait_for_timeout` with what it last read and NO picture, so a frame still black under a pre-roll is never
    handed back as a shot (magnus). Returns a dict; the caller reads `ok` or `error`.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"error": f"playwright is not installed in the environment this command runs from ({sys.prefix})",
                "code": "no_playwright",
                "remedy": install_remedy()}

    out = Path(out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    # `?shot` puts the canvas page in CAPTURE mode: it holds the load event until frames settle AND —
    # the part that was missing — HONOURS the `?lane` pin. Without `?shot`, `?lane` did nothing and the
    # capture rendered whoever holds the floor, so a background agent got the LIVE lane's canvas, not
    # its own (reported 2026-09-02). The merged page forwards both to its embedded canvas iframe.
    params = ["shot=" + str(int(settle_ms))]
    if lane:
        params.append("lane=" + lane)
    if look:
        params.append("look=" + quote(look, safe=""))
    if point:
        # MUST be encoded: a selector routinely starts with `#`, which is a URL FRAGMENT marker —
        # unescaped, everything from it on never reaches `location.search` at all (reported live
        # while building spec 020: an unescaped `#bar-q3` silently vanished into `location.hash`).
        params.append("point=" + quote(point, safe=""))
    full_url = url + (("&" if "?" in url else "?") + "&".join(params))
    w, h = viewport

    try:
        with sync_playwright() as p:
            try:
                browser = browser_low.launch(p)
            except Exception as exc:                       # noqa: BLE001 — report, don't crash
                return {"error": "could not launch a headless browser",
                        "code": "no_browser",
                        "remedy": browser_remedy(),
                        "detail": str(exc)[:200]}
            # A fresh context is the throwaway profile: no cookies, no shared lock, nothing
            # another browser instance is holding open. device_scale_factor 2 matches the repo's
            # other harnesses so a shot reads at the density he sees.
            ctx_kwargs: dict = {"viewport": {"width": w, "height": h}, "device_scale_factor": 2}
            if color_scheme:
                ctx_kwargs["color_scheme"] = color_scheme
            ctx = browser.new_context(**ctx_kwargs)
            page = ctx.new_page()
            load_ms = load_timeout_ms(settle_ms)
            try:
                page.goto(full_url, wait_until="load", timeout=load_ms)
            except Exception as exc:                       # noqa: BLE001
                browser.close()
                return load_failure(server_answers(full_url), full_url, load_ms, str(exc)[:200])
            # The canvas page: the shutter waits until it shows the pinned lane (`ready_selector`), never a
            # page still connecting. Another page (a --url to the merged page) has no stamp, so not there.
            if "/canvas" in urlsplit(full_url).path:
                try:
                    page.wait_for_selector(ready_selector(lane), state="attached", timeout=load_ms)
                except Exception as exc:                   # noqa: BLE001
                    browser.close()
                    return {"error": f"the canvas did not show lane {lane or '(any)'} within {load_ms} ms",
                            "code": "canvas_not_ready",
                            "remedy": "check the server's canvas with `command-bridge status --canvas`, then shoot again",
                            "url": full_url, "detail": str(exc)[:200]}
            # Settle: let the frames render. A specific selector is exact; absent one, a bounded pause.
            # Either way the shutter waits, which is the whole point of driving with an automation
            # library rather than a one-shot `--screenshot`.
            if wait_for:
                try:
                    page.wait_for_function(wait_for_js(wait_for), timeout=int(wait_for_ms))
                except Exception as exc:                   # noqa: BLE001 — a clear failure, never a black shot
                    try:
                        last = page.evaluate(read_js(wait_for))
                    except Exception as exc2:              # noqa: BLE001
                        last = f"unreadable ({str(exc2)[:120]})"
                    browser.close()
                    return {"error": f"--wait-for never came true in {int(wait_for_ms)} ms: {wait_for}",
                            "code": "wait_for_timeout", "wait_for": wait_for, "waited_ms": int(wait_for_ms),
                            "last_value": last, "url": full_url, "detail": str(exc)[:200],
                            "remedy": "check the expression against the page (its last value is above), "
                                      "or give it longer with --wait-for-ms"}
            elif wait_selector:
                try:
                    page.wait_for_selector(wait_selector, timeout=settle_ms)
                except Exception:                          # noqa: BLE001 — shoot what rendered
                    pass
            else:
                page.wait_for_timeout(min(settle_ms, 6000))
            try:
                page.screenshot(path=str(out), full_page=True)
                doc = page.evaluate(
                    "() => [document.documentElement.scrollWidth,"
                    " document.documentElement.scrollHeight]")
            finally:
                browser.close()
    except Exception as exc:                               # noqa: BLE001
        return {"error": "the screenshot failed", "code": "shot_failed",
                "detail": str(exc)[:200]}

    if not out.exists() or out.stat().st_size == 0:
        return {"error": "no image was written", "code": "no_image", "path": str(out)}
    return {"ok": True, "path": str(out), "bytes": out.stat().st_size,
            "viewport": [w, h], "page": doc}


def parse_viewport(spec: str, default: tuple[int, int] = (390, 844)) -> tuple[int, int]:
    """`"390x844"` -> `(390, 844)`. Falls back to a phone-realistic default on anything unparseable,
    because a bad size should not stop a shot — the wrong size is still a picture."""
    try:
        w, h = spec.lower().split("x", 1)
        return int(w), int(h)
    except (ValueError, AttributeError):
        return default
