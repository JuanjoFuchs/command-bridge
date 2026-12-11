"""WHERE HE IS SPEAKING FROM, per socket and per utterance (JJ: "I would actually expect
Command Bridge to give you all this telemetry. You should know. How am I speaking to you?" · "like through
the phone or the computer or ... my headset or the speaker phone ... Over the internet or the Wi-Fi").

Pure: the server hands it what each source actually reported, and it returns one `heard_via` dict. The rule (vela,
11:35): where no real signal exists the field is `unknown` or None, never a guess, and every route derived from a
LABEL says so in `source`. What each source can truly report:

* the SERVER, unforgeably: which listener accepted the socket (the home-Wi-Fi one or loopback), and on loopback
  whether the request came straight from this machine or through a front (`security.direct_local`); the front's Host
  names which (a `ts.net` name is Tailscale, an ngrok one ngrok);
* the ANDROID APP: its version (hello), the communication device it routed the call to (`native_state.device`, an
  AudioDeviceInfo type, which in call mode is both the microphone and the output), and from 0.9.3 its default
  network's transport;
* a BROWSER page: the mic track's label, the output it picked (`setSinkId`, labelled from enumerateDevices),
  `navigator.userAgentData.mobile` and, on Android Chrome only, `navigator.connection.type`. A browser exposes no
  transport type for an audio device, so a browser route is read from its label and marked `source: "label"`.
"""
from __future__ import annotations

from typing import Any

from . import native as native_mod

ROUTES = ("bluetooth", "wired", "usb", "headset", "builtin", "speakerphone", "earpiece", "unknown")
"""Every value a `route` can take. `headset` is a headset whose transport the label does not say; `unknown` is no
signal at all (a label of "Default", or none)."""

APP_ROUTES = {
    native_mod.BLUETOOTH_SCO: "bluetooth", native_mod.BLE_HEADSET: "bluetooth",
    native_mod.WIRED_HEADSET: "wired", native_mod.WIRED_HEADPHONES: "wired",
    native_mod.USB_HEADSET: "usb", native_mod.SPEAKER: "speakerphone", native_mod.EARPIECE: "earpiece",
}
"""The app's AudioDeviceInfo type -> route. A real signal: Android says which device the call is on."""

# Read in this order, first hit wins. Only words that name a transport or a kind outright; a label that names two
# ("Headset earpiece") or none ("Default", "Communications") is not guessed at.
# "wired" leads: a label that SAYS wired is wired whatever else it says ("Wired earbuds" is not Bluetooth; mizar,
# 2026-11-15). "buds" is a product word, not a transport, so it counts for Bluetooth only after the words that are.
_LABEL_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("wired", ("wired", "headphone jack", "line in")),
    ("usb", ("usb",)),
    ("bluetooth", ("bluetooth", "hands-free", "handsfree", "airpods", "buds")),
    ("speakerphone", ("speakerphone",)),
    ("builtin", ("built-in", "builtin", "internal", "microphone array", "laptop")),
)
_AMBIGUOUS = (("headset", "earpiece"),)
"""Labels carrying both words of a pair name two things at once (Android Chrome's "Headset earpiece"): unknown."""


def route_from_type(device: Any) -> str:
    """The app's reported communication device -> route; `unknown` when it reported none or a type not listed."""
    if isinstance(device, bool) or not isinstance(device, (int, float)):
        return "unknown"
    return APP_ROUTES.get(int(device), "unknown")


def route_from_label(label: Any) -> str:
    """A browser device label -> route, from the words it actually contains; `unknown` otherwise."""
    if not isinstance(label, str) or not label.strip():
        return "unknown"
    low = label.lower()
    if any(all(w in low for w in pair) for pair in _AMBIGUOUS):
        return "unknown"
    for route, words in _LABEL_WORDS:
        if any(w in low for w in words):
            return route
    if "headset" in low or "headphones" in low:
        return "headset"
    if "earpiece" in low:
        return "earpiece"
    return "unknown"


def network(on_lan: bool, direct_local: bool, host: Any) -> dict[str, Any]:
    """The path this socket took to the server, from where the server accepted it. `front` names the forwarder by
    its Host when it is one it knows, else `other`; never inferred from the peer address alone."""
    if on_lan:
        return {"path": "lan", "front": None}
    if direct_local:
        return {"path": "this_machine", "front": None}
    name = str(host or "").strip().lower().split(":", 1)[0]
    front = ("tailscale" if name.endswith(".ts.net") else
             "ngrok" if ("ngrok" in name) else "other")
    return {"path": "front", "front": front}


PAGE_ROLES = {"app_view": "android_app_view", "spectate": "spectator"}
"""A page that says what it is (shell.html): the app's own WebView (its screen; the app's voice socket is separate)
or a read-only `?spectate` page (a `shot`, a harness). Neither is where he speaks from, so neither is a browser."""

TRANSPORTS = ("wifi", "cellular", "ethernet")
"""Values `transport` may carry; anything else a client sends is dropped to None."""


def _transport(value: Any) -> str | None:
    v = str(value).strip().lower() if isinstance(value, str) else ""
    return v if v in TRANSPORTS else None


def build(*, net: dict[str, Any], native: Any = None, mic: dict | None = None, page: dict | None = None,
          canvas: dict | None = None) -> dict[str, Any]:
    """One socket's `heard_via`.

    `net` is `network(...)`. `native` is the socket's `native.NativeClient` (the app), or None for a page. `mic` is a
    page's hello `mic` block (`device` = the track label, `output` = the sink label). `page` is a page's own report
    (`mobile`: navigator.userAgentData.mobile, `connection`: navigator.connection.type), and for the app its
    `network` transport (0.9.3). `canvas` is `{can_show, visible}` as the server knows it, else unknown (None)."""
    page = page if isinstance(page, dict) else {}
    mic = mic if isinstance(mic, dict) else {}
    if native is not None:
        route = route_from_type(native.device if native.call else None)
        client = "android_app"
        mic_out = {"route": route, "label": native_mod.ROUTE_LABELS.get(native.device) if route != "unknown" else None,
                   "source": "app"}
        # In call mode Android routes the call's input and output to ONE communication device.
        output = dict(mic_out)
        transport = _transport(page.get("network"))
        version = native.app or None
    else:
        mobile = page.get("mobile")
        if page.get("role") in PAGE_ROLES:
            client = PAGE_ROLES[page["role"]]
        elif isinstance(mobile, bool):
            client = "phone_browser" if mobile else "laptop_browser"
        elif net.get("path") == "this_machine":
            client = "laptop_browser"      # a page served straight from this machine runs on it
        else:
            client = "browser"             # no signal for phone vs laptop: not guessed
        label = mic.get("device") if isinstance(mic.get("device"), str) else None
        mic_out = {"route": route_from_label(label), "label": label, "source": "label"}
        out_label = mic.get("output") if isinstance(mic.get("output"), str) else None
        output = {"route": route_from_label(out_label), "label": out_label, "source": "label"}
        transport = _transport(page.get("connection"))
        version = None
    out: dict[str, Any] = {"client": client}
    if version:
        out["app_version"] = version
    out["mic"] = mic_out
    out["output"] = output
    out["network"] = {**net, "transport": transport}
    cv = canvas if isinstance(canvas, dict) else {}
    out["canvas"] = {"can_show": cv.get("can_show") if isinstance(cv.get("can_show"), bool) else None,
                     "visible": cv.get("visible") if isinstance(cv.get("visible"), bool) else None}
    return out


def _d(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def compact(via: Any) -> str | None:
    """The one line an agent reads on every turn, `played` receipt and `say` (vela, 2026-11-15: the full dict is ~350
    chars a socket on every one): `android_app 0.9.3, bluetooth, lan wifi, canvas yes`. A label-read route says so
    (`bluetooth (label)`), an output unlike the mic is named (`out speakerphone`), and anything unknown reads
    `unknown`. The full dict stays in the turn log and `status`."""
    if not isinstance(via, dict):
        return None
    head = str(via.get("client") or "unknown") + (f" {via['app_version']}" if via.get("app_version") else "")
    if via.get("input") == "typed":
        # A line he typed on that device (`input`, set only on a typed turn): no microphone carried it, so the line
        # says `typed` where the mic's route would be, and names no audio route at all.
        parts = [head, "typed"]
    else:
        mic = _d(via.get("mic"))
        route = str(mic.get("route") or "unknown")
        if mic.get("source") == "label" and route != "unknown":
            route += " (label)"
        parts = [head, route]
        out = _d(via.get("output"))
        if out.get("route") not in (None, "unknown", mic.get("route")):
            parts.append(f"out {out['route']}")
    net = _d(via.get("network"))
    path = str(net.get("path") or "unknown")
    if net.get("front"):
        path += f" {net['front']}"
    if net.get("transport"):
        path += f" {net['transport']}"
    parts.append(path)
    cv = _d(via.get("canvas"))
    can, vis = cv.get("can_show"), cv.get("visible")
    parts.append("canvas " + ("unknown" if can is None else "no" if can is False else
                              "yes" if vis is True else "hidden" if vis is False else "yes, visibility unknown"))
    return ", ".join(parts)
