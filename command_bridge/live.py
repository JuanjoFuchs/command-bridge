"""Live frames: a frame that is one self-contained folder, which CB hosts and talks to, and nothing more.

JJ: "I don't want the templates to be part of Command Bridge." · "Command
Bridge only holds the ability to render a live frame and the communication channel and protocol back through it, and
that's it." · "the frame itself should be self-contained into a single thing." · "yes, I love live
frames."

A live frame is a folder `<lane>/<frame>.live/` holding:
    live.json   the MANIFEST: {"page": "index.html", "actions": {name: {"argv": [...], "args": [...], "timeout_s"?}}}
    index.html  its page, with its own CSS, JS and libraries beside it; CB shows it in a sandboxed iframe
    data.json   {"version": n, "data": {...}}: what its scripts returned last, written by CB
    its scripts the commands its actions run

THE CHANNEL. CB pushes {data, version, viewport} into the page; the page posts {action, args, version} back. One action
= one run of its command with one JSON object on stdin (PROTOCOL 1):
    {"protocol": 1, "action", "args", "data", "frame", "lane", "who", "version",
     "context": {"running_lanes", "roster", "session_dir", "viewport"}}
and one back on stdout: {"data": {...}, "result": {...}} or {"error": {"code", "message", "hint"}}.
This replaced the template "frame apps" (retired JJ: "I don't want the templates to be part of
Command Bridge"): no look, no template engine, no app registry; the frame's own page draws its data.

THE TRUST (vela 12:28, approved). A folder's scripts run on his machine, and the folder sits in a lane folder any agent
writes. So an action runs only if all four hold:
 1. PINNED: the sha256 of every file in the folder but data.json matches a pin in live-pins.json in LIVE_HOME (CB's
    config dir, never a lane folder). `command-bridge live trust <frame> --lane <l>` pins it, stamped `live_trusted`;
    any byte change voids it. All of it, not only the argv's files: a script imports the modules beside it. And it
    runs from a verified copy in LIVE_HOME/live-run/, so what runs is exactly what was pinned.
 2. ARGV from the manifest only: argv[0] an interpreter ({python}, {node}), no other argument an absolute path, a
    `..` or a path leaving the folder, no code or preload flag; no shell; the minimal env.
 3. VERSION: an act at the version the page was drawn at; a stale one is a `conflict`.
 4. RATE: at most RATE_MAX acts per frame per RATE_WINDOW_S, a refusal stamped `live_rate_limited`. A live frame
    may act on its own (a chart refreshing itself), so the cap is what keeps a looping one off his machine.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from . import config, timing

PROTOCOL = 1
DEFAULT_TIMEOUT_S = 20.0
DEFAULT_MAX_BYTES = 2_000_000
STDERR_KEEP = 4000
ENV_BASICS = ("PATH", "PATHEXT", "SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "HOME", "USERPROFILE", "TEMP", "TMP",
              "TMPDIR", "LANG", "LC_ALL")
"""All an action's environment holds (vela 11-18 13:03): enough to start a program and find a temp dir, never the CB
token or the .env."""
FOLDER_SUFFIX = ".live"
MANIFEST = "live.json"
DATA = "data.json"
RATE_MAX = 30
RATE_WINDOW_S = 60.0
"""A live chart refreshing every two seconds is inside the cap; a frame looping on its own act is not."""
EVERY_MIN_S = 60.0
"""The shortest `every_s` a manifest may ask for: the server runs a scheduled action on his machine whether or not
anyone looks, so a board can't ask for more than one run a minute. A shorter value is raised to this."""
SCHEDULE_WHO = "schedule"
"""Who a scheduled run is stamped as (`live_action`, the script's `who`): no agent asked for it."""
INTERPRETERS = {"{python}": lambda: sys.executable, "{node}": lambda: shutil.which("node") or "node"}
"""The only programs a live frame's action may start: CB's own python, and node."""
CODE_FLAGS = ("--eval", "--print", "--require", "--import", "--loader", "--experimental-loader", "-c", "-m", "-e",
              "-p", "-r")
"""Interpreter flags that run code from the command line, or preload a module, instead of a pinned file: refused as a
PREFIX, so the joined forms count too (`-cCODE`, `-mmod`, `--eval=...`, `-r./pre.js`; mizar's B2/B3 on c5133c0)."""
PYTHON_FLAGS = ["-B", "-E", "-s"]
"""How {python} starts a live frame's script: no bytecode written, no PYTHON* variables, no user site-packages, and (with
`-X pycache_prefix=` into the run dir, added at run time) no bytecode read from anywhere a lane can write. Not -I: it
drops the script's own folder from sys.path, and that folder is pinned whole, so its modules are the trusted ones."""
NAME_RE = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}"

_acts: dict[str, deque] = {}
_acts_guard = threading.Lock()


# --- running a command (from the retired apps.py, unchanged in what it guarantees) ----------------------------------

class ActionError(Exception):
    """An action refused or failed: `code` to branch on, `why` in words."""

    def __init__(self, code: str, why: str):
        super().__init__(why)
        self.code, self.why = code, why


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(key: str) -> threading.Lock:
    """One lock per frame: two acts on one frame never interleave."""
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def atomic_write(path: Path, text: str) -> None:
    """Write to a temp file beside it, then rename over it: a reader never sees half a file. The `.tmp` suffix is one
    the canvas watcher ignores."""
    from .canvas import folder as canvas_folder
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    canvas_folder.replace(tmp, path)        # waits out the watcher holding the file open (WinError 5)


def script_env() -> dict[str, str]:
    """An action's whole environment: the basics. Never the token, never the .env."""
    env = {k: os.environ[k] for k in ENV_BASICS if k in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the command and anything it started: a timeout or a flood is ended, not ignored."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, 9)
    except Exception:  # noqa: BLE001 — fall back to the one we know
        pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def run_command(argv: list[str], payload: dict, timeout_s: float, cwd: str,
                max_bytes: int = DEFAULT_MAX_BYTES) -> dict:
    """Run one action's command under the protocol. Returns its parsed reply, or raises ActionError: `app_timeout`,
    `app_flood` (stdout past max_bytes), `app_failed` (could not start, exited non-zero, or not one JSON object)."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=script_env(), cwd=cwd, start_new_session=os.name != "nt")
    except OSError as exc:
        raise ActionError("app_failed", f"could not start {Path(argv[0]).name}: {exc}") from None
    out, err = bytearray(), bytearray()
    flood = threading.Event()

    def pump_out() -> None:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                return
            out.extend(chunk)
            if len(out) > max_bytes:
                flood.set()
                _kill_tree(proc)
                return

    def pump_err() -> None:
        assert proc.stderr is not None
        while True:
            chunk = proc.stderr.read(65536)
            if not chunk:
                return
            err.extend(chunk)
            del err[:-STDERR_KEEP]

    def feed() -> None:
        # Its own thread, under the same clock as the run: a pipe holds ~4 KB on Windows, so a blocking write of a big
        # payload to a script that never reads it would hang the act with the frame's lock held (mizar on 908b0ed).
        try:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(payload).encode("utf-8"))
            proc.stdin.close()
        except (OSError, ValueError):
            pass

    readers = [threading.Thread(target=f, daemon=True) for f in (pump_out, pump_err, feed)]
    for t in readers:
        t.start()
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        raise ActionError("app_timeout", f"the frame's command took over {timeout_s:g} s and was stopped") from None
    for t in readers:
        t.join(timeout=5)
    if flood.is_set():
        raise ActionError("app_flood", f"the frame's command wrote over {max_bytes} bytes and was stopped")
    tail = err.decode("utf-8", "replace").strip()[-300:]
    if proc.returncode != 0:
        raise ActionError("app_failed", f"the frame's command exited {proc.returncode}" + (f": {tail}" if tail else ""))
    try:
        reply = json.loads(out.decode("utf-8"))
    except ValueError:
        raise ActionError("app_failed", "the frame's command did not print one JSON object"
                          + (f" ({tail})" if tail else "")) from None
    if not isinstance(reply, dict):
        raise ActionError("app_failed", "the frame's command printed JSON that is not an object")
    return reply


def folder_of(lane_dir: Path, frame: str) -> Path:
    return Path(lane_dir) / f"{frame}{FOLDER_SUFFIX}"


def frames(lane_dir: Path) -> list[str]:
    """The live frames in a lane folder: each `<id>.live/` folder that holds a manifest."""
    d = Path(lane_dir)
    if not d.is_dir():
        return []
    return sorted(p.name[:-len(FOLDER_SUFFIX)] for p in d.iterdir()
                  if p.is_dir() and p.name.endswith(FOLDER_SUFFIX) and (p / MANIFEST).is_file())


def manifest(folder: Path) -> dict | None:
    try:
        m = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(m, dict) or not isinstance(m.get("actions", {}), dict):
        return None
    acts = {}
    for name, a in (m.get("actions") or {}).items():
        argv = a.get("argv") if isinstance(a, dict) else None
        if isinstance(name, str) and isinstance(argv, list) and argv and all(isinstance(x, str) for x in argv):
            names = [str(x) for x in (a.get("args") or []) if isinstance(x, str)]
            acts[name] = {"argv": argv, "args": names,
                          "timeout_s": float(a.get("timeout_s") or DEFAULT_TIMEOUT_S),
                          "every_s": _every(a.get("every_s"), names)}
    page = m.get("page") if isinstance(m.get("page"), str) else "index.html"
    return {"page": page, "actions": acts}


def schedule(canvas_root: Path) -> list[tuple[str, str, str, float]]:
    """Every scheduled action in a session's canvas: (lane, frame, action, every_s), for each live frame folder
    directly in a lane folder whose manifest gives an action `every_s`. A BOARD KEEPS ITSELF CURRENT WHILE HIDDEN
    (JJ: "make sure that the task frame ... is recent and works"): a live board's page
    refreshes it only while drawn, and the canvas stops drawing a frame 24 h stale, so without the server running it a
    board nobody looked at froze, and stayed frozen. Trust is still checked by `act` on every run."""
    out: list[tuple[str, str, str, float]] = []
    try:
        lanes = sorted(p for p in Path(canvas_root).iterdir() if p.is_dir())
    except OSError:
        return out
    for lane_dir in lanes:
        try:
            folders = sorted(p for p in lane_dir.iterdir() if p.name.endswith(FOLDER_SUFFIX) and p.is_dir())
        except OSError:
            continue
        for folder in folders:
            m = manifest(folder)
            for name, a in ((m or {}).get("actions") or {}).items():
                if a.get("every_s"):
                    out.append((lane_dir.name, folder.name[:-len(FOLDER_SUFFIX)], name, a["every_s"]))
    return out


def _every(v: Any, args: list[str]) -> float | None:
    """An action's schedule (`every_s` in the manifest), or None. Only an action that takes no args can run on a
    schedule, since nobody is there to supply them; a value under EVERY_MIN_S is raised to it."""
    if args or isinstance(v, bool) or not isinstance(v, (int, float)) or not v > 0:
        return None
    return max(float(v), EVERY_MIN_S)


class Refused(Exception):
    def __init__(self, code: str, why: str, hint: str = ""):
        super().__init__(why)
        self.code, self.why, self.hint = code, why, hint


def _inside(folder: Path, rel: str) -> Path | None:
    """`rel` resolved inside the folder (symlinks followed), or None when it leaves it."""
    if not rel or Path(rel).is_absolute() or rel.startswith(("/", "\\")) or ":" in rel:
        return None
    if ".." in Path(rel.replace("\\", "/")).parts:
        return None
    p = (folder / rel).resolve()
    try:
        p.relative_to(folder.resolve())
    except ValueError:
        return None
    return p


def checked_argv(folder: Path, argv: list[str]) -> tuple[list[str], list[str]]:
    """The command to run and the folder files it names (the pinned ones). Raises Refused `bad_argv`."""
    if argv[0] not in INTERPRETERS:
        raise Refused("bad_argv", f"{argv[0]!r} is not an interpreter a live frame may start "
                                  f"(one of {sorted(INTERPRETERS)})")
    out, files = [INTERPRETERS[argv[0]]()] + (PYTHON_FLAGS if argv[0] == "{python}" else []), []
    script_seen = False
    for a in argv[1:]:
        if a.startswith("-") and not script_seen:   # an interpreter option: before the script
            if a.startswith(CODE_FLAGS):
                raise Refused("bad_argv", f"{a[:20]!r} runs or preloads code from the command line, not a pinned file")
            out.append(a)
            continue
        if a.startswith("-"):                       # after it, the script's own option
            out.append(a)
            continue
        script_seen = True
        p = _inside(folder, a)
        if p is None:
            raise Refused("bad_argv", f"{a!r} is outside the frame's folder")
        if p.is_file():
            files.append(p.relative_to(folder.resolve()).as_posix())
        out.append(a)
    if not files:   # with no script the interpreter would run what it reads on stdin: the request, as code
        raise Refused("bad_argv", "the action names no script file in the frame's folder")
    return out, files


_REPARSE_POINT = 0x400   # FILE_ATTRIBUTE_REPARSE_POINT: a junction is one, and 3.11's is_symlink() says False for it


def _linked(entry: os.DirEntry) -> bool:
    if entry.is_symlink():
        return True
    try:
        return bool(getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & _REPARSE_POINT)
    except OSError:
        return True


def frame_files(folder: Path) -> list[str]:
    """Every file in a live frame's folder but data.json, as folder-relative posix paths: what the pin hashes and what
    `canvas copy` carries. Raises Refused `linked_entry` on any entry that resolves outside the folder, and on any linked
    folder at all (a junction or a symlink to a directory). mizar on 20c9b01 (vela 14:03): copytree followed a Windows
    junction, `x.live/j -> C:/Users/<you>`, into the lead's lane, where every file under it became servable. A frame
    needs no linked folder; refusing one also ends a junction to its own parent, which would walk forever."""
    root = folder.resolve()
    files: list[str] = []

    def walk(d: Path, prefix: str) -> None:
        with os.scandir(d) as it:
            entries = sorted(it, key=lambda e: e.name)
        for e in entries:
            rel = f"{prefix}{e.name}"
            if e.is_dir(follow_symlinks=False) or (_linked(e) and Path(e.path).is_dir()):
                if _linked(e):
                    raise Refused("linked_entry", f"{rel!r} is a linked folder (a junction or a symlink); "
                                                  "a live frame holds its own files")
                walk(Path(e.path), rel + "/")
                continue
            if _inside(root, rel) is None:
                raise Refused("linked_entry", f"{rel!r} resolves outside the frame's folder")
            if Path(e.path).is_file() and rel != DATA:
                files.append(rel)

    walk(root, "")
    return sorted(files)


def _pinned_files(folder: Path, m: dict) -> list[str]:
    """EVERY file in the folder but data.json, bytecode included. Not just the argv's files: a script imports what is
    beside it, and a stray `json.pyc` or a forged `__pycache__` entry would run instead of the source (mizar's B8/B9).
    The scripts never run from here (they run from a verified copy, `act`), so nothing legitimate ever writes a .pyc
    into the folder: one there is foreign and voids the pin. A page edit needs a new pin too: one command. Every argv
    is checked here as well, and a link out of the folder is refused (`frame_files`)."""
    for a in m["actions"].values():
        checked_argv(folder, a["argv"])
    return frame_files(folder)


def _digest_bytes(items: list[tuple[str, bytes]]) -> str:
    h = hashlib.sha256()
    for name, data in sorted(items):
        h.update(name.encode("utf-8") + b"\0")
        h.update(data)
        h.update(b"\0")
    return h.hexdigest()


def digest(folder: Path, files: list[str]) -> str:
    return _digest_bytes([(name, (folder / name).read_bytes()) for name in files])


def run_root() -> Path:
    """Where an act's verified copy runs: CB's config dir, never a lane folder."""
    return Path(config.live_home()) / "live-run"


OLD_APP_SUFFIXES = (".app.json", ".data.json", ".look.tpl")
"""What a retired template frame app left beside its `<frame>.html` (retired JJ)."""


def old_app_frames(canvas_root: Path) -> list[dict]:
    """Every retired template frame app still in a lane folder, for doctor: {lane, frame, files}. Its page now draws as
    a plain html frame whose buttons do nothing; the way out is a live frame (`<frame>.live/`) and removing these."""
    out = []
    root = Path(canvas_root)
    if not root.is_dir():
        return out
    for lane in sorted(p for p in root.iterdir() if p.is_dir()):
        found: dict[str, list[str]] = {}
        for p in sorted(lane.iterdir()):
            for suf in OLD_APP_SUFFIXES:
                if p.is_file() and p.name.endswith(suf) and len(p.name) > len(suf):
                    found.setdefault(p.name[:-len(suf)], []).append(p.name)
        out += [{"lane": lane.name, "frame": f, "files": files} for f, files in sorted(found.items())]
    return out


def node_modules_above(root: Path) -> list[str]:
    """Every `node_modules` in a folder above the run root. Node resolves a bare require by walking up from the script,
    so one there would load unpinned code into a pinned action (mizar on bef8eae): doctor fails on any."""
    out = []
    for parent in Path(root).resolve().parents:
        nm = parent / "node_modules"
        if nm.is_dir():
            out.append(str(nm))
    return out


def copy_verified(folder: Path, files: list[str], dest: Path) -> str:
    """Copy the files into `dest`, hashing the bytes AS WRITTEN, and return that digest: what runs is exactly what was
    checked, with no window between the check and the run (vela 12:58 on mizar's B8-B10)."""
    items = []
    for name in files:
        data = (folder / name).read_bytes()
        out = dest / name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        items.append((name, data))
    return _digest_bytes(items)


def pins_path() -> Path:
    """Beside CB's app registry in its config dir: never a lane folder."""
    return Path(config.live_home()) / "live-pins.json"


def pins() -> list[dict]:
    try:
        doc = json.loads(pins_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [p for p in doc if isinstance(p, dict) and isinstance(p.get("digest"), str)] if isinstance(doc, list) else []


def trust(lane_dir: Path, frame: str, ctx: dict) -> dict:
    """Pin a live frame's manifest and scripts, so its actions may run. Prints what it pins; stamped."""
    lane_dir = Path(lane_dir)
    folder = folder_of(lane_dir, frame)
    m = manifest(folder)
    if m is None:
        return {"trusted": False, "code": "no_live_frame",
                "error": f"{frame} is not a live frame: no {folder.name}/{MANIFEST} in lane {lane_dir.name}"}
    try:
        files = _pinned_files(folder, m)
    except Refused as exc:
        return {"trusted": False, "code": exc.code, "error": exc.why}
    d = digest(folder, files)
    entry = {"digest": d, "lane": lane_dir.name, "frame": frame, "files": files, "who": ctx.get("who"),
             "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    keep = [p for p in pins() if not (p.get("lane") == lane_dir.name and p.get("frame") == frame)
            and p.get("digest") != d]
    path = pins_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(keep + [entry], indent=1))
    # What the pin lets run UNATTENDED, said at the moment of consent: a scheduled action runs on his machine whether
    # or not any page is open (review of a47a763, finding 3).
    sched = {name: a["every_s"] for name, a in m["actions"].items() if a.get("every_s")}
    timing.stamp(ctx.get("session") or "main", "live_trusted", lane=lane_dir.name, frame=frame, digest=d,
                 who=ctx.get("who"), files=files, schedule=sched)
    return {"trusted": True, "digest": d, "files": files, "frame": frame, "lane": lane_dir.name, "schedule": sched}


def _rate_ok(key: str) -> bool:
    now = time.monotonic()
    with _acts_guard:
        q = _acts.setdefault(key, deque())
        while q and now - q[0] > RATE_WINDOW_S:
            q.popleft()
        if len(q) >= RATE_MAX:
            return False
        q.append(now)
        return True


# --- on the canvas -------------------------------------------------------------------------------------------------

WEB_TYPES = {".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".css": "text/css",
             ".js": "text/javascript", ".mjs": "text/javascript", ".json": "application/json",
             ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".gif": "image/gif", ".webp": "image/webp", ".woff": "font/woff", ".woff2": "font/woff2",
             ".map": "application/json", ".txt": "text/plain; charset=utf-8"}
"""What `/canvas/live/<lane>/<frame>/<path>` serves from the folder: the page's own web files. Never the manifest,
the data (it comes by the channel) or a script an action runs."""
PAGE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'none'; form-action 'none'; "
            "frame-ancestors 'self'; base-uri 'none'")
"""A live page loads only its own folder's files and has no network: no fetch, no socket, no form. The channel
(postMessage to the canvas page) is its only way out."""


LIVE_KIT = ("<script>(() => {"
            "addEventListener('keydown', e => {"
            "  if (e.ctrlKey || e.altKey || e.metaKey || e.shiftKey || e.repeat) return;"
            "  const t = e.target;"
            "  if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;"
            "  if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;"
            "  e.preventDefault();"
            "  parent.postMessage({ type: 'cb-live-key', key: e.key }, '*');"
            "});"
            "})();</" + "script>")
"""CB's own few lines added to a live frame's PAGE as it is served (as ANIM_DRIVER is to an animation; vela 12:43):
with focus inside the frame, Left / Right still step the canvas. Only those two keys, never while typing, with a
modifier or held; the canvas page takes them only from that frame's own window (page.py liveMessage)."""


# --- the frame's key: its own files on his phone over the home Wi-Fi ----------------------------------------------
# A live frame runs in an iframe sandboxed to scripts, so its document has an opaque origin, and its own requests for its
# sibling files carry no cookie: to a browser they are cross-site, and the page's cookie is SameSite=Strict. From
# another device they would be refused with no credential, by the home Wi-Fi's gate and by the key gate alike. So the
# canvas builds the frame's src with a key in its PATH, which every relative URL inherits.

KEY_RE = re.compile(r"^/canvas/live/([^/]+)/([^/]+)/(?:@([^/]+)/)?~([0-9a-f]{32})/")
"""A keyed live-frame path: /canvas/live/<lane>/<frame>/@<session>/~<key>/<file>. The session and the key sit right
under their frame, so a key opens that frame's folder in that session and no other. Every relative URL the frame's page
loads inherits both, which is how its sibling files reach the right session's canvas: a `?session=` on the page's own
src is not inherited by them. (`@<session>/` may be absent on an older src: the request's own session then counts.)"""

_ANY_KEY = re.compile(r"/~[^/]*")


def frame_key(secret: str | None, session: str, lane: str, frame: str) -> str | None:
    """The key in one live frame's path: an HMAC-SHA256 of the token over its session, lane and frame, 32 hex, never
    the token itself. Each part is length-prefixed, so lane "ab" with frame "c" can never sign as lane "a" with frame
    "bc". It opens only GETs of that frame's own web files (server._lan_gate, canvas.aio.handle_live_file)."""
    if not secret:
        return None
    msg = "live-frame\n" + "".join(f"{len(p)}:{p}" for p in (session, lane, frame))
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _session_name(name: str) -> str | None:
    """A session named in a path, as the canvas keys it, or None when it cannot be one (store.resolve_session)."""
    from . import store
    if not name:
        return None        # (an empty name is no session: resolve_session would read it as the default)
    try:
        return store.resolve_session(name)
    except ValueError:
        return None


def keyed_frame(payload: dict, secret: str | None, session: str) -> dict:
    """A frame as it goes out to ONE page: a live frame's src gains its session (`@<session>/`) and, on a server with a
    token, its key for that token in that session. Anything else goes out as it is. The frame record itself holds the
    plain path (`frame_record`), so no key is stored, logged in a record, or read back by an agent, and each server in a
    process keys with its own token (the canvas's records are shared by the process)."""
    if payload.get("kind") != "live":
        return payload
    try:
        c = json.loads(str(payload.get("content") or ""))
    except ValueError:
        return payload
    src = c.get("src") if isinstance(c, dict) else None
    lane, fid = str(payload.get("lane") or ""), str(payload.get("id") or "")
    plain = f"/canvas/live/{lane}/{fid}/"
    if not isinstance(src, str) or not src.startswith(plain) or src[len(plain):len(plain) + 1] in ("~", "@"):
        return payload
    key = frame_key(secret, session, lane, fid)
    route = f"@{session}/" + (f"~{key}/" if key else "")
    return {**payload, "content": json.dumps({**c, "src": f"{plain}{route}{src[len(plain):]}"}, sort_keys=True)}


def key_opens(path: str, secret: str | None, session: str) -> bool:
    """Whether a request path carries the right key for the frame it names, in the session the path names (else
    `session`, the request's own). Constant-time compare."""
    m = KEY_RE.match(path)
    if not m:
        return False
    sess = _session_name(m.group(3)) if m.group(3) is not None else session
    want = frame_key(secret, sess, m.group(1), m.group(2)) if sess else None
    return bool(want and hmac.compare_digest(m.group(4), want))


def route_of(rel: str, secret: str | None, session: str, lane: str, frame: str) -> tuple[str, str] | None:
    """A served path's session and file: a leading `@<session>/` names the session (else `session`, the request's own),
    and a `~<key>/` after it is taken off once it proves to be this frame's key in that session. None for a session
    name that cannot be one or a key that is not this frame's. A path with no key passes: the gates asked
    any caller from another device for one before here."""
    sess = session
    if rel.startswith("@"):
        name, _, rel = rel.partition("/")
        sess = _session_name(name[1:]) or ""
        if not sess or not rel:
            return None
    if not rel.startswith("~"):
        return sess, rel
    key, _, rest = rel.partition("/")
    want = frame_key(secret, sess, lane, frame)
    if not rest or not want or not hmac.compare_digest(key[1:], want):
        return None
    return sess, rest


def mask_key(path: str) -> str:
    """A path with any `~<key>` segment masked, for a log line: a key is a credential and is never written down."""
    return _ANY_KEY.sub("/~…", path)


def served_bytes(folder: Path, path: Path) -> bytes:
    """A served file's bytes: the frame's page with LIVE_KIT appended, anything else as it is on disk."""
    data = path.read_bytes()
    m = manifest(Path(folder))
    page = _page_file(Path(folder), m) if m else None
    if page is not None and page == path:
        data += LIVE_KIT.encode("utf-8")
    return data


def served_file(folder: Path, rel: str) -> Path | None:
    """The folder file a live page may load, or None: inside the folder, a web type, never the manifest or data."""
    folder = Path(folder)
    p = _inside(folder, rel)
    if p is None or not p.is_file() or p.name in (MANIFEST, DATA) or p.suffix.lower() not in WEB_TYPES:
        return None
    m = manifest(folder)
    for a in (m or {}).get("actions", {}).values():   # an action's own script is never the page's (mizar's B6)
        for arg in a["argv"][1:]:
            q = _inside(folder, arg)
            if q is not None and q == p:
                return None
    return p


def _page_file(folder: Path, m: dict) -> Path | None:
    p = _inside(folder, m["page"])
    return p if p is not None and p.is_file() else None


def signature(folder: Path) -> tuple[int, int] | None:
    """What the watcher compares between scans: the newest mtime and the total size of the manifest, the page and the
    data. A new version or a page edit moves it; None when it is not a live frame (no manifest)."""
    mt, size = 0, 0
    names = [MANIFEST, DATA]
    m = manifest(folder)
    if m is None:
        return None
    names.append(m["page"])
    for n in names:
        try:
            st = (folder / n).stat()
        except OSError:
            continue
        mt, size = max(mt, st.st_mtime_ns), size + st.st_size
    return mt, size


def frame_record(folder: Path, lane: str) -> tuple[dict, str] | None:
    """The canvas frame for a live frame folder, plus its content hash: kind `live`, content a JSON object {src,
    data, version, size}. `src` is cache-busted by the page's bytes, so a page edit reloads the iframe and a new
    version only re-sends the data."""
    folder = Path(folder)
    if not folder.is_dir():
        return None
    m = manifest(folder)
    page = _page_file(folder, m) if m else None
    if m is None or page is None:
        return None
    try:
        page_bytes = page.read_bytes()
        raw_m = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    size = raw_m.get("size") if isinstance(raw_m, dict) else None
    size = size if (isinstance(size, list) and len(size) == 2 and all(isinstance(x, (int, float)) for x in size)) \
        else None
    doc = read_data(folder)
    fid = folder.name[:-len(FOLDER_SUFFIX)]
    rel = page.relative_to(folder.resolve()).as_posix()
    v = hashlib.sha256(page_bytes).hexdigest()[:10]
    # The plain path: the key goes in as the frame goes out to a page (`keyed_frame`), with that server's token.
    content = json.dumps({"src": f"/canvas/live/{lane}/{fid}/{rel}?v={v}", "data": doc.get("data") or {},
                          "version": doc.get("version") or 0, "size": size}, sort_keys=True)
    sig = signature(folder) or (0, 0)
    return ({"id": fid, "kind": "live", "content": content, "title": "", "file": folder.name,
             "mtime": sig[0] / 1e9}, hashlib.sha256(content.encode("utf-8")).hexdigest())


def viewport_of(vp: Any) -> dict | None:
    """The canvas size the frame is drawn on, as its script sees it: {width, height} in CSS px, or None with no
    measurement (vela 12:13: an app sizes itself to the real screen). Only the two numbers."""
    if not isinstance(vp, dict):
        return None
    w, h = vp.get("width"), vp.get("height")
    ok = all(isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 for x in (w, h))
    return {"width": w, "height": h} if ok else None


def _canonical(v: Any) -> str:
    """A value as canonical JSON text: keys sorted, and true, 1 and 1.0 kept apart (Python's == would call them equal)."""
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def read_data(folder: Path) -> dict:
    try:
        d = json.loads((folder / DATA).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = None
    return d if isinstance(d, dict) else {"version": 0, "data": {}}


def act(lane_dir: Path, frame: str, action: str, args: dict, ctx: dict, version: int | None = None) -> dict:
    """Run one action of a live frame, under the four rules above. Never raises. The envelope:
    {ok, data (its `result`), error: {code, message, hint} | None, version, frame, action, args, ms}."""
    t0 = time.monotonic()
    lane_dir = Path(lane_dir)
    folder = folder_of(lane_dir, frame)
    base = {"frame": frame, "action": action, "args": args}

    def done(ok: bool, data: Any, err: tuple[str, str, str] | None, ver: Any = None) -> dict:
        return {**base, "ok": ok, "data": data, "version": ver,
                "error": {"code": err[0], "message": err[1], "hint": err[2]} if err else None,
                "ms": round((time.monotonic() - t0) * 1000)}

    trust_hint = f"command-bridge live trust {frame} --lane {lane_dir.name}"
    m = manifest(folder)
    if m is None:
        return done(False, None, ("no_live_frame", f"{frame} is not a live frame in lane {lane_dir.name}", ""))
    a = m["actions"].get(action)
    if a is None:
        return done(False, None, ("not_in_manifest", f"{frame}'s manifest names no action {action!r}", ""))
    if not isinstance(args, dict) or any(k not in a["args"] for k in args):
        return done(False, None, ("bad_args", f"{action} takes {a['args'] or 'no args'}, got {sorted(args or {})}", ""))
    try:
        argv, _ = checked_argv(folder, a["argv"])
        files = _pinned_files(folder, m)
    except Refused as exc:
        return done(False, None, (exc.code, exc.why, trust_hint))
    if digest(folder, files) not in {p["digest"] for p in pins()}:
        return done(False, None, ("not_trusted", f"{frame}'s scripts are not pinned, or changed since they were",
                                  trust_hint))
    key = str(folder.resolve())
    if not _rate_ok(key):
        timing.stamp(ctx.get("session") or "main", "live_rate_limited", lane=lane_dir.name, frame=frame,
                     action=action, max=RATE_MAX, window_s=RATE_WINDOW_S, who=ctx.get("who"))
        return done(False, None, ("rate_limited", f"{frame} acted over {RATE_MAX} times in {RATE_WINDOW_S:g} s", ""))
    with _lock(key):
        cur_doc = read_data(folder)
        v = cur_doc.get("version")
        cur = v if isinstance(v, int) else 0
        # EVERY act states the version it saw (mizar's B5): one with none would skip the check. The CLI reads it.
        if version is None or version != cur:
            return done(False, None, ("conflict", f"the frame changed (version {cur}, the act saw {version})",
                                      "it has been redrawn: act again at its version"), cur)
        payload = {"protocol": PROTOCOL, "action": action, "args": {str(k): str(x) for k, x in args.items()},
                   "data": cur_doc.get("data") or {}, "frame": frame, "lane": lane_dir.name, "who": ctx.get("who"),
                   "version": cur,
                   "context": {"running_lanes": list(ctx.get("lanes") or []), "roster": ctx.get("roster") or {},
                               "session_dir": str(ctx.get("session_dir") or ""),
                               "viewport": viewport_of(ctx.get("viewport"))}}
        # RUN EXACTLY THE BYTES THAT WERE PINNED (vela 12:58, mizar's B8-B10): a fresh copy in CB's own run dir, hashed
        # as written and checked against the pin; the manifest re-read from that copy; the command run there. Nothing
        # in the lane folder (a .pyc, a node_modules above it, a file swapped after the check) is ever loaded.
        import tempfile
        root = run_root()
        root.mkdir(parents=True, exist_ok=True)
        run = Path(tempfile.mkdtemp(prefix=f"{frame[:20]}-", dir=root))
        try:
            if copy_verified(folder, files, run) not in {p["digest"] for p in pins()}:
                return done(False, None, ("not_trusted", f"{frame} changed while it was being checked", trust_hint),
                            cur)
            rm = manifest(run)
            ra = (rm or {}).get("actions", {}).get(action)
            if ra is None:
                return done(False, None, ("not_trusted", f"{frame}'s manifest changed while it was being checked",
                                          trust_hint), cur)
            try:
                argv, _ = checked_argv(run, ra["argv"])
            except Refused as exc:
                return done(False, None, (exc.code, exc.why, trust_hint), cur)
            above = node_modules_above(root) if ra["argv"][0] == "{node}" else []
            if above:   # node would walk up to these from the run dir (mizar 13:21; doctor's `live` check says so too)
                return done(False, None, ("unsafe_environment",
                                          f"a node_modules above {root} would load unpinned code: {', '.join(above)}",
                                          "move or remove it; `command-bridge doctor` (check live) lists them"), cur)
            if ra["argv"][0] == "{python}":   # its bytecode, if any, lives and dies in the run dir
                argv = argv[:1] + ["-X", f"pycache_prefix={run / '.pyc'}"] + argv[1:]
            try:
                reply = run_command(argv, payload, ra["timeout_s"], str(run))
            except ActionError as exc:
                return done(False, None, (exc.code, exc.why, "the frame kept its last data"), cur)
        finally:
            shutil.rmtree(run, ignore_errors=True)
        new, e = reply.get("data"), reply.get("error")
        if isinstance(e, dict):
            return done(False, None, (str(e.get("code") or "app_refused"), str(e.get("message") or "the app refused"),
                                      str(e.get("hint") or "")), cur)
        if not isinstance(new, dict):
            return done(False, None, ("app_failed", "the frame's command returned no data object", ""), cur)
        # THE SAME DATA IS NOT A NEW VERSION (vela 2026-11-20 10:32): a frame that refreshes itself while he looks
        # would otherwise re-send an unchanged board to every open page and redraw it each time. Nothing is written,
        # the version stays, and `changed` says which it was. A frame that never wrote data (version 0) always writes.
        # Compared as canonical JSON text, not with ==, which calls True == 1 == 1.0 and False == 0 (mizar on ae0dc5e):
        # a value that changes type is a change the page must see. Key order alone is not.
        if cur > 0 and _canonical(new) == _canonical(cur_doc.get("data")):
            # ...but it IS fresh (JJ: "one that is recent and works"): the data was
            # just confirmed current, so its age starts again. A touch, not a write: the version and the bytes stay,
            # so no page redraws, and the canvas counts the frame fresh from here (folder.fresh_at, the watcher's
            # touch). Without it a board whose tasks didn't change aged out after 24 h however often it refreshed.
            try:
                os.utime(folder / DATA)
            except OSError:
                pass
            return {**done(True, reply.get("result"), None, cur), "changed": False}
        atomic_write(folder / DATA, json.dumps({"version": cur + 1, "data": new}, indent=1))
        return {**done(True, reply.get("result"), None, cur + 1), "changed": True}
