"""Spec 049: every address the phone app can reach this server on, so ONE pairing covers them all.

The app used to store one tunnel URL and one home-Wi-Fi URL, learnt only from a pairing link, so a new
tunnel address meant pairing again. Now the server tells the app its current paths on every connect and
whenever they change, and the app tries them in order: the home Wi-Fi, then ngrok, then any other
tunnel, then Tailscale.

The parsers and the ordering are pure (unit-tested); `detect` does the two local probes. Nothing here
starts, stops or configures a tunnel: the tool still holds no tunnel credentials (security.md).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from . import config

NGROK_API = "http://127.0.0.1:4040/api/tunnels"
"""ngrok's local agent API (the same one `status` reads): loopback, up whenever a tunnel is."""

ORDER = ("lan", "ngrok", "tunnel", "tailscale")
"""JJ, 2026-10-14: *"Wi-Fi, and ngrok is the fallback, and then Tailscale."* `tunnel` is any other
https front asserted with COMMAND_BRIDGE_PUBLIC_URL (cloudflared, a reverse proxy)."""


def _port_of(addr: str) -> str:
    """The port at the end of `8765`, `localhost:8765`, `http://127.0.0.1:8765/`."""
    return str(addr).strip().rstrip("/").rsplit(":", 1)[-1]


def _https_origin(url: str) -> str | None:
    try:
        u = urlsplit(str(url).strip())
    except ValueError:
        return None
    if u.scheme != "https" or not u.netloc:
        return None
    return f"https://{u.netloc}"


def parse_ngrok(data: Any, port: int) -> str | None:
    """The https URL of the ngrok tunnel forwarding to `port`, from the agent API's JSON."""
    tunnels = data.get("tunnels") if isinstance(data, dict) else None
    for tunnel in tunnels if isinstance(tunnels, list) else []:
        if not isinstance(tunnel, dict):
            continue
        addr = str((tunnel.get("config") or {}).get("addr") or "")
        public = _https_origin(str(tunnel.get("public_url") or ""))
        if public and _port_of(addr) == str(port):
            return public
    return None


def parse_tailscale_serve(data: Any, port: int) -> str | None:
    """The https URL `tailscale serve` proxies to `port`, from `tailscale serve status --json`.

    The config is `{"Web": {"<host>:<port>": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}}}}`;
    a foreground `tailscale serve` nests the same shape under `Foreground.<session>`."""
    if not isinstance(data, dict):
        return None
    fg = data.get("Foreground")
    configs = [data] + ([c for c in fg.values() if isinstance(c, dict)] if isinstance(fg, dict) else [])
    for cfg in configs:
        webs = cfg.get("Web")
        for hostport, web in (webs.items() if isinstance(webs, dict) else []):
            handlers = web.get("Handlers") if isinstance(web, dict) else None
            for h in (handlers.values() if isinstance(handlers, dict) else []):
                proxy = str((h or {}).get("Proxy") or "") if isinstance(h, dict) else ""
                if proxy and _port_of(proxy) == str(port):
                    host, _, p = str(hostport).rpartition(":")
                    if not host:
                        host, p = str(hostport), "443"
                    return f"https://{host}" if p in ("", "443") else f"https://{host}:{p}"
    return None


def classify(url: str) -> str:
    """Which kind an https front is, by its host: a tailnet name, an ngrok domain, or another tunnel."""
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith(".ts.net"):
        return "tailscale"
    if host.endswith((".ngrok-free.app", ".ngrok.app", ".ngrok.io", ".ngrok-free.dev", ".ngrok.dev")):
        return "ngrok"
    return "tunnel"


def ordered(lan: str | None, fronts: list[tuple[str, str]]) -> list[dict[str, str]]:
    """The paths in the order the app tries them, one per kind, each validated: the home address as
    given (the LAN listener built it), every tunnel only as an https origin."""
    out: dict[str, str] = {}
    if lan:
        out["lan"] = lan.rstrip("/")
    for kind, url in fronts:
        origin = _https_origin(url)
        if origin and kind in ORDER and kind != "lan" and kind not in out:
            out[kind] = origin
    return [{"kind": k, "url": out[k]} for k in ORDER if k in out]


# --- detection (impure, called off the event loop) ----------------------------------------------
def detect_ngrok(port: int) -> str | None:
    try:
        with urllib.request.urlopen(NGROK_API, timeout=config.PATHS_NGROK_TIMEOUT_S) as resp:
            return parse_ngrok(json.loads(resp.read().decode("utf-8", "replace")), port)
    except Exception:
        return None


def detect_tailscale(port: int) -> str | None:
    """Only asks: `tailscale serve status` reads the local daemon's config and changes nothing. A
    stopped Tailscale (`NoState`), a missing binary or a timeout all mean no Tailscale path."""
    exe = shutil.which("tailscale")
    if not exe:
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        r = subprocess.run([exe, "serve", "status", "--json"], capture_output=True, text=True,
                           timeout=config.PATHS_TAILSCALE_TIMEOUT_S, creationflags=flags)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        return parse_tailscale_serve(json.loads(r.stdout), port)
    except Exception:
        return None


def detect(port: int | None, lan: str | None) -> list[dict[str, str]]:
    """Every path right now, in order. An asserted COMMAND_BRIDGE_PUBLIC_URL counts as one too."""
    fronts: list[tuple[str, str]] = []
    if port is not None:
        n = detect_ngrok(int(port))
        if n:
            fronts.append(("ngrok", n))
    asserted = config.public_url()
    if asserted and _https_origin(asserted):
        fronts.append((classify(asserted), asserted))
    if port is not None:
        t = detect_tailscale(int(port))
        if t:
            fronts.append(("tailscale", t))
    return ordered(lan, fronts)
