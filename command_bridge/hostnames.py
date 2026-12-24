"""command_bridge.hostnames: which names this server answers to (security.md, "A request names this server").

A request's Host must be a loopback name, the address its connection came in on, the name `serve --host` was given, or
a front that leads here. `X-Forwarded-Host` is never read: only the Host decides.

A front is learned, never forgotten while the process lives: one probe that fails must not shut his phone out. A name
nobody knows makes the server look again, at most every ASK_EVERY_S (ASK_FIRST_S until the first is found), so a tunnel started after `serve` is let in on
its first request.
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import time
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from . import config, paths

ASK_EVERY_S = 3.0
"""The shortest time between two looks at the tunnels that a request can cause. A look runs the tailscale CLI, so it is
bounded; short, because a front of his that just came up waits at most this long."""

ASK_FIRST_S = 0.5
"""The same while no front has been found yet: at boot the tunnels come up after the server."""

LOOPBACK_NAMES = frozenset({"localhost"})
EMULATOR = "10.0.2.2"
"""What an Android emulator calls the machine it runs on. An address, so no name can stand for it."""

_HOST = re.compile(r"^(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9_.-]+))(?::\d{1,5})?$")


def name_of(host: str | None) -> str:
    """The name in a Host header: lower case, no port, no brackets, no closing dot. "" for anything malformed. PURE."""
    m = _HOST.match(str(host or "").strip())
    return (m[1] or m[2]).lower().removesuffix(".") if m else ""


def _address(name: str | None) -> Any:
    """`name` as an IP address, an IPv4 one carried in IPv6 as the IPv4 it is; None when it is not an address. PURE."""
    try:
        ip = ipaddress.ip_address(str(name or ""))
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def accepted(host: str | None, local_ip: str | None, names: Iterable[str]) -> bool:
    """Is `host` a name this server goes by? `local_ip` is the address the connection was accepted on, which no client
    writes; `names` are the fronts and the name it listens on. The port is not compared: a forwarded port is still this
    machine. PURE."""
    name = name_of(host)
    if not name:
        return False
    ip = _address(name)
    if ip is not None:
        return ip.is_loopback or name == EMULATOR or ip == _address(local_ip)
    return name in LOOPBACK_NAMES or name in names


class Hosts:
    """The names one server has learned, and when it last looked for more."""

    def __init__(self) -> None:
        self.learned: set[str] = set()
        self.asked_at = float("-inf")
        self._look: asyncio.Task | None = None

    def listen(self, host: str | None) -> None:
        """The host `serve` binds, when it is a name (an address is known from the connection itself)."""
        name = name_of(host)
        if name and _address(name) is None:
            self.learned.add(name)

    def learn_paths(self, found: Iterable[Any]) -> None:
        """The names in the path list the server keeps for the phone app (`paths.detect`)."""
        for p in found:
            url = p.get("url") if isinstance(p, dict) and p.get("kind") != "lan" else None
            try:
                name = name_of(urlsplit(str(url or "")).hostname)
            except ValueError:
                continue
            if name:
                self.learned.add(name)

    def known(self) -> set[str]:
        return self.learned | paths.front_names(None, None, None, [config.public_url()])

    async def ask(self, port: int | None) -> None:
        """Look at the tunnels now, unless that was just done. Every request that asks while a look
        runs waits for that one, and one that gives up does not end it. A look that fails teaches nothing."""
        if port is None:                                  # a test's app: nothing serves, so nothing fronts it
            return
        if self._look is None or self._look.done():
            if time.monotonic() - self.asked_at < (ASK_EVERY_S if self.learned else ASK_FIRST_S):
                return
            self.asked_at = time.monotonic()
            self._look = asyncio.create_task(self._learn(port))
        await asyncio.shield(self._look)

    async def _learn(self, port: int) -> None:
        try:
            self.learned |= await asyncio.get_running_loop().run_in_executor(None, paths.detect_names, port)
        except Exception:  # noqa: BLE001 — what was learned stays
            pass
