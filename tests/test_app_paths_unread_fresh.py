"""Specs 047, 048, 049 — the 0.9.0 app: unread counts from the server, only the current page on open,
and every path from one pairing.

Each server half is driven through the real `_on_control` / `_broadcast_json` path to a fake app socket
(the spec 044 harness); the page and the Android halves are pinned over their sources, like spec 033's.
"""
import asyncio
import json
import pathlib
from typing import Any

import pytest

from command_bridge import native, paths, server

ROOT = pathlib.Path(__file__).resolve().parents[1]
SHELL = pathlib.Path(server.WEB_DIR, "shell.html").read_text(encoding="utf-8")
PAGE = pathlib.Path(server.WEB_DIR, "index.html").read_text(encoding="utf-8")
ANDROID = ROOT / "android" / "app" / "src" / "main"
MANIFEST = (ANDROID / "AndroidManifest.xml").read_text(encoding="utf-8")
ACTIVITY = (ANDROID / "java" / "dev" / "commandbridge" / "companion" / "MainActivity.kt").read_text(encoding="utf-8")
OPS_090 = ["audio", "notify", "notify_cancel", "awake", "unread", "paths"]
OPS_080 = ["audio", "notify", "notify_cancel", "awake"]


class _Sock:
    def __init__(self):
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)

    def directives(self, op=None):
        return [m for m in self.sent if m.get("type") == "native" and (op is None or m.get("op") == op)]


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("t", token="tok")


def _ctl(state, ws, msg):
    asyncio.run(server._on_control(state, json.dumps(msg), ws))  # type: ignore[arg-type]


def _app(state, ops=OPS_090, foreground=False):
    ws = _Sock()
    state.clients.add(ws)
    _ctl(state, ws, {"type": "hello", "sample_rate": 16000, "native": {"protocol": 1, "ops": ops, "app": "0.9.0"}})
    _ctl(state, ws, {"type": "native_state", "foreground": foreground, "devices": [native.SPEAKER],
                     "mic": True, "call": True, "device": native.SPEAKER})
    return ws


def _clip(text, intent=False):
    return {"header": {"text": text, **({"intent": True} if intent else {})}, "pcm": b"", "at": 0}


def _hold(state, lane, *clips):
    state.lane_held[lane] = list(clips)
    asyncio.run(server._broadcast_json(state, {"type": "lane_waiting", "lane": lane, "waiting": len(clips)}))


# --- spec 047: unread counts ----------------------------------------------------------------------

def test_the_unread_rule_counts_regular_held_clips_and_sends_only_changes():          # AC1
    c = native.NativeClient(protocol=1, ops=set(OPS_090))
    held = {"magnus": [_clip("first"), _clip("the build is green")]}
    [d] = native.unread_directives(c, held, {"magnus": "#4f9dff"})
    assert d == {"type": "native", "op": "unread", "lane": "magnus", "count": 2,
                 "title": "Magnus · 2 waiting", "text": "the build is green", "color": "#4f9dff",
                 "alert": True}
    assert native.unread_directives(c, held, {}) == []                       # unchanged: nothing
    [gone] = native.unread_directives(c, {}, {})
    assert gone["count"] == 0 and gone["lane"] == "magnus" and gone["alert"] is False
    # An intent-only backlog is a supersedable "on it…", not unread.
    assert native.unread_directives(c, {"kepler": [_clip("on it", intent=True)]}, {}) == []


def test_unread_rings_only_on_a_rise_with_the_app_behind():                             # AC1
    c = native.NativeClient(protocol=1, ops=set(OPS_090), foreground=True)
    [d] = native.unread_directives(c, {"magnus": [_clip("a")]}, {})
    assert d["alert"] is False                                                # in front: silent
    c.foreground = False
    [d] = native.unread_directives(c, {"magnus": [_clip("a"), _clip("b")]}, {})
    assert d["alert"] is True                                                 # behind, rose: rings
    [d] = native.unread_directives(c, {"magnus": [_clip("b")]}, {})
    assert d["alert"] is False and d["count"] == 1                            # fell: silent update
    fresh = native.NativeClient(protocol=1, ops=set(OPS_090))
    [d] = native.unread_directives(fresh, {"magnus": [_clip("a")]}, {}, initial=True)
    assert d["alert"] is False                                                # the picture on connect


def test_an_app_without_unread_never_gets_it():                                         # AC1
    c = native.NativeClient(protocol=1, ops=set(OPS_080))
    assert native.unread_directives(c, {"magnus": [_clip("a")]}, {}) == []


def test_a_090_app_gets_the_picture_on_connect_and_changes_after(state):                # AC2
    state.lane_held["magnus"] = [_clip("waiting for you")]
    ws = _app(state)
    after_ack = ws.sent[[m.get("type") for m in ws.sent].index("hello_ack") + 1:]
    unread = [m for m in after_ack if m.get("op") == "unread"]
    assert unread and unread[0]["count"] == 1 and unread[0]["alert"] is False
    ws.sent.clear()
    _hold(state, "magnus", _clip("one"), _clip("two"))
    [d] = ws.directives("unread")
    assert d["count"] == 2 and d["text"] == "two" and d["alert"] is True
    # The unread notification replaces "raised a hand" for this app.
    assert not [m for m in ws.directives("notify") if "raised a hand" in m.get("title", "")]


def test_an_080_app_still_gets_raised_a_hand_and_no_unread(state):                      # AC2, FR5
    ws = _app(state, ops=OPS_080)
    ws.sent.clear()
    _hold(state, "magnus", _clip("one"))
    assert not ws.directives("unread")
    assert [m for m in ws.directives("notify") if m["title"] == "Magnus raised a hand"]


def test_the_app_has_a_real_icon_and_no_stock_glyph():                                  # AC4
    assert 'android:icon="@mipmap/ic_launcher"' in MANIFEST
    assert 'android:roundIcon="@mipmap/ic_launcher_round"' in MANIFEST
    for name in ("ic_launcher.xml", "ic_launcher_round.xml"):
        xml = (ANDROID / "res" / "mipmap-anydpi-v26" / name).read_text(encoding="utf-8")
        assert "<background" in xml and "<foreground" in xml and "<monochrome" in xml
    for kt in (ANDROID / "java").rglob("*.kt"):
        assert "ic_btn_speak_now" not in kt.read_text(encoding="utf-8"), kt.name
    assert "ic_btn_speak_now" not in MANIFEST


# --- spec 048: only the current page --------------------------------------------------------------

def test_page_sigs_are_the_signatures_the_pages_are_served_with():                     # AC1
    from command_bridge.canvas import aio
    resp: Any = asyncio.run(server.handle_page_sigs(None))  # type: ignore[arg-type]
    body = json.loads(resp.body)
    shell, ui = aio.stamp_page(aio.SHELL_PAGE), aio.stamp_page(aio.UI_PAGE)
    assert shell and ui
    assert body["shell_sig"] == shell[1] and body["ui_sig"] == ui[1]
    assert resp.headers["Cache-Control"] == "no-store"
    # Not one of the LAN's open routes: on the home Wi-Fi it needs the key like everything else.
    assert "/page/sigs" not in server.LAN_OPEN_PATHS
    app = server.build_app("t", token=None)
    assert "/page/sigs" in {r.resource.canonical for r in app.router.routes() if r.resource}


def test_the_shell_checks_itself_and_tells_the_app():                                   # AC2
    assert "async function checkFresh()" in SHELL
    assert 'fetch("/page/sigs", { cache: "no-store", credentials: "same-origin" })' in SHELL
    assert "d.shell_sig !== SHELL_SIG" in SHELL
    assert "contentWindow.CB_UI_SIG" in SHELL
    assert 'nativeCall("fresh");' in SHELL
    assert 'if (document.visibilityState === "visible") checkFresh();' in SHELL
    attach = SHELL[SHELL.index("attach(h) {"):SHELL.index("detach(h)")]
    assert "checkFresh();" in attach and "checkFresh: () => checkFresh()" in attach
    # In the app the shell holds no audio, so its reload is never held.
    assert "const canReloadNow = () => NATIVE || !liveNow();" in SHELL
    assert "window.CB_UI_SIG = UI_SIG;" in PAGE


def test_the_app_keeps_the_loading_screen_until_the_ready_frame():
    """The root cause of the 0.9.0 phone report (JJ, 2026-10-14: "the old orb from voice tunnel ... the
    always open canvas"): the app's page has no `?token=` by design, and `if (!token) endBoot()` dropped
    the loading screen at once, so the solo layout painted until `ready` brought the fleet."""
    assert "if (!token && !NATIVE) endBoot();" in PAGE
    assert "if (!token) endBoot();" not in PAGE
    assert '<body class="booting fleet sharing">' in PAGE   # the fleet from the first paint (2026-11-17)
    assert 'document.body.classList.remove("booting");   // the room is known' in PAGE


def test_a_finger_tap_never_claims_the_agent_bubble():
    """JJ, 2026-10-14, on the phone: "Your bubble does not disappear after you have finished speaking."
    A tap on a card fires a compatibility `mouseover` and no `mouseout`, so the hover review kept
    `hoverLane` set and `fadeSaid` (which yields to a hover) never hid the live bubble. The review is
    a mouse feature: driven by pointer events, mouse only."""
    assert 'document.addEventListener("mouseover"' not in PAGE
    assert 'document.addEventListener("mouseout"' not in PAGE
    for ev in ("pointerover", "pointerout"):
        i = PAGE.index(f'document.addEventListener("{ev}", (e) => {{')
        assert 'if (e.pointerType !== "mouse") return;' in PAGE[i:i + 200], ev
    # The rule that made a stuck hover a stuck bubble is still there for a real mouse (it hands back).
    assert "if (hoverLane) { saidLive = null; return; }" in PAGE


def test_the_app_covers_old_pages_and_drops_the_cover_on_fresh():                       # AC3
    assert "setRecentsScreenshotEnabled(false)" in ACTIVITY
    assert '"fresh" -> hideCover()' in ACTIVITY
    restart = ACTIVITY[ACTIVITY.index("override fun onRestart()"):ACTIVITY.index("private fun showCover")]
    assert "showCover(CoverState.ON_RETURN_MS)" in restart and "cbShell.checkFresh()" in restart
    styles = (ANDROID / "res" / "values" / "styles.xml").read_text(encoding="utf-8")
    assert '<item name="android:windowBackground">@color/page_bg</item>' in styles
    v31 = (ANDROID / "res" / "values-v31" / "styles.xml").read_text(encoding="utf-8")
    assert "android:windowSplashScreenBackground" in v31 and "@mipmap/ic_launcher" in v31


# --- spec 049: every path -------------------------------------------------------------------------

NGROK = {"tunnels": [
    {"public_url": "https://other.ngrok-free.app", "config": {"addr": "http://localhost:9000"}},
    {"public_url": "http://abc.ngrok-free.app", "config": {"addr": "8765"}},
    {"public_url": "https://abc.ngrok-free.app", "config": {"addr": "http://localhost:8765"}},
]}
TS = {"TCP": {"443": {"HTTPS": True}},
      "Web": {"pc.tail1.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}}}}


def test_ngrok_is_the_https_tunnel_to_this_port():                                      # AC1
    assert paths.parse_ngrok(NGROK, 8765) == "https://abc.ngrok-free.app"
    assert paths.parse_ngrok(NGROK, 1234) is None
    assert paths.parse_ngrok({"tunnels": "nonsense"}, 8765) is None
    assert paths.parse_ngrok(None, 8765) is None


def test_tailscale_is_the_serve_handler_proxying_to_this_port():                        # AC1
    assert paths.parse_tailscale_serve(TS, 8765) == "https://pc.tail1.ts.net"
    assert paths.parse_tailscale_serve(TS, 9999) is None
    other_port = {"Web": {"pc.tail1.ts.net:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}}}}
    assert paths.parse_tailscale_serve(other_port, 8765) == "https://pc.tail1.ts.net:8443"
    fg = {"Foreground": {"s1": TS}}
    assert paths.parse_tailscale_serve(fg, 8765) == "https://pc.tail1.ts.net"
    for nothing in ({}, None, {"BackendState": "NoState"}, {"Web": "x"}):
        assert paths.parse_tailscale_serve(nothing, 8765) is None


def test_paths_are_ordered_home_ngrok_tunnel_tailscale_and_https_only():               # AC1
    got = paths.ordered("http://192.168.1.169:8765/", [
        ("tailscale", "https://pc.tail1.ts.net"), ("tunnel", "https://bridge.example.com/x"),
        ("ngrok", "https://abc.ngrok-free.app"), ("ngrok", "http://plain.ngrok-free.app")])
    assert got == [{"kind": "lan", "url": "http://192.168.1.169:8765"},
                   {"kind": "ngrok", "url": "https://abc.ngrok-free.app"},
                   {"kind": "tunnel", "url": "https://bridge.example.com"},
                   {"kind": "tailscale", "url": "https://pc.tail1.ts.net"}]
    assert paths.ordered(None, [("ngrok", "http://abc.ngrok-free.app")]) == []
    assert paths.classify("https://pc.tail1.ts.net") == "tailscale"
    assert paths.classify("https://abc.ngrok-free.app") == "ngrok"
    assert paths.classify("https://bridge.example.com") == "tunnel"


def test_detect_adds_an_asserted_url_by_its_kind(monkeypatch):                          # AC1
    monkeypatch.setattr(paths, "detect_ngrok", lambda port: None)
    monkeypatch.setattr(paths, "detect_tailscale", lambda port: None)
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", "https://pc.tail1.ts.net")
    assert paths.detect(8765, None) == [{"kind": "tailscale", "url": "https://pc.tail1.ts.net"}]


def test_a_090_app_gets_its_paths_on_connect_and_on_change(state):                      # AC2
    state.paths = [{"kind": "lan", "url": "http://192.168.1.169:8765"}]
    ws = _app(state)
    [d] = ws.directives("paths")
    assert d["paths"] == state.paths
    ws.sent.clear()
    asyncio.run(server._push_paths(state))
    assert not ws.directives("paths")                                         # unchanged: nothing
    state.paths = state.paths + [{"kind": "ngrok", "url": "https://new.ngrok-free.app"}]
    asyncio.run(server._push_paths(state))
    assert ws.directives("paths")[0]["paths"][1]["url"] == "https://new.ngrok-free.app"
    old = _app(state, ops=OPS_080)
    assert not old.directives("paths")


class _Req:
    def __init__(self, state, headers=None, query=None):
        self.app = {"state": state}
        self.remote = "127.0.0.1"
        self.headers = headers or {}
        self.query = query or {}


def test_get_paths_needs_the_key_and_notify_wait_carries_them(state):                   # AC2
    state.paths = [{"kind": "ngrok", "url": "https://abc.ngrok-free.app"}]
    denied: Any = asyncio.run(server.handle_paths(_Req(state)))  # type: ignore[arg-type]
    assert denied.status == 403
    code, _ = state.pairing.mint()
    key = state.pairing.exchange(code, "phone")[1]["device_key"]
    ok: Any = asyncio.run(server.handle_paths(_Req(state, {"X-CB-Device": key})))  # type: ignore[arg-type]
    assert json.loads(ok.body) == {"paths": state.paths}
    poll: Any = _Req(state, {"X-CB-Device": key}, {"since": "0", "wait": "0"})
    waited: Any = asyncio.run(server.handle_notify_wait(poll))
    assert json.loads(waited.body)["paths"] == state.paths
    assert state.snapshot()["paths"] == state.paths


def test_build_app_seeds_the_home_path_and_detects_nothing_in_tests():
    app = server.build_app("t", token="tok", lan={"ip": "192.168.1.169", "subnet": "192.168.1.0/24",
                                                   "url": "http://192.168.1.169:8765"})
    assert app["state"].paths == [{"kind": "lan", "url": "http://192.168.1.169:8765"}]
    assert app.get("port") is None          # no port: `_start_paths` never probes ngrok or tailscale
