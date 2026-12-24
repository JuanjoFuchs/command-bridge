"""WHAT THE SERVER WRITES DOWN NAMES NO KEY. A page's address carries the key that opens the server (`?token=`), and the log writes
each address whole, the asked one and the one it came from, into a file or the system's journal that outlives the key.

So a value in an address is shown only when its name is in SHOWN; any other name keeps its place with `…` for its value.
A list of what may show, not of what must hide: a parameter added later is hidden until somebody has looked at it."""
import logging
import os
import re
import sys
from typing import Any

SHOWN = frozenset({"session", "lane", "lead", "view", "since", "before", "limit", "wait", "ms", "down_ms", "holds", "by",
                   "load", "reconnect", "msg_since", "v"})
_VALUE = re.compile(r"([?&;])([^=&;\s\"]*)=([^&;\s\"]*)")
_ENCODED = re.compile(r"(?i)(token%(?:25)*3D)[^&;\s\"]*")      # an address inside an address, encoded once or more
_PLAIN = re.compile(r"[\w.,:-]*\Z")


def clean(text: str) -> str:
    """`text` with the value of every address parameter not in SHOWN left out. PURE."""
    def keep(m: re.Match) -> str:
        return m[0] if m[2] in SHOWN and _PLAIN.match(m[3]) else f"{m[1]}{m[2]}=…"
    return _ENCODED.sub(r"\1…", _VALUE.sub(keep, text))


def in_journal(stream: Any = None) -> bool:
    """Does what this process prints go into the system's journal? systemd names the journal's end of the stream it hands
    a service, by device and inode, so a program the service started with its own output reads False."""
    try:
        at = os.fstat((stream or sys.stdout).fileno())
    except (OSError, ValueError, AttributeError):
        return False
    return os.environ.get("JOURNAL_STREAM") == f"{at.st_dev}:{at.st_ino}"


def start_lines(host: str, port: int, token: str, journal: bool) -> list[str]:
    """The address to open, first thing `serve` prints: whole, or without its key when it would stay in the journal. PURE."""
    at = f"command-bridge serving   http://{host}:{port}/"
    if journal:
        return [at, "  ^ this log is kept, so the key is left out: `command-bridge status` on this computer gives the "
                    "whole address, as `url`"]
    return [f"{at}?token={token}",
            "  ^ GIVE THIS URL to whoever will talk — including the ?token=, which the mic needs"]


class _Clean(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = clean(record.getMessage()), ()
        for name in ("first_request_line", "request_header"):      # aiohttp puts the parts beside the line too
            part = getattr(record, name, None)
            if isinstance(part, str):
                setattr(record, name, clean(part))
            elif isinstance(part, dict):
                setattr(record, name, {k: clean(v) if isinstance(v, str) else v for k, v in part.items()})
        return True


_CLEAN = _Clean()


def access_log() -> logging.Logger:
    """aiohttp's own request log, which never writes a key."""
    log = logging.getLogger("aiohttp.access")
    log.addFilter(_CLEAN)                                  # (the same one twice is added once)
    return log
