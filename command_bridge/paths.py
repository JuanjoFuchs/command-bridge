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
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from . import config

NGROK_API = "http://127.0.0.1:4040/api/tunnels"
"""ngrok's local agent API (the same one `status` reads): loopback, up whenever a tunnel is."""

ORDER = ("lan", "ngrok", "tunnel", "tailscale")
"""JJ: *"Wi-Fi, and ngrok is the fallback, and then Tailscale."* `tunnel` is any other
https front asserted with COMMAND_BRIDGE_PUBLIC_URL (cloudflared, a reverse proxy)."""


def _port_of(addr: str) -> str:
    """The port in `8765`, `localhost:8765`, `http://127.0.0.1:8765/voice`; "" when it names none."""
    a = str(addr).strip()
    try:
        port = urlsplit(a if "://" in a else f"//{a}" if ":" in a else f"//x:{a}").port
    except ValueError:
        return ""
    return str(port) if port else ""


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


def front_names(port: int | None, ngrok: Any, serve: Any, asserted: Iterable[str]) -> set[str]:
    """PURE. The host name of every front that leads to `port`: each ngrok tunnel, each Tailscale serve address (not
    only the first, which is all the phone app needs), and the asserted URLs. An odd answer names nothing."""
    urls = [str(u or "") for u in asserted]
    tunnels = ngrok.get("tunnels") if isinstance(ngrok, dict) else None
    for t in tunnels if isinstance(tunnels, list) else []:
        cfg = t.get("config") if isinstance(t, dict) else None
        if isinstance(cfg, dict) and _port_of(cfg.get("addr") or "") == str(port):
            urls.append(str(t.get("public_url") or ""))
    if isinstance(serve, dict):
        configs = [c for c in _configs(serve) if isinstance(c, dict)]
        configs = [{k: c[k] for k in ("Web", "TCP") if isinstance(c.get(k), dict)} for c in configs]
        urls += [f"https://{at}" for c in configs for at in c.get("Web") or {} if _leads_to(configs, at, port)]
    out = set()
    for u in urls:
        try:
            host = urlsplit(u.strip()).hostname
        except ValueError:
            continue
        if host:
            out.add(host.lower().removesuffix("."))
    return out


AUDIENCES = {"public": "the public internet", "tailnet": "your tailnet only",
             "unknown": "unknown, treat as the public internet"}
"""Who an address lets in, and the words `status` and `doctor` say it with."""


def _configs(serve: dict) -> list[Any]:
    """`serve` and every foreground config inside it: each has the same shape."""
    nested = serve.get("Foreground") or {}
    inner = nested.values() if isinstance(nested, dict) else [None]
    return [serve, *(x for c in inner for x in (_configs(c) if isinstance(c, dict) else [None]))]


def _leads_to(configs: list[dict], hostport: str, port: int | None) -> bool:
    """Does this served address lead to `port` here, as a web proxy or a plain TCP forward?"""
    targets: list[Any] = []
    for cfg in configs:
        web = (cfg.get("Web") or {}).get(hostport)
        handlers = web.get("Handlers") if isinstance(web, dict) else None
        targets += [h.get("Proxy") for h in (handlers.values() if isinstance(handlers, dict) else []) if isinstance(h, dict)]
        tcp = (cfg.get("TCP") or {}).get(hostport.rpartition(":")[2])
        targets.append(tcp.get("TCPForward") if isinstance(tcp, dict) else None)
    return any(t and _port_of(t) == str(port) for t in targets)


def audience(url: str, port: int | None, serve: Any) -> str:
    """PURE. Who can reach `url`, one of AUDIENCES. `serve` is `serve_config()`'s answer. `tailnet` only when Tailscale
    serves this very address and has no funnel on at all. A funnel on it, or on another address that leads to `port`, is
    `public`, as a public tunnel's own domain is. A funnel to anything else is `unknown`: what answers there may pass
    requests on to `port`. So is everything not read here: never the milder word on a guess."""
    try:
        u = urlsplit(url)
        host, at = (u.hostname or "").lower(), u.port or 443
    except ValueError:
        return "unknown"
    if classify(url) == "ngrok" or host.endswith(".trycloudflare.com"):
        return "public"
    if u.scheme != "https" or not host.endswith(".ts.net") or not isinstance(serve, dict):
        return "unknown"
    configs = _configs(serve)
    if not all(isinstance(c, dict) and all(isinstance(c.get(k) or {}, dict) for k in ("Web", "TCP", "AllowFunnel"))
               for c in configs):
        return "unknown"
    here = f"{host}:{at}"
    funnels = [h for c in configs for h, on in (c.get("AllowFunnel") or {}).items() if on is not False]
    if any(h.lower() == here or _leads_to(configs, h, port) for h in funnels):
        return "public"
    return "tailnet" if not funnels and any(here in (c.get("Web") or {}) for c in configs) else "unknown"


def classify(url: str) -> str:
    """Which kind an https front is, by its host: a tailnet name, an ngrok domain, or another tunnel."""
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith(".ts.net"):
        return "tailscale"
    if host.endswith((".ngrok-free.app", ".ngrok.app", ".ngrok.io", ".ngrok-free.dev", ".ngrok.dev")):
        return "ngrok"
    return "tunnel"


def ordered(lan: str | None, fronts: list[tuple[str, str]], pin: str | None = None) -> list[dict[str, str]]:
    """The paths in the order the app tries them, one per kind, each validated: the home address as
    given (the LAN listener built it), every tunnel only as an https origin. The home path carries the
    pin of the certificate it answers with, so an app that learns a new home address learns how to trust it."""
    out: dict[str, str] = {}
    if lan:
        out["lan"] = lan.rstrip("/")
    for kind, url in fronts:
        origin = _https_origin(url)
        if origin and kind in ORDER and kind != "lan" and kind not in out:
            out[kind] = origin
    return [{"kind": k, "url": out[k], **({"pin": pin} if k == "lan" and pin else {})}
            for k in ORDER if k in out]


# --- detection (impure, called off the event loop) ----------------------------------------------
def _ngrok_json() -> Any:
    """What ngrok's local agent API answers, or None."""
    try:
        with urllib.request.urlopen(NGROK_API, timeout=config.PATHS_NGROK_TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None


def detect_ngrok(port: int) -> str | None:
    try:
        return parse_ngrok(_ngrok_json(), port)
    except Exception:
        return None


def detect_names(port: int) -> set[str]:
    """Every name this server is fronted by right now. The settings file is read again, so a COMMAND_BRIDGE_PUBLIC_URL
    set while serving counts without a restart."""
    asserted = [config.public_url(), str(config.read_env_file().get("COMMAND_BRIDGE_PUBLIC_URL") or "")]
    return front_names(port, _ngrok_json(), serve_config(), asserted)


def serve_config() -> Any:
    """What `tailscale serve status --json` answers. Only asks: it reads the local daemon's config and changes nothing.
    None when Tailscale is stopped (`NoState`), missing, or too slow."""
    exe = shutil.which("tailscale")
    if not exe:
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        r = subprocess.run([exe, "serve", "status", "--json"], capture_output=True, text=True,
                           timeout=config.PATHS_TAILSCALE_TIMEOUT_S, creationflags=flags)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        return json.loads(r.stdout)
    except Exception:
        return None


def detect_tailscale(port: int) -> str | None:
    """The https URL `tailscale serve` proxies to `port`, or None."""
    try:
        return parse_tailscale_serve(serve_config(), port)
    except Exception:
        return None


def front_audience(url: str, port: int | None) -> str:
    """`audience`, asking Tailscale only about a tailnet name."""
    return audience(url, port, serve_config() if classify(url) == "tailscale" else None)


def detect(port: int | None, lan: str | None, pin: str | None = None) -> list[dict[str, str]]:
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
    return ordered(lan, fronts, pin)
