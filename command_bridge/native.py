"""Spec 044: the server's half of the Android app's primitive protocol — every POLICY decision the
app used to make in Kotlin, made here so changing it needs no APK.

The app keeps only what Android forces to be native (mic, playback, audio mode/route, notifications,
the foreground service) and does what a `{"type": "native", "op": ...}` directive says. This module
is pure: it turns the session's facts and the app's reports into directives. `server.py` only wires
it to the socket. Two of the rules here were APK releases before this existed — spec 043's "the orb
off hangs up the call" and spec 040's "Heard you" — and the spec's acceptance test is that each
would now be an edit to this file alone.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

PROTOCOL = 1
"""The primitive protocol this server drives. An app advertising a higher one is driven at this one;
the ops it lists are the contract, so a newer app's extra ops are simply never sent."""

# android.media.AudioDeviceInfo.TYPE_* — the app reports raw types, the policy names them.
EARPIECE, SPEAKER, WIRED_HEADSET, WIRED_HEADPHONES, BLUETOOTH_SCO, USB_HEADSET, BLE_HEADSET = 1, 2, 3, 4, 7, 22, 26

ROUTE_PREFERENCE = (BLUETOOTH_SCO, BLE_HEADSET, WIRED_HEADSET, USB_HEADSET, WIRED_HEADPHONES, SPEAKER)
"""Spec 032/033: a headset if one is connected, else the loudspeaker — NEVER the earpiece by default
(JJ: "now it's using the headset as if I were speaking on the phone"). The earpiece is
reachable only as his explicit pick."""

ROUTE_LABELS = {
    SPEAKER: "Speaker", EARPIECE: "Phone (earpiece)", BLUETOOTH_SCO: "Bluetooth",
    BLE_HEADSET: "Bluetooth LE", WIRED_HEADSET: "Wired headset", WIRED_HEADPHONES: "Wired headphones",
    USB_HEADSET: "USB headset",
}
"""The caret's choices, in the order it lists them."""


@dataclass
class NativeClient:
    """One connected app that declared the primitive protocol, and what it last reported."""
    protocol: int
    ops: set[str]
    app: str = ""
    foreground: bool = False
    devices: list[int] = field(default_factory=list)
    mic: bool = False
    call: bool = False
    device: int | None = None
    mic_error: str | None = None
    hands: dict[str, int] = field(default_factory=dict)
    # Spec 047: what this app was last told per lane — (count, text) — so only a change is sent.
    unread: dict[str, tuple[int, str]] = field(default_factory=dict)
    # Spec 049: the path list this app was last given.
    paths: list[dict[str, str]] | None = None
    # Whether any `native_state` has arrived on this socket: until one does, the server knows neither its outputs
    # nor its route, so its player is not ready (`player_ready`).
    reported: bool = False
    # When this app last had to take the call route (its hello, the channel opening), on the monotonic clock: the
    # start of the wait `server._native_ready_bound` gives up on.
    warm_since: float = 0.0
    # Whether that give-up was already stamped for this wait.
    bound_spent: bool = False

    def as_status(self) -> dict[str, Any]:
        return {"protocol": self.protocol, "app": self.app, "ops": sorted(self.ops),
                "foreground": self.foreground, "devices": list(self.devices), "mic": self.mic,
                "call": self.call, "device": self.device, "mic_error": self.mic_error}


def from_hello(msg: dict) -> NativeClient | None:
    """The `native` block of a `hello`, or None for a browser or an app before the protocol."""
    n = msg.get("native")
    if not isinstance(n, dict):
        return None
    try:
        protocol = int(n.get("protocol") or 0)
    except (TypeError, ValueError):
        return None
    if protocol < 1:
        return None
    ops = {str(o) for o in (n.get("ops") or []) if isinstance(o, str)}
    return NativeClient(protocol=min(protocol, PROTOCOL), ops=ops, app=str(n.get("app") or ""))


def apply_report(client: NativeClient, msg: dict) -> None:
    """Adopt a `native_state` report. Missing fields keep their last value."""
    client.reported = True
    if "foreground" in msg:
        client.foreground = bool(msg["foreground"])
    if isinstance(msg.get("devices"), list):
        client.devices = [int(d) for d in msg["devices"] if isinstance(d, (int, float))]
    if "mic" in msg:
        client.mic = bool(msg["mic"])
    if "call" in msg:
        client.call = bool(msg["call"])
    if "device" in msg:
        d = msg["device"]
        client.device = int(d) if isinstance(d, (int, float)) else None
    if "mic_error" in msg:
        client.mic_error = str(msg["mic_error"]) if msg["mic_error"] else None


def choose_route(devices: list[int], picked: int | None) -> int | None:
    """His pick when that output is present, else the automatic rule."""
    if picked is not None and picked in devices:
        return picked
    return next((t for t in ROUTE_PREFERENCE if t in devices), None)


def wanted_audio(channel_open: bool, client: NativeClient, picked: int | None) -> dict[str, Any]:
    """SPEC 043, AS POLICY. A VOICE_COMMUNICATION mic and call mode are a phone CALL to Android and
    to a car over Bluetooth HFP, so both are held only while the channel is open. JJ:
    "when I turn the orb off, what I want is to close all those channels. So that I can continue
    listening to music or doing other stuff in the car." """
    hold = bool(channel_open)
    return {"mic": hold, "call": hold, "device": choose_route(client.devices, picked) if hold else None}


def player_ready(channel_open: bool, client: NativeClient, picked: int | None) -> bool:
    """Whether a clip sent to this app now would come out where he can hear it.

    The app plays through the call route the server drives: call mode on the output `wanted_audio` picks. Until its
    report shows that call held on that output, a clip plays to no route, or to the earpiece, and its track still runs
    to the end and receipts `played`. The app's hello comes before its first report, so a clip waits for the report.

    An app the server does not route (no `audio` op) routes itself, so it is always ready; with the channel closed
    nothing plays, so nothing waits on it. The mic is not part of it: a mic that failed to open must not silence him."""
    if "audio" not in client.ops or not channel_open:
        return True
    if not client.reported or not client.call:
        return False
    want = wanted_audio(channel_open, client, picked)["device"]
    return want is None or client.device == want


def audio_directive(want: dict[str, Any]) -> dict[str, Any]:
    return {"type": "native", "op": "audio", **want}


def audio_if_needed(channel_open: bool, client: NativeClient, picked: int | None) -> list[dict]:
    """The `audio` directive when what the app reports differs from what the policy wants, else
    nothing — so a report that only confirms the last directive does not start a loop. A mic that
    failed to open is not retried on every report: the app reports again only on a change."""
    if "audio" not in client.ops:
        return []
    want = wanted_audio(channel_open, client, picked)
    have = {"mic": client.mic, "call": client.call, "device": client.device if client.call else None}
    return [] if have == want else [audio_directive(want)]


def routes_payload(client: NativeClient | None, picked: int | None) -> dict[str, Any]:
    """What the page's output caret shows: the outputs the phone has, and the one in use (or that
    would be once the channel opens)."""
    devices = client.devices if client else []
    available = [{"type": t, "label": label} for t, label in ROUTE_LABELS.items() if t in devices]
    current = (client.device if client and client.call and client.device is not None
               else choose_route(devices, picked))
    return {"type": "native_routes", "available": available, "current": current}


def _lane_title(name: str) -> str:
    return name[:1].upper() + name[1:] if name else name


def _notify(client: NativeClient, key: str, style: str, title: str, text: str, lane: str = "") -> list[dict]:
    """`lane`: the agent a reply typed into this notification goes to. An app that can take one (the `reply` op) gets
    a notification per agent, so a newer clip from another never changes who a half-typed reply is for."""
    if "notify" not in client.ops:
        return []
    out = {"type": "native", "op": "notify", "key": key, "style": style, "title": title, "text": text}
    if lane and "reply" in client.ops:
        out.update(key=f"{key}:{lane}", lane=lane)
    return [out]


def unread_directives(client: NativeClient, held: dict[str, list[dict]], colours: dict[str, str],
                      *, initial: bool = False) -> list[dict]:
    """SPEC 047: the per-lane unread counts the app shows in its notifications and on its launcher
    badge. A lane's unread count is its held REGULAR clips — an intent-only backlog is a supersedable
    "on it…" (spec 012) and is not unread, the same emphasis as the page's card badge. Only a change
    from what this app was last told is sent; a rise while the app is not in front rings, anything else
    updates silently; `initial` (the picture on connect) never rings."""
    if "unread" not in client.ops:
        return []
    want: dict[str, tuple[int, str]] = {}
    for lane, clips in (held or {}).items():
        regular = [c for c in clips or [] if not (c.get("header") or {}).get("intent")]
        if regular:
            newest = regular[-1].get("header") or {}
            want[str(lane)] = (len(regular), str(newest.get("text") or regular[-1].get("text") or ""))
    out = []
    for lane in sorted(set(want) | set(client.unread)):
        count, text = want.get(lane, (0, ""))
        before = client.unread.get(lane, (0, ""))
        if (count, text) == before:
            continue
        if count:
            client.unread[lane] = (count, text)
        else:
            client.unread.pop(lane, None)
        out.append({"type": "native", "op": "unread", "lane": lane, "count": count,
                    "title": f"{_lane_title(lane)} · {count} waiting", "text": text,
                    "color": colours.get(lane),
                    "alert": bool(count > before[0] and not client.foreground and not initial)})
    return out


def paths_directive(client: NativeClient, paths: list[dict[str, str]]) -> list[dict]:
    """SPEC 049: every address this server can be reached on, in the order the app tries them. Sent
    when it differs from what this app was last given, so a new tunnel URL needs no re-pair."""
    if "paths" not in client.ops or client.paths == paths:
        return []
    client.paths = [dict(p) for p in paths]
    return [{"type": "native", "op": "paths", "paths": [dict(p) for p in paths]}]


def on_broadcast(payload: dict[str, Any], client: NativeClient, *, channel_open: bool,
                 picked: int | None, held: dict[str, list[dict]] | None = None,
                 colours: dict[str, str] | None = None) -> list[dict]:
    """The directives one driven app gets alongside a broadcast, sent BEFORE the payload itself.
    Every notification rule the app used to hold is here."""
    kind = payload.get("type")
    if kind == "channel":
        out = []
        if "awake" in client.ops:
            out.append({"type": "native", "op": "awake", "on": bool(channel_open)})
        if "audio" in client.ops:
            # Always sent on a channel change, not only on a difference: the app may not have
            # reported yet since its last change, and the directive is idempotent.
            out.append(audio_directive(wanted_audio(channel_open, client, picked)))
        return out
    if kind == "turn":
        # SPEC 040 (JJ: "whenever you do recognize me when I say something, I would like a
        # notification with what has been transcribed from me"). `turn` is only ever a FINAL turn.
        text = str(payload.get("text") or "")
        if payload.get("addressed") and text.strip() and not client.foreground:
            lane = _lane_title(str(payload.get("lane") or ""))
            return _notify(client, "heard", "quiet", f"Heard you → {lane}" if lane else "Heard you", text)
        return []
    if kind == "audio_header":
        # A spoken clip while he is in another app: who said it, and what (a cue is punctuation).
        text = str(payload.get("text") or "")
        if client.foreground or payload.get("cue") or not text:
            return []
        lane = str(payload.get("lane") or "")
        who = _lane_title(lane or str(payload.get("agent") or "Agent"))
        return _notify(client, "speak", "alert", who, text, lane)
    if kind == "lane_waiting":
        if "unread" in client.ops:
            # Spec 047: the per-lane unread notification replaces "raised a hand" for an app that
            # can render it. It is built from the server's whole hold, not this one payload.
            return unread_directives(client, held or {}, colours or {})
        # A heads-up only when a lane's hand count goes UP (spec 032 review NICE 6).
        lane = str(payload.get("lane") or "an agent")
        now = int(payload.get("waiting") or 0)
        before = client.hands.get(lane, 0)
        client.hands[lane] = now
        if now > before and not client.foreground:
            return _notify(client, "speak", "alert", f"{_lane_title(lane)} raised a hand",
                           "Switch to that lane to hear it.")
        return []
    return []


# --- his output pick, kept across restarts -----------------------------------------------------
def pick_path(session_dir: str) -> str:
    return os.path.join(session_dir, "native.json")


def load_pick(session_dir: str) -> int | None:
    try:
        with open(pick_path(session_dir), encoding="utf-8") as f:
            v = json.load(f).get("route")
        return int(v) if isinstance(v, (int, float)) else None
    except (OSError, ValueError, AttributeError):
        return None


def save_pick(session_dir: str, route: int | None) -> None:
    os.makedirs(session_dir, exist_ok=True)
    with open(pick_path(session_dir), "w", encoding="utf-8") as f:
        json.dump({"route": route}, f)
