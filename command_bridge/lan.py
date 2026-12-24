"""Spec 034: which address is the home Wi-Fi, so `serve --lan` binds that and nothing else.

This PC has several networks at once: Wi-Fi at home, Ethernet on the corporate network when docked,
a VPN adapter, Hyper-V and Tailscale virtual adapters. Binding 0.0.0.0 would put the
microphone on every one of them. So the address is FOUND, by a rule narrow enough to name exactly one
adapter: up, physical medium native 802.11, and an RFC 1918 address. Anything else is never chosen,
and no match means no LAN listener rather than a guess.

DUMB like the rest of the tool: one query (PowerShell on Windows, `ip` on Linux), then a pure function over its rows.
"""
from __future__ import annotations

import ipaddress
import json
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

WIFI_MEDIUM = 9
"""NDIS_PHYSICAL_MEDIUM NativeIEEE802_11, as `Get-NetAdapter` reports `NdisPhysicalMedium`."""

PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
"""RFC 1918. Link-local (169.254/16) and CGNAT (100.64/10, Tailscale) are deliberately absent."""


def is_private_v4(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and any(a in n for n in PRIVATE_NETS)


def choose(adapters: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The Wi-Fi adapter's private IPv4 address, or None. Each row: ip, prefix, medium, status, alias.

    Pure, so the rule is tested against every adapter this PC actually has (spec 034 AC1)."""
    picks = [a for a in adapters
             if str(a.get("status")) == "Up"
             and a.get("medium") == WIFI_MEDIUM
             and is_private_v4(str(a.get("ip") or ""))]
    if not picks:
        return None
    a = sorted(picks, key=lambda r: str(r.get("ip")))[0]
    prefix = int(a.get("prefix") or 24)
    subnet = str(ipaddress.ip_network(f"{a['ip']}/{prefix}", strict=False))
    return {"ip": str(a["ip"]), "prefix": prefix, "subnet": subnet, "alias": a.get("alias")}


_PS = (
    "Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object { "
    "$n = Get-NetAdapter -InterfaceIndex $_.InterfaceIndex -ErrorAction SilentlyContinue; "
    "[pscustomobject]@{ ip=$_.IPAddress; prefix=$_.PrefixLength; alias=$_.InterfaceAlias; "
    "medium=[int]$n.NdisPhysicalMedium; status=[string]$n.Status } } | ConvertTo-Json -Compress"
)


def linux_rows(links: list[dict[str, Any]], is_wifi: Callable[[str], bool]) -> list[dict[str, Any]]:
    """`ip -j -4 addr` as the rows `choose` reads. Only a kernel wireless device gets the 802.11 medium, so Ethernet,
    a VPN or Tailscale is never picked."""
    return [{"ip": a.get("local"), "prefix": a.get("prefixlen"), "alias": link.get("ifname"),
             "medium": WIFI_MEDIUM if is_wifi(str(link.get("ifname"))) else 0,
             "status": "Up" if link.get("operstate") == "UP" else str(link.get("operstate"))}
            for link in links for a in link.get("addr_info") or [] if a.get("family") == "inet"]


def _linux_adapters() -> list[dict[str, Any]]:
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True, timeout=20).stdout
        return linux_rows(json.loads(out or "[]"), lambda name: os.path.isdir(f"/sys/class/net/{name}/wireless"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def adapters() -> list[dict[str, Any]]:
    """This machine's IPv4 adapters (Windows and Linux). Elsewhere, or on any failure, an empty list: the
    caller then finds no Wi-Fi and refuses, which is the safe answer."""
    if sys.platform.startswith("linux"):
        return _linux_adapters()
    if sys.platform != "win32":
        return []
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS],
                             capture_output=True, text=True, timeout=20).stdout
        rows = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return rows if isinstance(rows, list) else [rows]


def detect() -> dict[str, Any] | None:
    return choose(adapters())
