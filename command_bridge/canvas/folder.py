"""The canvas on disk as a FOLDER OF NATIVE FILES, one folder per lane (spec 022).

    sessions/<session>.canvas/<lane>/
        plan.mmd          a mermaid frame          (its id is its stem: `plan`)
        notes.md          a markdown frame
        board.html        an html frame
        ink-0.ink.svg     a human sketch (spec 015)
        costs.vl.json     a vega-lite chart
        index.json        TOOL-OWNED: id / file / x / y / shown — never content

**A frame is a file, and the extension is its render kind** (TC4). There is no `render` field
anywhere, because a second place that says what a frame is would be a second thing to drift. An
agent draws by writing the file with its normal Edit/Write tools — full language tooling, nothing
escaped into a JSON string — and the watcher (`watcher.py`) turns the change into a frame op.

**The id is the filename stem.** Spec 022 KD7 asked for an id stamped INSIDE each file so the index
is a rebuildable cache. The stem gives the same guarantee — identity survives the index being lost —
without the tool writing into a file an agent is in the middle of editing (a write-back races the
agent's own Edit and trips its "file changed since read" guard). So the index is rebuildable from
the directory listing alone, and two files with one stem (`plan.mmd` + `plan.md`) are the duplicate-id
finding `doctor` reports.

**The index carries position only** (FR4). Content lives in exactly one place — the file — which is
the whole point: the old store copied every frame's content into one global JSON, so it lived twice
and the surviving copy was the least legible one. `shown` is when an agent last put the frame in front of
him, for the expiry below: written here, never onto the file's mtime, because touching a frame file trips
the "file changed since read" guard of whichever agent is about to edit it and reads as an edit to
everything else that goes by the mtime.

**A frame nobody has edited or shown for a day is hidden, never moved** (JJ). The file and its
index entry stay; the server just does not send it to the page. `expired` is the one rule.

**Writes are atomic** (NFR3): same-directory temp, fsync, `os.replace` — for the index and for every
frame file the TOOL writes (a generator such as `chart`, the human's ink, migration). The index write
is debounced on a background thread exactly as the old single-file store was, so no HTTP handler ever
waits on a disk.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from ..config import CANVAS_REPACK_GAP_FRAMES, CANVAS_REPACK_GAP_PX, canvas_frame_max_age_s

INDEX = "index.json"
VERSION = 1
DEBOUNCE = 1.0

# The old single-document store (the "before" of spec 022). Only `migrate` reads it now.
LEGACY_FILE = Path.home() / ".command-bridge-canvas.json"

# Extension -> render kind. Checked LONGEST FIRST, so a compound suffix (`.ink.svg`, `.vl.json`)
# wins over the plain one it ends with.
KINDS: list[tuple[str, str]] = sorted([
    (".ink.svg", "ink"),
    (".vl.json", "vega"), (".vega.json", "vega"),
    (".mmd", "mermaid"), (".mermaid", "mermaid"),
    (".md", "markdown"), (".markdown", "markdown"),
    (".html", "html"), (".htm", "html"),
    (".svg", "svg"),
    (".txt", "text"),
    (".png", "image"), (".jpg", "image"), (".jpeg", "image"), (".gif", "image"),
    (".webp", "image"),
    # An ANIMATION: one self-contained html file that sets `window.duration` and defines
    # `window.seek(t)`; the page plays it in a sandboxed iframe. Longer than `.html`, so it wins.
    (".anim.html", "anim"),
    # A LIVE FRAME: a FOLDER `<id>.live/` holding its page, data, manifest and scripts (live.py). The one kind that
    # is a folder: `is_frame` and `read_frame` take it only as one.
    (".live", "live"),
], key=lambda kv: -len(kv[0]))


LIVE_SUFFIX = ".live"


def is_frame(p: Path, is_dir: bool | None = None) -> bool:
    """A frame on disk: a file of a known kind, or a live frame folder (`<id>.live/` with its manifest)."""
    kk = kind_of(p.name)
    if not kk or ignored(p.name) or bookkeeping(p.name):
        return False
    d = p.is_dir() if is_dir is None else is_dir
    if kk[0] == "live":
        from .. import live
        return d and (p / live.MANIFEST).is_file()
    return not d

# Kind -> the extension the TOOL writes it under (a generator, migration). Image has none: the tool
# never generates an image frame, it only renders one an agent dropped in.
EXT_FOR_KIND = {"mermaid": ".mmd", "markdown": ".md", "html": ".html", "svg": ".svg",
                "ink": ".ink.svg", "vega": ".vl.json", "text": ".txt"}

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}

MEDIA_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
               ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".m4a": "audio/mp4"}
"""Video and audio a frame plays (JJ: "the ability to play videos. We used to have that").
SIDECARS, never frames: they are not in KINDS, so a dropped .mp4 is served to the <video> that names it
and never becomes a card of its own."""

SERVED_TYPES = {**IMAGE_TYPES, **MEDIA_TYPES}
"""What `GET /canvas/file/<lane>/<name>` serves. Frame sources and the index never."""

# An editor's or a writer's scratch is not a frame (TC2): a swap file, a backup, a partial download,
# an atomic-save temp, a dotfile, and the index itself.
_IGNORE_SUFFIX = ("~", ".tmp", ".swp", ".swx", ".part", ".crdownload", ".bak")


def ignored(name: str) -> bool:
    """True for a file the watcher must never turn into a frame."""
    if not name or name.startswith(".") or name.startswith("#"):
        return True
    if name == INDEX or name.startswith(INDEX + "."):
        return True
    low = name.lower()
    return low.endswith(_IGNORE_SUFFIX) or ".tmp." in low


SHOWN_UNDERSCORE_IDS = ("_status", "_sequence")
"""The `_` files that are frames: the lane's status board (the guide keeps `_status.*` current so he sees it when he
lands on the lane) and its arrow order (`_sequence`, which the page reads and never draws as a card)."""


def bookkeeping(name: str) -> bool:
    """True for an agent's own bookkeeping in its lane folder: a `_` file other than `_status.*` / `_sequence.*`
    (`_history.md`, `_claims.md`, `_audit-*.webp`, ...). It never becomes a frame, but unlike an `ignored` file it is
    still SERVED, because a frame may show a `_` image (regulus's overlays load `_ov-still.jpg`).

    JJ: "Why is there this long frame?" It was magnus's `_history.md` (herdr-grid's archive of
    old resume points) drawn as a card on his canvas. vela 12:38 chose this rule over a named list, so the next
    `_whatever` an agent keeps is off his page by default."""
    if not name.startswith("_"):
        return False
    kk = kind_of(name)
    stem = (kk[1] if kk else name.split(".", 1)[0]).lower()
    return stem not in SHOWN_UNDERSCORE_IDS


def sidecar(name: str) -> bool:
    """True for a picture, video or sound a frame draws that is not a frame of its own: a media file (no frame kind),
    or a `_` image (bookkeeping, still served). An image without a `_` is an image frame, and its own frame event
    already tells the page it changed."""
    if ignored(name) or os.path.splitext(name)[1].lower() not in SERVED_TYPES:
        return False
    return bookkeeping(name) or not kind_of(name)


def kind_of(name: str) -> tuple[str, str] | None:
    """(kind, id) for a frame file, or None when the extension is not a render kind we know."""
    low = name.lower()
    for ext, kind in KINDS:
        if low.endswith(ext) and len(name) > len(ext):
            return kind, name[: -len(ext)]
    return None


def frame_id(name: str) -> str:
    """The frame a name means: a frame file's id (`plan.mmd` -> `plan`, compound kinds too), else the name itself,
    dots and all (`release-0.1.0-phone`). A name is a file only when it ends in a frame kind's extension, so an id
    with dots is never cut at its last dot. The one reader every verb that names a frame uses."""
    kk = kind_of(name)
    return kk[1] if kk else name


def is_frame_file(name: str) -> bool:
    """True when the name ends in a frame kind's extension, so it names a file rather than an id."""
    return kind_of(name) is not None


def safe_name(s: str) -> str:
    """A frame id or lane name as a filesystem name: no separators, no traversal, never empty."""
    out = re.sub(r"[^A-Za-z0-9._-]", "_", str(s)).strip(".")
    return out or "frame"


WALL_OF_TEXT_WORDS = 60
"""A markdown/text canvas frame past this many words with little structure reads as a wall of text
(JJ). Advisory only — `status` nudges toward a diagram; a genuine document extract is a
legitimate exception the agent judges."""


_SCRIPT_TAG = re.compile(r"<script\b", re.IGNORECASE)
_MD_CODE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)


def needs_script(content: str, kind: str) -> str | None:
    """Does this frame need a <script> to draw? A frame's html is inserted into the page and RUNS NO
    SCRIPTS, so whatever the script would draw never appears (JJ: "The things have not
    rendered, I only see the titles and the legends"). Read from the source, so it needs no page.
    Returns the render error to carry, or None. `anim` is the one kind that runs its script (in its
    sandboxed iframe); markdown's code spans and fences are text, not tags."""
    if kind not in ("html", "svg", "markdown"):
        return None
    text = _MD_CODE.sub("", content) if kind == "markdown" else content
    if not _SCRIPT_TAG.search(text or ""):
        return None
    return ("this frame has a <script>, and canvas frames run no scripts: only its static parts show. "
            "Draw it as static SVG or HTML (compute the shapes before you write the file), or make it "
            "an .anim.html frame if it has to move")


SERVER_FILE = "/canvas/file/"


def server_picture(content: str, kind: str, path: Path | None = None) -> str | None:
    """Advisory: does this animated or live frame name a file by its address on the server? Its sandboxed page can't
    count on loading one from another device: a picture goes inside the frame, or beside a live frame's page. `path` is
    a live frame's folder, whose web files are read too. Returns the nudge, or None."""
    if kind not in ("anim", "live"):
        return None
    if SERVER_FILE not in content and not (kind == "live" and path is not None and _folder_names_server_file(path)):
        return None
    where = "inline it as data:" if kind == "anim" else "put the file in the frame's folder and name it relatively"
    return f"it names a {SERVER_FILE} address, which may not load on another device: {where}"


def _folder_names_server_file(folder: Path) -> bool:
    for p in folder.rglob("*"):
        if p.suffix.lower() in (".html", ".htm", ".css", ".js", ".mjs", ".svg"):
            try:
                st = p.stat()
            except OSError:
                continue
            if _file_names_server_file(p, st.st_mtime_ns, st.st_size):
                return True
    return False


@functools.lru_cache(maxsize=512)
def _file_names_server_file(path: Path, _mtime: int, _size: int) -> bool:
    """Read once per change: `status` is asked for with every say."""
    try:
        return SERVER_FILE.encode() in path.read_bytes()
    except OSError:
        return False


def wall_of_text(content: str, kind: str) -> str | None:
    """Advisory: does this frame read as a wall of text rather than a diagram?

    Only markdown/text — mermaid and svg ARE diagrams, and an html frame is often media or already
    structured. Trips on PROSE: many words with few STRUCTURAL lines (headings, list items, table
    rows). A long list or table is structured and does NOT trip — the target is running paragraphs,
    which is what "print walls of text in the canvas" means. Returns the nudge string, or None.
    Lived on `set` until spec 022 retired it; `status` now carries it per frame.
    """
    if kind not in ("markdown", "text"):
        return None
    words = len(content.split())
    if words < WALL_OF_TEXT_WORDS:
        return None
    structure = sum(
        1 for ln in content.splitlines()
        if re.match(r"\s*(#{1,6}\s|[-*+]\s|\d+[.)]\s)", ln) or ln.count("|") >= 2
    )
    if structure >= 3:
        return None
    return (f"this frame is {words} words of mostly prose — the canvas is for SHOWING, not text. "
            "If the idea is spatial, relational, or a sequence, a `mermaid` diagram lands far better "
            "(run the WHEN gate first). A genuine document EXTRACT is a fine exception — ignore this "
            "then; otherwise redraw it as a diagram.")


def digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


REPLACE_WAITS_S = (0.02, 0.04, 0.08, 0.15, 0.25, 0.3)
"""How long `replace` waits between tries while another process holds the target: under a second in all."""


def replace(src: Path | str, dst: Path | str) -> None:
    """`os.replace` that waits out a brief hold on the target. Windows refuses to rename over a file another process
    has open (WinError 5): the canvas watcher reading a frame, or the archive reading index.json, at the moment of the
    write (procyon's apps test on tasks.html and regulus's archive race, 2026-11-18; vela 13:50: one shared helper).
    A few tries in under a second, then the PermissionError is raised as before."""
    for wait in REPLACE_WAITS_S:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(src, dst)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    replace(tmp, path)


def fresh_at(frame: dict) -> float:
    """When this frame last counted as fresh: its file's mtime (a frame the tool generated has none yet,
    so when it was stamped), or when it was last shown, whichever is later. 0 when nothing says."""
    return max(frame.get("mtime") or frame.get("updated") or 0, frame.get("shown_at") or 0)


def expired(frame: dict, now: float, max_age_s: float) -> bool:
    """THE RULE (JJ): "filter out frames that are older than twenty-four hours and not
    render them." Strictly older: a frame exactly at the line still renders. A `_`-prefixed frame is an
    agent's background status board and always renders. `max_age_s` 0 is off. A frame with no timestamp
    is not guessed old."""
    if max_age_s <= 0 or str(frame.get("id") or "").startswith("_"):
        return False
    last = fresh_at(frame)
    return bool(last) and now - last > max_age_s


def scattered(rects: Sequence[tuple[float, float | None]]) -> bool:
    """Whether a lane's pinned frames are left SCATTERED along one axis: an empty band between them
    (or before the first — the packer starts at 0) wider than `CANVAS_REPACK_GAP_PX`, or than
    `CANVAS_REPACK_GAP_FRAMES` of the largest frame if that is more. `rects` is (start, extent) per
    pinned frame — (top, height) for the vertical axis, (left, width) for the horizontal one; the
    page packs toward the screen's shape, so a wide board scatters sideways too. An unknown extent
    counts as 0, which can only make a band look wider, so the floor alone has to hold."""
    gap, limit = widest_band(rects)
    return gap > limit


def widest_band(rects: Sequence[tuple[float, float | None]]) -> tuple[float, float]:
    """`scattered`'s two numbers: the widest empty band along the axis and the limit it is held to. A
    re-pack stamps both, so one he sees can be explained from the log (2026-11-10)."""
    if not rects:
        return 0.0, float(CANVAS_REPACK_GAP_PX)
    largest = max((h or 0) for _, h in rects)
    limit = max(CANVAS_REPACK_GAP_PX, CANVAS_REPACK_GAP_FRAMES * largest)
    bottom, gap = 0.0, 0.0
    for top, h in sorted(rects, key=lambda r: r[0]):
        gap = max(gap, top - bottom)
        bottom = max(bottom, top + (h or 0))
    return gap, float(limit)


def read_frame(path: Path, lane: str) -> tuple[dict, str] | None:
    """Read one frame file into a frame record (without timestamps) plus its content hash.

    None when it is not trustworthy YET (NFR3): unreadable, zero-length (a writer that has created
    the file and not filled it), or an unknown kind. The caller keeps whatever it last rendered."""
    kk = kind_of(path.name)
    if not kk:
        return None
    kind, fid = kk
    if kind == "live":
        from .. import live
        return live.frame_record(path, lane)
    try:
        data = path.read_bytes()
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if not data:
        return None
    h = digest(data)
    if kind == "image":
        # The page loads the pixels itself; the frame carries the URL, cache-busted by content so an
        # overwritten image re-renders instead of showing the browser's cached copy.
        content = "/canvas/file/%s/%s?v=%s" % (lane, path.name, h[:10])
    else:
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return {"id": fid, "kind": kind, "content": content, "title": "", "file": path.name, "mtime": mtime}, h


class FolderStore:
    """The per-session canvas root. Same surface the server used on the old single-file `Store`
    (`load` / `start` / `touch` / `discard` / `path` / `enabled`), plus the file operations."""

    def __init__(self, root: Path, enabled: bool = True) -> None:
        self.root = Path(root)
        self.path = self.root                  # `status` names where the canvas lives
        self.enabled = enabled
        self._snapshot = None
        self._dirty = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        # lane -> {file name: content hash} of what is on screen. Shared with the watcher so a file
        # the TOOL just wrote is recognised as already-rendered and never loops back (TC3).
        self.known: dict[str, dict[str, str]] = {}
        self.known_lock = threading.Lock()

    # ---- layout on disk ---------------------------------------------------

    def lane_dir(self, lane: str) -> Path:
        return self.root / safe_name(lane)

    def lanes_on_disk(self) -> list[str]:
        # os.scandir (spec 054): the entry's type comes with the listing, no stat per folder. The
        # watcher calls this every 200 ms.
        try:
            with os.scandir(self.root) as it:
                return sorted(e.name for e in it if not e.name.startswith(".") and e.is_dir())
        except OSError:
            return []

    def read_index(self, lane: str) -> list[dict] | None:
        """The lane's index entries, or None when there is none or it cannot be parsed.

        A parse failure is NOT an empty board (NFR3): the caller keeps its last good layout and the
        next debounced write repairs the file from memory."""
        p = self.lane_dir(lane) / INDEX
        if not p.exists():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            frames = raw.get("frames")
            if not isinstance(frames, list):
                raise ValueError("frames is not a list")
            # An entry naming a bookkeeping file is dropped (mizar, 2026-11-20 12:45): magnus's index still listed
            # `_ov-still.jpg` from when `_` images were frames, and the doctor called it dangling. The next index
            # write is made from the frames, so it leaves the entry out for good.
            return [f for f in frames if isinstance(f, dict) and f.get("file") and not bookkeeping(str(f["file"]))]
        except Exception as exc:                          # noqa: BLE001 — see docstring
            print("command-bridge: keeping the last good layout, unreadable %s (%s)" % (p, exc),
                  file=sys.stderr)
            return None

    # ---- loading ----------------------------------------------------------

    def load(self) -> tuple[dict[str, dict[str, dict]], dict[str, dict], str | None]:
        """Return (lanes, geometry, live) from the folders. Never raises, never refuses to start.

        Frames come back in INDEX order (so the sticky layout replays in the order it was built),
        then any file the index does not name yet, oldest first. A frame's saved x/y becomes its
        `at`, which the page honours instead of re-packing — that is what makes the layout survive a
        restart (AC6)."""
        lanes: dict[str, dict[str, dict]] = {}
        if not self.enabled:
            return lanes, {}, None
        now, max_age = time.time(), canvas_frame_max_age_s()
        for lane in self.lanes_on_disk():
            d = self.lane_dir(lane)
            entries = self.read_index(lane) or []
            pos = {e["file"]: e for e in entries}
            files = [p for p in d.iterdir() if is_frame(p)]
            rank = {e["file"]: i for i, e in enumerate(entries)}
            files.sort(key=lambda p: (rank.get(p.name, len(rank)), p.stat().st_mtime))
            frames: dict[str, dict] = {}
            known: dict[str, str] = {}
            for p in files:
                got = read_frame(p, lane)
                if not got:
                    continue
                frame, h = got
                if frame["id"] in frames:            # a duplicate stem: first one wins, doctor reports
                    continue
                st = p.stat()
                # The full path, as `/frame` sets it for a watched edit: without it a frame loaded at
                # boot fell back to the bare file name on the page's "copy path" button (JJ,
                # "It only copies the file path, not the full path").
                frame["path"] = str(p)
                frame["created"] = st.st_ctime
                frame["updated"] = st.st_mtime
                e = pos.get(p.name)
                if e and isinstance(e.get("x"), (int, float)) and isinstance(e.get("y"), (int, float)):
                    frame["at"] = [e["x"], e["y"]]
                if e and isinstance(e.get("shown"), (int, float)):
                    frame["shown_at"] = e["shown"]
                if expired(frame, now, max_age):
                    frame["hidden"] = True
                frames[frame["id"]] = frame
                known[p.name] = h
            if frames:
                lanes[lane] = frames
            with self.known_lock:
                self.known[lane] = known
        return lanes, {}, None

    # ---- the tool's own frame writes (generators, ink, migration) ----------

    def write_frame(self, lane: str, fid: str, kind: str, content: str) -> str:
        """Write a frame the TOOL generated as its native file, atomically, and record its hash so
        the watcher sees it as already rendered (TC3). Returns the file name.

        An existing file for the same id keeps its name (and so its extension) when the kind still
        matches, so re-sending a chart rewrites `costs.vl.json` rather than adding a second file."""
        d = self.lane_dir(lane)
        ext = EXT_FOR_KIND.get(kind, ".txt")
        name = safe_name(fid) + ext
        data = content.encode("utf-8")
        with self.known_lock:
            self.known.setdefault(lane, {})[name] = digest(data)
        _atomic_write(d / name, data)
        return name

    def delete_frame(self, lane: str, name: str) -> None:
        with self.known_lock:
            self.known.get(lane, {}).pop(name, None)
        try:
            (self.lane_dir(lane) / name).unlink()
        except OSError:
            pass

    # ---- the index ---------------------------------------------------------

    def start(self, snapshot) -> None:
        """`snapshot` is called on the writer thread to get what to persist."""
        if not self.enabled:
            return
        self._snapshot = snapshot
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def touch(self) -> None:
        """The layout changed. Returns immediately; the writer coalesces the burst."""
        self._dirty.set()

    def _run(self) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            return
        while True:
            self._dirty.wait()
            time.sleep(DEBOUNCE)
            self._dirty.clear()
            try:
                self.write(snapshot())
            except Exception as exc:                  # noqa: BLE001
                print("command-bridge: canvas index save failed (%s)" % exc, file=sys.stderr)

    @staticmethod
    def index_entries(frames: dict[str, dict], geometry: dict[str, dict]) -> list[dict]:
        """What a lane's index.json holds: id, file, position and when it was last shown — NEVER content
        (FR4/AC3).

        The position is the frame's pinned `at` when it has one, else where the page last measured it
        — so a frame the page placed once is written down and comes back to the same spot."""
        out = []
        for fid, f in frames.items():
            if not f.get("file"):
                continue
            e = {"id": fid, "file": f["file"]}
            at = f.get("at")
            g = geometry.get(fid) or {}
            if at:
                e["x"], e["y"] = at[0], at[1]
            elif isinstance(g.get("x"), (int, float)) and isinstance(g.get("y"), (int, float)):
                e["x"], e["y"] = g["x"], g["y"]
            if isinstance(g.get("w"), (int, float)):
                e["w"], e["h"] = g["w"], g.get("h")
            if f.get("shown_at"):
                e["shown"] = f["shown_at"]
            out.append(e)
        return out

    def write(self, payload: dict) -> None:
        """Write every lane's index.json from a server snapshot. Atomic per lane."""
        if not self.enabled:
            return
        lanes = payload.get("lanes") or {}
        geometry = payload.get("geometry") or {}
        with self._lock:
            for lane in set(lanes) | set(self.lanes_on_disk()):
                d = self.lane_dir(lane)
                if not d.is_dir() and not lanes.get(lane):
                    continue
                self._write_index(d, lanes.get(lane) or {}, geometry.get(lane) or {})

    def write_lane(self, lane: str, frames: dict[str, dict], geometry: dict[str, dict]) -> None:
        """One lane's index.json, now and not on the debounce: for a frame coming back, which a stop a
        moment later must not lose."""
        if self.enabled:
            with self._lock:
                self._write_index(self.lane_dir(lane), frames, geometry)

    def _write_index(self, d: Path, frames: dict[str, dict], geometry: dict[str, dict]) -> None:
        body = json.dumps({"version": VERSION, "frames": self.index_entries(frames, geometry)}, indent=1).encode()
        _atomic_write(d / INDEX, body)

    def discard(self) -> None:
        """Kept for the server's `clear`-the-last-lane path; the files ARE the canvas, and `clear`
        already deleted them, so there is nothing further to throw away."""
        return


# ---- the doctor (spec 022 KD8 / T7) ------------------------------------------------------------

def doctor(root: Path, lane: str | None = None, fix: bool = False) -> dict:
    """Reconcile each lane folder against its index — the standing maintenance the folder shape costs.

    Findings, per lane:
      orphan      a frame file the index does not name     fix: add an entry (no position yet)
      dangling    an index entry whose file is gone          fix: drop the entry
      duplicate   two files with one id (stem)               fix: rename all but the newest `<id>-N`
      unknown     a file whose extension is no render kind   reported only — not ours to delete
      bad_index   an index.json that does not parse          fix: rebuild it from the files

    A frame past the expiry is no finding: `hidden` counts them per lane, for the agent wondering why
    a file in the folder is not on the page.
    """
    st = FolderStore(root)
    lanes = [lane] if lane else st.lanes_on_disk()
    report: dict = {"root": str(root), "fixed": fix, "lanes": {}}
    total = 0
    hidden: dict[str, int] = {}
    now, max_age = time.time(), canvas_frame_max_age_s()
    for ln in lanes:
        d = st.lane_dir(ln)
        if not d.is_dir():
            continue
        # An agent's bookkeeping (`_history.md`, `_rooms.json`) is neither an orphan frame nor an unknown file.
        files = sorted(p for p in d.iterdir()
                       if ((p.is_file() and not ignored(p.name)) or is_frame(p)) and not bookkeeping(p.name))
        entries = st.read_index(ln)
        bad_index = entries is None and (d / INDEX).exists()
        entries = entries or []
        named = {e["file"] for e in entries}
        frames = [p for p in files if kind_of(p.name)]
        unknown = [p.name for p in files if not kind_of(p.name)]
        orphan = [p.name for p in frames if p.name not in named]
        present = {p.name for p in frames}
        dangling = [e["file"] for e in entries if e["file"] not in present]
        by_id: dict[str, list[Path]] = {}
        for p in frames:
            by_id.setdefault(kind_of(p.name)[1], []).append(p)  # type: ignore[index]
        duplicate = {fid: [p.name for p in ps] for fid, ps in by_id.items() if len(ps) > 1}
        shown = {e["file"]: e.get("shown") for e in entries}
        old = sum(expired({"id": kind_of(p.name)[1], "mtime": p.stat().st_mtime,  # type: ignore[index]
                           "shown_at": shown.get(p.name)}, now, max_age) for p in frames)
        if old:
            hidden[ln] = old
        found: dict[str, object] = {k: v for k, v in (("orphan", orphan), ("dangling", dangling),
                                                      ("duplicate", duplicate), ("unknown", unknown))
                                    if v}
        if bad_index:
            found["bad_index"] = True
        total += sum(len(v) if isinstance(v, (list, dict)) else 1 for v in found.values())
        if fix and found:
            renamed = {}
            for fid, ps in by_id.items():
                if len(ps) < 2:
                    continue
                ps = sorted(ps, key=lambda p: p.stat().st_mtime, reverse=True)
                for n, p in enumerate(ps[1:], start=2):
                    ext = p.name[len(fid):]
                    new = d / ("%s-%d%s" % (fid, n, ext))
                    while new.exists():
                        n += 1
                        new = d / ("%s-%d%s" % (fid, n, ext))
                    p.rename(new)
                    renamed[p.name] = new.name
            keep = [e for e in entries if e["file"] in present]
            keep = [{**e, "file": renamed.get(e["file"], e["file"]),
                     "id": kind_of(renamed.get(e["file"], e["file"]))[1]}  # type: ignore[index]
                    for e in keep]
            have = {e["file"] for e in keep}
            for p in sorted(d.iterdir(), key=lambda q: q.stat().st_mtime):
                if p.is_file() and not ignored(p.name) and kind_of(p.name) and p.name not in have:
                    keep.append({"id": kind_of(p.name)[1], "file": p.name})  # type: ignore[index]
            _atomic_write(d / INDEX, json.dumps({"version": VERSION, "frames": keep},
                                                indent=1).encode())
            if renamed:
                found["renamed"] = renamed
        report["lanes"][ln] = found
    report["findings"] = total
    report["ok"] = total == 0
    if hidden:
        report["hidden"] = hidden
    return report


# ---- migration from the single JSON store (spec 022 FR10 / T8) ---------------------------------

def migrate(legacy: Path, root: Path) -> dict | None:
    """Split the old one-file store into per-lane folders, once.

    Runs when the legacy file exists, lane by lane: a lane whose folder already holds a frame is
    SKIPPED, so it can never overwrite work already drawn the new way (an agent that started writing
    files before the first restart must not cost every other lane its canvas — caught live
    2026-09-25, when one lane's early image blocked the whole migration). Every frame becomes
    `<lane>/<id><ext>` (extension from its kind), its position goes into the lane's index, and the
    old file is RENAMED to `.migrated` rather than deleted, so the upgrade is one rollback away from
    undone. Returns what it did, or None when there was no legacy file."""
    if not legacy.exists():
        return None
    st = FolderStore(root)

    def has_frames(ln: str) -> bool:
        d = st.lane_dir(ln)
        return d.is_dir() and any(p.is_file() and kind_of(p.name) and not ignored(p.name)
                                  for p in d.iterdir())
    try:
        raw = json.loads(legacy.read_text(encoding="utf-8"))
        lanes = raw.get("lanes") or {}
        geometry = raw.get("geometry") or {}
    except Exception as exc:                              # noqa: BLE001 — never block a start
        return {"migrated": False, "error": "unreadable legacy canvas: %s" % exc}
    done: dict[str, int] = {}
    skipped: list[str] = []
    for ln, frames in lanes.items():
        if not isinstance(frames, dict):
            continue
        if has_frames(ln):
            skipped.append(ln)
            continue
        entries = []
        for fid, f in frames.items():
            if not isinstance(f, dict) or not f.get("kind"):
                continue
            content = f.get("content", "")
            if not isinstance(content, str):
                content = json.dumps(content)
            name = st.write_frame(ln, fid, str(f["kind"]), content)
            e = {"id": kind_of(name)[1], "file": name}  # type: ignore[index]
            g = (geometry.get(ln) or {}).get(fid) or {}
            at = f.get("at")
            if at:
                e["x"], e["y"] = at[0], at[1]
            elif isinstance(g.get("x"), (int, float)):
                e["x"], e["y"] = g["x"], g.get("y", 0)
            entries.append(e)
        if entries:
            _atomic_write(st.lane_dir(ln) / INDEX,
                          json.dumps({"version": VERSION, "frames": entries}, indent=1).encode())
            done[ln] = len(entries)
    retired = legacy.with_name(legacy.name + ".migrated")
    os.replace(legacy, retired)
    return {"migrated": True, "lanes": done, "frames": sum(done.values()), "skipped": skipped,
            "retired_to": str(retired)}


# ---- the archive (JJ: "some sort of routine that cleans the canvas and archives stuff") ----

ARCHIVE_LOG = "archived.jsonl"
"""One line per move, in `<session>.canvas-archive/<lane>/`: what went where and when, and what came back.
A restore reads it to find a frame's newest archived copy, so nothing about the archive is guessed from
folder names."""

# A query or fragment after the name (`_shot.jpg?v=2`, the usual way to make a browser fetch a changed picture) is
# read past: the file is the name before it. Without that, a frame naming its picture with ?v=2 had no media, so
# `canvas copy` neither brought nor refreshed the picture and the lead's lane kept the old one.
_QUERY = r"""(?:[?#][^"']*)?"""
_REF_ATTR = re.compile(r"""(?:src|poster|href)\s*=\s*["']\s*(?:\./)?([^"'/\\:?#]+)""" + _QUERY + r"""\s*["']""")
_REF_MD = re.compile(r"""!?\[[^\]]*\]\(\s*(?:\./)?([^)\s/\\:?#]+)""")


def media_refs(text: str) -> set[str]:
    """The plain file names a frame names as a sibling (`src=`, `poster=`, `href=`, markdown `[](x)` and
    `![](x)`): the pictures, video and audio that live beside it in its lane folder. One reader, so
    `canvas copy` (which brings them along) and `archive` (which keeps them while a frame still uses
    them) agree on what a frame uses."""
    return set(_REF_ATTR.findall(text or "")) | set(_REF_MD.findall(text or ""))


_EMBED_ATTR = re.compile(r"""(?:src|poster)\s*=\s*["']\s*(?:\./)?([^"'/\\:?#]+)""" + _QUERY + r"""\s*["']""")
_EMBED_MD = re.compile(r"""!\[[^\]]*\]\(\s*(?:\./)?([^)\s/\\:?#]+)""")


def embedded_refs(text: str) -> set[str]:
    """The plain file names a frame DRAWS inside itself (`src=`, `poster=`, markdown `![](x)`), not the ones it
    links to: a link to an image frame flies the camera there, so that image stays a frame of its own. An image
    a document frame embeds is that frame's media, not a frame (magnus 2026-11-18 13:32 via vela: `canvas copy`
    of an .md brought its pictures, and each became a stray frame on his lane)."""
    return set(_EMBED_ATTR.findall(text or "")) | set(_EMBED_MD.findall(text or ""))


def archive_root(root: Path) -> Path:
    """`<sessions>/<session>.canvas-archive`, beside the canvas root: the layout the hand-made passes
    already used (2026-10-09 onward), one folder per lane, one per day under it."""
    root = Path(root)
    return root.with_name(root.name + "-archive")


def _shown_map(lane_dir: Path) -> dict[str, float]:
    try:
        raw = json.loads((lane_dir / INDEX).read_text(encoding="utf-8"))
        return {e["file"]: e["shown"] for e in raw.get("frames") or []
                if isinstance(e, dict) and e.get("file") and isinstance(e.get("shown"), (int, float))}
    except Exception:  # noqa: BLE001 — no index, or a bad one: nothing was shown
        return {}


def _free_name(d: Path, name: str) -> Path:
    """`name` in `d`, or `<stem>-N<ext>` when taken: an archive never overwrites."""
    if not (d / name).exists():
        return d / name
    kk = kind_of(name)
    stem = kk[1] if kk else Path(name).stem
    ext = name[len(stem):]
    n = 1
    while (d / f"{stem}-{n}{ext}").exists():
        n += 1
    return d / f"{stem}-{n}{ext}"


def _log(lane_archive: Path, rec: dict) -> None:
    lane_archive.mkdir(parents=True, exist_ok=True)
    with open(lane_archive / ARCHIVE_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def archive(root: Path, lane: str | None = None, max_age_s: float | None = None, now: float | None = None,
            dry_run: bool = False) -> dict:
    """MOVE every frame past the age rule out of its lane folder into the archive. Never deletes.

    THE SAME RULE AS THE RENDER FILTER (`expired`: neither edited nor shown for `max_age_s`, a `_` frame
    never), so by default it archives only frames he already can't see. `max_age_s` can only RAISE the
    line, never lower it below the render filter's: archiving a frame he can still see is not a cleanup.
    An image or video a STAYING frame names stays too, and a sidecar goes only with the frame that names it.
    Each move is re-checked just before it happens (an edit mid-run keeps the frame), lands under
    `<archive>/<lane>/<YYYY-MM-DD>/` without overwriting, and is logged in `<archive>/<lane>/archived.jsonl`.
    The index is left alone: a running server's watcher drops the entry when the file goes, and `load`
    ignores an entry with no file. Safe to run on a schedule: a second run finds nothing."""
    root = Path(root)
    now = time.time() if now is None else now
    floor = canvas_frame_max_age_s()
    age = floor if max_age_s is None else max(max_age_s, floor) if floor > 0 else max_age_s
    arch = archive_root(root)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    store = FolderStore(root)
    report: dict = {"ok": True, "root": str(root), "archive": str(arch), "dry_run": dry_run,
                    "max_age_h": round(age / 3600.0, 2), "lanes": {}, "moved": 0}
    if age <= 0:
        report["note"] = "the age rule is off (COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H is 0): nothing is old"
        return report
    # ONE RUN AT A TIME (mizar, 2026-11-12: four at once threw FileNotFoundError / PermissionError and
    # logged duplicate records). A second run exits 0 saying so; a lock older than ARCHIVE_LOCK_STALE_S
    # is a run that died, and is taken over. A dry run moves nothing and needs no lock.
    lock = None if dry_run else _take_lock(arch)
    if not dry_run and lock is None:
        report.update(running=True, note="another canvas archive is already running; nothing moved")
        return report
    try:
        lanes = [safe_name(lane)] if lane else store.lanes_on_disk()
        for ln in lanes:
            row = _archive_lane(store.lane_dir(ln), arch / ln, day, now, age, dry_run)
            if row["moved"] or row.get("kept_by_reference") or row.get("skipped"):
                report["lanes"][ln] = row
            report["moved"] += len(row["moved"])
    finally:
        if lock is not None:
            try:
                lock.unlink()
            except OSError:
                pass
    return report


ARCHIVE_LOCK = ".archive.lock"
ARCHIVE_LOCK_STALE_S = 600.0


def _take_lock(arch: Path) -> Path | None:
    arch.mkdir(parents=True, exist_ok=True)
    lock = arch / ARCHIVE_LOCK
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return lock
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime <= ARCHIVE_LOCK_STALE_S:
                    return None
                lock.unlink()                                # a dead run's lock: take it over
            except OSError:
                return None
    return None


def _frame_refs(p: Path) -> set[str]:
    kk = kind_of(p.name)
    if kk and kk[0] in ("html", "markdown", "svg", "anim"):
        try:
            return media_refs(p.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            return set()
    return set()


def _archive_lane(d: Path, lane_arch: Path, day: str, now: float, age: float, dry_run: bool) -> dict:
    """One lane's part of `archive`."""
    row: dict = {"moved": []}
    if not d.is_dir():
        return row
    files = [p for p in d.iterdir() if p.is_file() and not ignored(p.name)]
    frames = {p.name: p for p in files if kind_of(p.name)}
    sidecars = {p.name: p for p in files if not kind_of(p.name) and p.suffix.lower() in MEDIA_TYPES}

    def stale(p: Path, shown: dict[str, float]) -> bool:
        kk = kind_of(p.name)
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return False
        return expired({"id": kk[1] if kk else p.stem, "mtime": mtime, "shown_at": shown.get(p.name)}, now, age)

    shown = _shown_map(d)
    leaving = {n for n, p in frames.items() if stale(p, shown)}
    staying = set(frames) - leaving
    used_by_staying: set[str] = set().union(*(_frame_refs(frames[n]) for n in staying)) if staying else set()
    kept = sorted(leaving & used_by_staying)                  # an old picture a fresh frame still shows
    leaving -= used_by_staying
    # A SIDECAR SHARED BY SEVERAL OLD FRAMES goes with the LAST of them to move (mizar, 2026-11-12: it went
    # with the first, so the others' records said nothing of it). Every record lists what its frame `needs`,
    # so a restore can find each one wherever it went.
    names_it = {n: sorted(_frame_refs(frames[n]) & set(sidecars)) for n in leaving}
    left_to_go: dict[str, int] = {}
    for n in leaving:
        for s in names_it[n]:
            if s not in used_by_staying:
                left_to_go[s] = left_to_go.get(s, 0) + 1
    dest_dir = lane_arch / day
    skipped: list[str] = []
    for name in sorted(leaving):
        p = frames[name]
        # RE-CHECKED AT THE MOVE, the index re-read: a frame edited or SHOWN since the scan stays (mizar,
        # 2026-11-12: one shown mid-run was archived on the scan's reading).
        if not p.exists() or not stale(p, _shown_map(d)):
            for s in names_it[name]:
                if s in left_to_go:
                    left_to_go[s] = 10 ** 9                   # a frame that stays keeps its media too
            continue
        go_with = []
        for s in names_it[name]:
            if s in left_to_go:
                left_to_go[s] -= 1
                if left_to_go[s] == 0:
                    go_with.append(s)
        dest = _free_name(dest_dir, name)
        planned = [{"file": s, "archived_to": str(_free_name(dest_dir, s))} for s in go_with]
        kk = kind_of(name)
        rec = {"id": kk[1] if kk else Path(name).stem, "file": name, "archived_to": str(dest), "archived_at": now,
               "shown": _shown_map(d).get(name), "needs": names_it[name], **({"with": planned} if planned else {})}
        if dry_run:
            row["moved"].append({"file": name, "archived_to": str(dest), **({"with": go_with} if go_with else {})})
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        # THE RECORD FIRST, then the moves (mizar, 2026-11-12: a sidecar move that failed after the frame had
        # moved left the frame in the archive with no record, unfindable). A frame whose move failed has no
        # file at `archived_to`, so no lookup ever takes the record for it.
        _log(lane_arch, rec)
        try:
            os.replace(p, dest)
        except OSError as exc:                                # a lost race or a locked file: it stays
            _log(lane_arch, {"undone": str(dest), "error": str(exc)})
            skipped.append(name)
            continue
        moved_with, failed = [], []
        for s in planned:
            try:
                os.replace(sidecars[s["file"]], Path(s["archived_to"]))
                moved_with.append(s["file"])
            except OSError:
                failed.append(s["file"])                      # it stays in the lane folder, where a restore finds it
        _log(lane_arch, {"done": str(dest), **({"with": moved_with} if moved_with else {}),
                         **({"failed": failed} if failed else {})})
        row["moved"].append({"file": name, "archived_to": str(dest), **({"with": moved_with} if moved_with else {})})
    if kept:
        row["kept_by_reference"] = kept
    if skipped:
        row["skipped"] = skipped
    return row


def archived_copy(root: Path, lane: str, fid: str) -> dict | None:
    """The newest archive record for frame `fid` on `lane` whose file is still in the archive, or None."""
    log = archive_root(Path(root)) / safe_name(lane) / ARCHIVE_LOG
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("id") == fid and rec.get("archived_to") and Path(rec["archived_to"]).is_file():
            return rec
    return None


def _archived_media(root: Path, lane: str, name: str) -> Path | None:
    """Where the archive holds the newest copy of sidecar `name` for `lane`, whichever frame took it."""
    log = archive_root(Path(root)) / safe_name(lane) / ARCHIVE_LOG
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        for s in rec.get("with") or []:
            if isinstance(s, dict) and s.get("file") == name and Path(s.get("archived_to", "")).is_file():
                return Path(s["archived_to"])
    return None


def restore(root: Path, lane: str, fid: str, now: float | None = None) -> dict:
    """Bring frame `fid` back from the archive into its lane folder, with every sidecar it names.

    Nothing to do when the lane folder already has a frame with that id (`restored: False, reason:
    present`) or the archive has none (`reason: not_archived`). The file comes back under its own name
    and is stamped fresh (its mtime set to now), so the render filter shows it again for another day:
    an archived file is not one any agent is in the middle of editing, which is why the frame files'
    mtimes are otherwise never touched.

    ITS MEDIA COMES BACK FROM WHEREVER IT WENT (mizar, 2026-11-12): a video two old frames shared moved
    with the last of them, so the frame's `needs` is looked up across the whole log. One still in the lane
    folder is used as it is. REFUSED, nothing moved (`name_taken`), when a DIFFERENT file now holds the
    frame's name or one of its media names: restoring beside it would play the wrong video. Identical bytes
    are the same file and count as present. A medium the archive no longer has is reported as `missing`."""
    root = Path(root)
    now = time.time() if now is None else now
    d = FolderStore(root).lane_dir(lane)
    if d.is_dir() and any(kind_of(p.name) and kind_of(p.name)[1] == fid and not ignored(p.name)  # type: ignore[index]
                          for p in d.iterdir() if p.is_file()):
        return {"restored": False, "reason": "present", "id": fid, "lane": lane}
    rec = archived_copy(root, lane, fid)
    if not rec:
        return {"restored": False, "reason": "not_archived", "id": fid, "lane": lane}
    src, dest = Path(rec["archived_to"]), d / rec["file"]
    if dest.exists():
        return {"restored": False, "reason": "name_taken", "id": fid, "lane": lane, "path": str(dest)}
    raw_needs = rec.get("needs")
    if raw_needs is None:                                 # a record written before `needs`
        raw_needs = [s.get("file") for s in rec.get("with") or [] if isinstance(s, dict)]
    needs = [str(n) for n in raw_needs if n]
    bring, missing = [], []
    for n in needs:
        held, here = _archived_media(root, lane, n), d / n
        if held is None:
            if not here.exists():
                missing.append(n)
            continue
        if here.exists():
            try:
                same = here.read_bytes() == held.read_bytes()
            except OSError:
                same = False
            if not same:
                return {"restored": False, "reason": "name_taken", "id": fid, "lane": lane, "path": str(here),
                        "note": f"another {n} is in the lane folder now; the archived one stays at {held}"}
            continue
        bring.append((held, here))
    d.mkdir(parents=True, exist_ok=True)
    back = []
    for held, here in bring:
        os.replace(held, here)
        back.append(here.name)
    os.replace(src, dest)                                 # the frame last, so it renders with its media
    os.utime(dest, (now, now))
    _log(archive_root(root) / safe_name(lane), {"restored": rec["file"], "id": fid, "from": str(src),
                                                "at": now, **({"with_back": back} if back else {})})
    return {"restored": True, "id": fid, "lane": lane, "path": str(dest), "from": str(src),
            **({"with": back} if back else {}), **({"missing": missing} if missing else {})}
