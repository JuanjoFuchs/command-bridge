"""A SCRIPT'S SUBCOMMAND IS A VERB IT DECLARES, NEVER A WORD BY ITS PLACE.

The word after `python tools/notes.py` is notes.py's subcommand (JJ: "we want to have full detail of what things of
within Python are being run" · "two, three levels deep") only when the script's own text declares it: in that place
a user also types names, branches, sites and secrets, and the fleet's command boxes draw that word on his page. A verb
is code, read from the script itself: argparse's `add_parser("verb")`, a click or typer `command("verb")` or a bare
`@x.command()` over `def verb`, or a comparison of its first argument with the verb (`sys.argv[1] == "verb"`,
`case "verb"`, PowerShell's `'verb' {` in a switch). The same rule as the colony's own gatherer, so both
draw one call alike.

Fails closed: a script that is not a local file here (relative with no folder, missing, unreadable) declares nothing,
so it gets no subcommand. A network path (UNC, `//host`, `\\\\?\\UNC`, a mapped network drive) is never opened: a path
in a logged command must not make this process reach another host, which on Windows also offers it his credentials.
"""
from __future__ import annotations

import ctypes
import os
import re
import stat
import sys

HEAD_BYTES = 64 * 1024
"""Only the script's head is read: verbs are declared near the top, and a large file must not cost a large read."""

SUBCOMMAND = re.compile(r"^[a-z][a-z0-9-]*$")
"""The word right after a script, as typed, that may be a verb: a plain lowercase name, never a path, flag or value."""

_VERB = r"([a-z][a-z0-9-]*)"
_DECLARES = [
    re.compile(rf"\badd_parser\(\s*[\"']{_VERB}[\"']"),
    re.compile(rf"\.command\(\s*(?:name\s*=\s*)?[\"']{_VERB}[\"']"),
    re.compile(rf"\bargv\[[0-2]\]\s*===?\s*[\"']{_VERB}[\"']"),
    re.compile(rf"[\"']{_VERB}[\"']\s*===?\s*(?:sys\.)?(?:process\.)?argv\[[012]\]"),
    re.compile(rf"\bcase\s+[\"']{_VERB}[\"']"),
    re.compile(rf"^\s*[\"']{_VERB}[\"']\s*\{{", re.M),
]
# (a bare `@app.command()` names its command after the function under it, underscores as hyphens)
_BARE_COMMAND = re.compile(r"\.command\(\s*\)\s*\n(?:\s*@[^\n]*\n)*\s*(?:async\s+)?def\s+([a-z][a-z0-9_]*)")

_cache: dict[str, tuple[float, frozenset[str]]] = {}
_DRIVE_REMOTE = 4


def is_network(path: str) -> bool:
    """A path on another host: UNC (`\\\\host\\share`, `//host/share`), a device path (`\\\\?\\`, `\\\\.\\`, which can name
    UNC too), or on Windows a drive letter mapped to a network share. Decided without touching the path."""
    p = path.replace("/", "\\")
    if p.startswith("\\\\"):
        return True
    if sys.platform == "win32" and len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        try:
            return ctypes.windll.kernel32.GetDriveTypeW(f"{p[0]}:\\") == _DRIVE_REMOTE
        except (AttributeError, OSError):
            return True
    return False


def through_link(path: str) -> bool:
    """Whether any folder on the path, or the file, is a symlink or a junction, or is missing: then the script declares
    nothing. Walked FROM THE DRIVE ROOT DOWN, one component at a time with lstat, stopping at the first link: an lstat
    of a deeper path makes the system pass through every folder above it, so a junction into a share higher up would
    be followed before a check of the full path could refuse it. Each lstat here only crosses folders already read as
    plain. Resolving the link instead (os.path.realpath) opens its target, the very network touch this refuses."""
    drive, rest = os.path.splitdrive(os.path.abspath(path))     # a string operation: nothing is touched
    cur = drive + os.sep
    for part in [x for x in re.split(r"[\\/]+", rest) if x]:
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except OSError:
            return True                                          # not there: nothing further is touched
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def declared_verbs(path: str) -> frozenset[str]:
    """The verbs a script file declares, from its first HEAD_BYTES; empty when it is not a local file here, or is
    reached through a link."""
    if is_network(path) or through_link(path):
        return frozenset()
    try:
        st = os.stat(path)
    except OSError:
        return frozenset()
    if not os.path.isfile(path):
        return frozenset()
    hit = _cache.get(path)
    if hit and hit[0] == st.st_mtime:
        return hit[1]
    try:
        with open(path, "rb") as fh:
            text = fh.read(HEAD_BYTES).decode("utf-8", "replace")
    except OSError:
        return frozenset()
    verbs = {m.group(1) for rx in _DECLARES for m in rx.finditer(text)}
    verbs |= {m.group(1).replace("_", "-") for m in _BARE_COMMAND.finditer(text)}
    if len(_cache) > 500:
        _cache.clear()
    _cache[path] = (st.st_mtime, frozenset(verbs))
    return _cache[path][1]


def where(script: str, folder: str | None) -> str | None:
    """The script as typed, found from `folder` when it is relative; None when it can't be placed."""
    if os.path.isabs(script) or is_network(script):
        return script
    return os.path.join(folder, script) if folder else None


def declares(script: str, word: str, folder: str | None) -> bool:
    """Whether `word` is a verb the script `script` (as typed) declares, a relative script found from `folder`."""
    path = where(script, folder)
    return bool(path) and SUBCOMMAND.match(word) is not None and word in declared_verbs(path)
