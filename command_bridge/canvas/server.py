"""The surface. Holds the canvases and fans changes out to every open browser.

Deliberately dumb: it holds no model, makes no decisions, and knows nothing
about what it is displaying. The agent that drives it is the intelligence —
the same split that makes `voice-tunnel` verifiable.

It also models **no geometry**. Only the browser knows how big a rendered thing
turned out to be or where the camera ended up, so the page posts that back to
`/placed` and the server just relays it. That is what lets an agent ask "can he
actually see frame `costs` right now?" and get a true answer.

**Lanes.** Each agent gets its own canvas, and exactly one lane is live. Only
the live lane may move the camera; a background lane raises a hand instead.
Addressing is *state*, not a judgment call — which is what keeps a dumb tool
routing correctly, and is borrowed wholesale from `voice-tunnel`.

Transport is **one multiplexed SSE stream**, not one per lane or per frame.
HTTP/1.1 caps a browser at 6 connections per origin, so fanning out connections
dies at seven.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
import types
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import CANVAS_POINT_FILE_WAIT_S, CANVAS_READABLE_PX, canvas_frame_max_age_s
from . import folder as canvas_folder
from .cue import schedule as cue_schedule
from .follow import Follower
from .page import PAGE_VERSION, render

if TYPE_CHECKING:
    from .watcher import Watcher

# The readable floor for a focused frame's smallest text (spec 019). `readable = min_font_px >=
# READABLE_PX`, where `min_font_px` is the EFFECTIVE min font the PAGE measured — the frame's
# smallest text times spec 018's contain-fit scale, i.e. the px that text renders at when `look`
# frames this frame on his screen. Lives in `config.py` as data (convention 5); re-exported here
# because this module derives `readable` against it and `cli.describe` publishes it.
READABLE_PX = CANVAS_READABLE_PX

DEFAULT_PORT = 8770
VENDOR_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "vendor")
STATE_FILE = Path.home() / ".command-bridge.json"
DEFAULT_FRAME = "main"
DEFAULT_LANE = "main"

_lock = threading.Lock()


class CanvasState:
    """ONE SESSION'S CANVAS (spec 059 FR7). A session is a conversation — its transcript and its
    canvas — and a server now holds several side by side, so everything below is per session: the
    lane folders under `sessions/<session>.canvas/` already were (spec 022), and the state riding on
    them (live lane, hands, points, liaisons…) is now too. What stays process-wide is only what is
    one-of by nature: the lock, the `inspect` counter, and the standalone follower."""

    def __init__(self, name: str) -> None:
        self.name = name
        # WHICH SESSION'S TURN LOG a human draw/point surfaces into (spec 015 AC4). The canvas writes
        # the SAME `<session>.jsonl` the voice server and `command-bridge watch` read, so an inbound
        # canvas action rides the one agent contract — watch → turns → act — instead of a second
        # channel the agent would have to poll.
        self.session = name
        # Every connected browser gets its own queue; a push fans out to all of them — the browsers
        # showing THIS session only, so a frame drawn in one session never paints on another's page.
        self.subscribers: list[queue.Queue] = []
        # lane -> ordered {frame id: frame}. A lane appears the moment it is written to.
        self.lanes: dict[str, dict[str, dict]] = {}
        # lane -> {"count": int, "why": str}. Cleared when the human switches to it.
        self.hands: dict[str, dict] = {}
        self.live = DEFAULT_LANE
        # Geometry and viewport per lane, as last reported BY THE PAGE. Never inferred.
        self.geometry: dict[str, dict] = {}
        self.viewport: dict[str, dict] = {}
        # lane -> page view id -> {frames, viewport, at}: each page's own last reading. `geometry` is whichever
        # open canvas reported last, which is right for pinning the layout and wrong for judging a frame: his
        # portrait phone and his laptop measure the same frame differently, and the say gate must not turn on
        # which screen spoke last. The gate judges from the pages server.pages_showing names (`strictest_reading`).
        self.readings: dict[str, dict[str, dict]] = {}
        # lane -> when the page's last /placed (what `geometry` holds) arrived. A reading counts for a frame only if
        # it arrived after the frame's last write (`current_reading`), the same test each page's own reading takes
        # from its `at`: a reading of the version before is no reading of this one.
        self.geometry_at: dict[str, float] = {}
        # lane -> a cue schedule waiting for that lane to go live. Replayed to a page that connects
        # late, because the whole point is that it survives until the moment of the switch.
        self.armed: dict[str, dict] = {}
        # lane -> the CURRENT static point on that lane's canvas, or absent when nothing is pointed.
        # A `point` was published and then forgotten, so it did not survive the two things that
        # happen constantly mid-explanation: JJ switching AWAY from a lane and back (the point was
        # never re-sent, so it vanished — "the pointing didn't work", 2026-09-07), and a page
        # reconnecting (the SSE replay carried frames and armed cues but not the highlight). Stored
        # so both restore it, exactly as `armed` is restored — a reference whose referent disappears
        # the moment his attention returns is worse than no reference at all.
        self.point: dict[str, dict] = {}
        # lane -> the ONE camera move (`say --show`'s `look <id>`) an off-lane agent asked for and
        # could not run, because a background lane may not move the camera (see `_camera`). Held
        # here instead of refused (spec 017), and drained by `set_live` the instant that lane goes
        # live — BEFORE the lane's held voice clips play — so JJ lands already looking at the frame
        # the clip is about. At most ONE per lane (KD1/KD2): the camera has a single position, not a
        # timeline. Only the INTENT is held (the frame id / `--all`), never frozen pixel coordinates
        # (KD3). In-memory like `armed` and `hands`: it survives until the switch, not a restart.
        self.look_held: dict[str, dict] = {}
        # lane -> the LAST camera move an agent made there: (event, payload stamped with `at`), replayed to a page
        # that (re)connects (JJ, his phone's screen off: "You didn't focus the frame"). A look
        # sent while his page was asleep went to a stream that had died, and nothing sent it again. The page applies
        # a replay only when it is newer than the last look it landed or his own hand since, so a reconnect never
        # re-runs a move he panned away from (2026-10-22). In-memory like `point`.
        self.last_look: dict[str, tuple[str, dict]] = {}
        # (lane, sidecar name) -> its version since it last changed (`_on_sidecar`), sent to every page that connects:
        # a page away while a `_` picture was rewritten never got its `file` event. In-memory: a restart's pages load
        # every picture fresh, since a plain file URL is never cached.
        self.files: dict[tuple[str, str], str] = {}
        # page view id -> the newest look `at` that page answered, for `not_landed`.
        self.answered: dict[str, float] = {}
        # look `at` -> {"reached": pages it was sent to, "pages": {page: {"outcome", "visible", "in_view"}}}: what each
        # page did with that look, so a `say --show` can say whether it landed in front of him (`look_verdict`).
        self.look_answers: dict[float, dict] = {}
        self.closed_at: dict[str, float] = {}   # lane -> when his canvas was last closed: see closed_since
        # lane -> {"id", "t"}: the frame that lane last put IN FRONT of him — `point`ed or `look`ed at
        # (an edit puts nothing there) — and when. `say` gates on THIS frame landing (rendered, readable
        # at the look's zoom), never on the rest of the canvas (JJ).
        self.shown: dict[str, dict] = {}
        # In-flight `inspect` questions: id -> [Event, answer]. The page is the only thing that
        # knows what a selector resolves to, so the answer has to come back FROM it.
        self.asked: dict[str, list] = {}
        # Specs 037/038: the liaison lanes. While any is set, edits never move the camera and only a
        # liaison's explicit camera moves do. Set by the voice server (`set_liaisons`).
        self.liaisons: frozenset[str] = frozenset()
        # The canvas on disk: a folder of native files per lane (spec 022). Inert until the session
        # is started, so importing the module (tests, `describe`) never touches a real folder.
        self.store = canvas_folder.FolderStore(Path("."), enabled=False)
        # The file watcher that turns an agent's edits into frame ops (spec 022 FR3).
        self.watcher: Watcher | None = None
        self.started = False


_states: dict[str, CanvasState] = {}
_states_lock = threading.RLock()

# Set by `init_canvas` / `serve`: from then on a session's folder, writer and watcher start the first
# time a request names it, so `session tinkerers` needs no restart to have a canvas. Off by default so
# an inert import never starts a thread.
_serving = False


def default_session() -> str:
    """The session a request with no `session` reaches — `config.DEFAULT_SESSION`, read here and
    nowhere else in the canvas (spec 059: absent = the default, never the page's active one)."""
    from ..config import DEFAULT_SESSION
    return DEFAULT_SESSION


class InvalidSession(ValueError):
    """A session name that is not `^[a-z0-9][a-z0-9-]*$` — refused, because it becomes a path."""


def resolve_session(session: str | None) -> str:
    """A requested session as the canvas keys it: absent means the default, a retired name the
    session it became (`dev` → `main`), and a name that cannot be a path is refused — all decided by
    `store.resolve_session`, the one resolver every surface shares."""
    from .. import store
    try:
        name = store.resolve_session(str(session or "").strip() or None)
    except ValueError:
        raise InvalidSession(str(session)) from None
    # (lowercase only, the server's own rule: one folder has one name, whatever the disk makes of capitals)
    if not store.SESSION_NAME_RE.match(name):
        raise InvalidSession(str(session))
    return name


def exists(session: str | None) -> bool:
    """Is `session` one that something made: the default, one this process already holds, or one with
    a canvas folder or a turn log on disk. A read never makes a session (`aio._st`). Raises
    `InvalidSession` for a name that cannot be a session, like `state`."""
    name = resolve_session(session)
    if name == default_session() or name in _states:
        return True
    root = canvas_root(name)
    return root.is_dir() or root.with_name(name + ".jsonl").is_file()


def state(session: str | None = None) -> CanvasState:
    """The canvas of `session` (absent = the default), created on first use and kept for the life of
    the process (spec 059 FR1). While serving, a new session's lane folders load and its watcher
    starts right here, so a frame written to `sessions/<s>.canvas/<lane>/` renders without a restart."""
    name = resolve_session(session)
    with _states_lock:
        st = _states.get(name)
        if st is None:
            st = _states[name] = CanvasState(name)
        if _serving and not st.started:
            start_folder(name, st=st)
    return st


class _CanvasModule(types.ModuleType):
    """The module-level names this canvas had while it held ONE session (`_lanes`, `_live`, `_store`,
    …) stay readable and writable, as views onto the DEFAULT session's state. Every call site that
    predates spec 059 — the suite's fixtures, `meeting.py`, the voice server's `set_live` — therefore
    keeps meaning exactly what it meant: the one canvas a server without sessions had."""


for _alias, _attr in {"_subscribers": "subscribers", "_lanes": "lanes", "_hands": "hands",
                      "_live": "live", "_geometry": "geometry", "_viewport": "viewport",
                      "_armed": "armed", "_point": "point", "_look_held": "look_held",
                      "_shown": "shown", "_asked": "asked", "_session": "session",
                      "_store": "store", "_watcher": "watcher", "_liaisons": "liaisons"}.items():
    setattr(_CanvasModule, _alias, property(
        lambda _m, a=_attr: getattr(state(), a),
        lambda _m, v, a=_attr: setattr(state(), a, v)))
sys.modules[__name__].__class__ = _CanvasModule

_ask_n = 0


def _mark_shown(lane: str, fid: str, st: CanvasState | None = None, new_showing: bool = False) -> None:
    """The frame `lane` is now showing. `judged` (a say has spoken after its gate looked at this showing) survives a
    re-mark of the same frame without a camera move (a held clip about it playing, a highlight); a camera move to it
    (`new_showing`: a look, `point --look`) or another frame starts a new showing, judged afresh."""
    st = st or state()
    with _lock:
        if fid in st.lanes.get(lane, {}):
            prev = st.shown.get(lane) or {}
            keep = prev.get("id") == fid and prev.get("judged") and not new_showing
            st.shown[lane] = {"id": fid, "t": time.time(), **({"judged": True} if keep else {})}


def _mark_judged(lane: str, fid: str, st: CanvasState | None = None) -> dict:
    """A say spoke after its gate looked at `fid` on `lane`: that showing is judged, and a later plain say speaks
    whatever the frame measures then (the lead's ruling: the first say after a show judges it). Only while `fid` is
    still the shown frame: a mark for a frame he has moved on from changes nothing."""
    st = st or state()
    with _lock:
        s = st.shown.get(lane)
        if s and s.get("id") == fid:
            s["judged"] = True
            return {"ok": True, "judged": True, "id": fid}
    return {"ok": True, "judged": False, "id": fid}


def _owed_shown(st: CanvasState, lane: str, fid: str) -> None:
    """Spec 069: the camera went to a frame on a lead lane, so it is in front of him and no longer owed. Only a camera
    move counts (a `point --look`, a live `look`, a held look replayed on his switch); a highlight, a chart taking rows
    or a cue mark refreshes the frame's age and shows him nothing new."""
    if lane not in st.liaisons:
        return
    with _lock:
        if fid not in st.lanes.get(lane, {}):
            return
    try:
        from .. import owed
        owed.record(st.name, "shown", lane=lane, frame=fid, sha=owed.file_sha(_frame_file(st, lane, fid)))
    except Exception:  # noqa: BLE001 — bookkeeping never breaks a camera move
        pass


def _frame_file(st: CanvasState, lane: str, fid: str) -> Path | None:
    """The file in `lane`'s folder that renders as frame `fid`, if there is one."""
    try:
        with os.scandir(st.store.lane_dir(lane)) as it:
            for e in it:
                kk = canvas_folder.kind_of(e.name)
                if (kk and kk[1] == fid and not canvas_folder.ignored(e.name)
                        and not canvas_folder.bookkeeping(e.name) and e.is_file()):
                    return Path(e.path)
    except OSError:
        pass
    return None


def keep_fresh(lane: str, fid: str, st: CanvasState | None = None) -> bool:
    """An agent just put this frame in front of him: it counts as fresh for another `hide_after`, and if
    it was hidden it goes back on the page. Returns whether `fid` is a frame on `lane`.

    **Recorded, never by touching the file.** `shown_at` rides in the lane's index.json, so it survives a
    restart. `os.utime` would be one line less, and it would trip the "file changed since read" guard of
    the agent about to edit that frame, re-report the frame in `canvas_check` (one report per change to its
    file) and make it the "latest edited" frame he lands on, none of which a show is.

    Coming back is written at once, not on the debounce, so a stop a moment later cannot lose it. The frame
    goes out before whatever camera move or highlight the caller publishes next. Its recorded position is
    dropped: it is days stale and the board may have re-packed, so it takes a free spot, as a new frame does."""
    st = st or state()
    with _lock:
        f = st.lanes.get(lane, {}).get(fid)
        if f is None:
            return False
        inside = fid in _embedded(st.lanes.get(lane, {}))   # an image a document embeds: shown alone, it comes out
        f["shown_at"] = time.time()
        back = bool(f.pop("hidden", False)) or inside
        if back:
            f.pop("at", None)
        frame, frames = dict(f), dict(st.lanes[lane])
        geometry = dict(st.geometry.get(lane) or {})
    if not back:
        st.store.touch()
        return True
    try:
        st.store.write_lane(lane, frames, geometry)
    except OSError:
        st.store.touch()
    _publish_hidden(st, lane)
    _publish_frame(st, lane, frame)
    return True


def closed_since(lane: str, said_at: object, st: CanvasState) -> bool:
    """Was this lane's canvas closed, by him or an agent, after this say was sent? Then nothing that say
    sends may open it or move the camera (JJ's tap wins; the verifier of 8f30bdb). The clip's own show is
    checked on his page; these are the two that go out from here: the look at acceptance and the marks."""
    return isinstance(said_at, (int, float)) and st.closed_at.get(lane, 0) > said_at


def look_for_clip(lane: str, fid: str, st: CanvasState | None = None, said_at: float | None = None) -> None:
    """A say about `fid` was accepted: if he is on that lane, the camera goes to it now, ahead of the
    synthesis, so the frame is there before the first word. Off-lane nothing moves: the clip's header
    carries the frame and his page opens it when the clip plays."""
    st = st or state()
    if lane == st.live and not closed_since(lane, said_at, st):
        _publish_look(st, "look", {"id": fid, "all": False, "lane": lane})


def _is_hidden(lane: str, fid: str, st: CanvasState) -> bool:
    with _lock:
        return bool((st.lanes.get(lane, {}).get(fid) or {}).get("hidden"))


def _is_frame(lane: str, fid: str, st: CanvasState, revive: bool = True) -> bool:
    """Whether `fid` is a frame on `lane`, registering it from its file first when the watcher has not.

    JJ: *"I am not seeing that frame. For whatever reason you have focused the driving
    frame from two hours ago."* `canvas copy` wrote the file and the agent pointed at it at once; the
    watcher (a poll plus a settle debounce) had not ingested it, so the look went to an id his page had
    no element for and did nothing. A point at a frame whose file is THERE now renders it first, through
    the watcher's own `claim` (so the watcher sees the hash and does not render it twice), and the frame
    event goes out before the point does. It keeps trying for `CANVAS_POINT_FILE_WAIT_S` in case the
    file is still being written or the watcher is mid-ingest on its own thread.

    Every `point`, `look` and armed cue at a frame comes through here, so this is also what brings a hidden
    frame back and keeps a shown one fresh (`keep_fresh`). `revive=False` only asks: a `say --show` is
    checked before it knows it will be spoken, and a refused say changes nothing on his board, so the say
    keeps the frame fresh once it is accepted (`handle_say`)."""
    if not fid:
        return False

    def known() -> bool:
        if revive:
            return keep_fresh(lane, fid, st)
        with _lock:
            return fid in st.lanes.get(lane, {})
    if known():
        _take_newer(st, lane, fid)
        return True
    path = _frame_file(st, lane, fid)
    if path is None:
        return False
    from .watcher import claim
    deadline = time.monotonic() + CANVAS_POINT_FILE_WAIT_S
    while True:
        frame = claim(st.store, lane, path)
        if frame is not None:
            _ops.apply("/frame", {**frame, "lane": lane}, st)
        if known():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _take_newer(st: CanvasState, lane: str, fid: str) -> None:
    """A shown frame whose file was written after what is on screen renders the file first, as a new one does. A copy
    taken again just before a show (cli `_follow_source`) would otherwise go up as the old version until the watcher's
    next settled pass. Only a newer mtime is read, so a show of an unchanged frame costs one stat."""
    with _lock:
        f = st.lanes.get(lane, {}).get(fid)
        shown = f.get("mtime") if f else None
    path = _frame_file(st, lane, fid)
    if path is None or not isinstance(shown, (int, float)):
        return
    try:
        if path.stat().st_mtime <= shown:
            return
    except OSError:
        return
    from .watcher import claim
    frame = claim(st.store, lane, path)
    if frame is not None:
        _ops.apply("/frame", {**frame, "lane": lane}, st)


def _keep_cue_fresh(cue: dict, lane: str, st: CanvasState) -> None:
    """Every frame a cue names, by its `look` or a `frame` / `frame:node` mark. A mark is a show too, and
    a highlight at a frame his page does not hold would light nothing."""
    names = [str(cue.get("look") or "")] + [str(m.get("selector") or "") for m in cue.get("marks") or []]
    for name in names:
        fid = re.sub(r"^[#.]", "", name.split(":", 1)[0])
        if fid:
            keep_fresh(lane, fid, st)


def _slug(s: str) -> str:
    """The page's `slug()`: how it matches a sequence-diagram arrow by its label."""
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _no_target(selector: str, lane: str, st: CanvasState) -> dict | None:
    """The refusal for a `point` at something that cannot be on `lane`, or None when it can be.

    The server only knows FRAMES; a node, an alias or an arrow label inside one is resolved by the page.
    So this refuses only what is certainly missing: a name — a frame id, `frame:x`, or an arrow label
    such as `push: the turn` — that is neither a frame nor written anywhere in one of the lane's frames
    (every name the page resolves — a mermaid id, a participant alias, an arrow label or its slug — is
    text in the frame's source). A CSS-looking selector (`#a .b`, `[data-x]`) is the page's alone and
    always passes."""
    scoped = re.match(r"^([#.]?[A-Za-z0-9._-]+):(.+)$", selector)
    bare = re.sub(r"^[#.]", "", scoped.group(1) if scoped else selector)
    if _is_frame(lane, bare, st):
        return None
    if not scoped and not re.fullmatch(r"[A-Za-z_][\w-]*", selector):
        return None
    # `frame:x` whose frame is not there is searched for whole, as the page does: `push: the turn` is
    # an arrow's label, not a frame called `push`.
    needle = (selector if scoped else bare).lower()
    sl = _slug(needle)

    def names(f: dict) -> bool:
        s = str(f.get("content") or "")
        return f.get("kind") != "image" and (needle in s.lower() or bool(sl and sl in _slug(s)))
    with _lock:
        lane_frames = dict(st.lanes.get(lane, {}))
    if any(names(f) for f in _rendered(lane_frames).values()):
        return None
    # Only a hidden frame names it. The page has no such node to find, so an "ok" would light nothing.
    # Not brought back from here: a common word can be in fifty old frames, and only the agent knows which.
    named_in = [fid for fid, f in lane_frames.items() if f.get("hidden") and names(f)][:8]
    if named_in:
        return {"error": "%r is only in hidden frames on lane %r: nothing edited or shown for a while "
                         "is on his page" % (selector, lane),
                "code": "in_hidden_frame", "lane": lane, "named_in": named_in,
                "remedy": "name the frame, which brings it back: command-bridge point --lane %s %s:%s --look"
                          % (lane, named_in[0], selector)}
    what = "no frame %r on lane %r, and no frame there names %r" % (bare, lane, selector)
    frames = list(_rendered(lane_frames))
    return {"error": what, "code": "no_such_frame", "lane": lane, "frames": frames,
            "remedy": "point at one of `frames`, or write the frame's file into your lane folder "
                      "first (`command-bridge status --lane %s` -> canvas.folder) — a point at a "
                      "file that is there waits for it to render" % lane}


_HIGHLIGHT_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")


def _short_names(v: object, cap: int = 64) -> list[str]:
    """What a page reported an animation can light or seek to: short names only, at most `cap`."""
    if not isinstance(v, list):
        return []
    return [n for n in v if isinstance(n, str) and _HIGHLIGHT_NAME.fullmatch(n)][:cap]


_ATTR_NAMES = re.compile(r"""\b(id|data-id|name)\s*=\s*["']([^"']+)["']""", re.I)
_CLASS_NAMES = re.compile(r"""\bclass\s*=\s*["']([^"']+)["']""", re.I)
_MERMAID_BLOCK = re.compile(r"```\s*mermaid\s*\n([\s\S]*?)```")
# A node's text, not its id: quoted strings, [box] (round) {rhombus} shapes, |edge labels|, and the asymmetric
# `id>text]` shape (only right after an id, so an arrow's `-->` is never taken for one).
_MERMAID_LABELS = re.compile(r'"[^"]*"|\[[^\]]*\]|\([^)]*\)|\{[^}]*\}|\|[^|]*\||(?<=\w)>[^\]\n]*\]')


def _dom_answers(f: dict, name: str, as_class: bool = False) -> bool:
    """Whether the page's own lookup (findEls / findDomEl in page.py) would find `name` in this frame's DOM, so an
    unscoped point lights that element rather than anything inside an animation. It matches what the page matches,
    and no more: an element's id (exact, a `-`/`_` segment of it, or a substring, the page's last tier), a `data-id` or
    `name` alias, a class for a `.name` selector, a mermaid node id, and a sequence arrow's label (the page's
    messageEls). Prose that merely contains the word is not an element: on a1e7cc4 "the mic is on" in a note made the
    server report nothing while the page lit `mic` inside the animation (mizar, vela 2026-11-20 10:29)."""
    kind, src = f.get("kind"), str(f.get("content") or "")
    if kind in ("anim", "image", "live", "text") or not src:
        return False                         # an iframe or a picture: nothing of it is in the page's DOM
    low = name.lower()

    # CASE-SENSITIVE, as the page is (mizar on afccd6f): querySelector, findIn's id and segment and substring matches,
    # the [data-id=..] / [name=..] alias and a class all compare exactly, so <div id="Mic"> does not answer `mic` there.
    # Only an arrow label is compared in any case, as messageEls lowercases both sides.
    def id_hit(v: str) -> bool:
        return v == name or name in re.split(r"[-_]", v) or name in v

    if kind in ("html", "svg", "ink", "markdown"):
        if any(id_hit(v) for _, v in _ATTR_NAMES.findall(src)):
            return True
        if as_class and any(name in c.split() for c in _CLASS_NAMES.findall(src)):
            return True
    blocks = [src] if kind == "mermaid" else _MERMAID_BLOCK.findall(src) if kind == "markdown" else []
    for block in blocks:
        for line in block.splitlines():
            line = line.split("%%", 1)[0]
            head, sep, label = line.partition(":")
            # A sequence diagram's arrow label is text the page matches (messageEls); elsewhere `:` is not a label.
            if sep and re.search(r"-+>>?|--?[x)]", head) and low in label.lower():
                return True
            ids = re.findall(r"[A-Za-z_][\w-]*", _MERMAID_LABELS.sub(" ", head if sep and re.search(r"-+>>?", head) else line))
            if any(id_hit(i) for i in ids):
                return True
    return False


def _anim_inside(selector: str, lane: str, st: CanvasState) -> dict | None:
    """What a point does INSIDE an animation (vela's design, 2026-11-19 15:38), for the point's and each cue
    mark's result, or None when it doesn't reach into one.

    The page resolves it; the server knows only what the page reported on render (`/rendered`: the names a
    file declared in `window.highlights`, None for no API, and its beats). So this answers the agent:
    `{frame, highlight, beat}` when a declared name lights it, or `{frame, reason, highlights, beats}` when it
    lights nothing in particular: `not_declared`, `no_highlight_api` or `not_loaded` (no report yet). Why:
    on 2026-11-19 magnus narrated [point:#v3-mic] marks into an animation for a minute and nothing lit, and
    nothing told him. A scoped beat that is not a highlight, the frame itself, a clear and a CSS selector
    say nothing here, as before. An unscoped name another (non-animation) frame's source holds is the
    page's DOM match, which always wins. The page prefers the frame its camera is on; the server does not
    know which, so a name two animations declare names both (`also_in`)."""
    sel = str(selector or "").strip()
    if not sel:
        return None
    with _lock:
        frames = dict(st.lanes.get(lane, {}))
    anims = {fid: f for fid, f in frames.items() if f.get("kind") == "anim" and not f.get("hidden")}
    if not anims:
        return None

    def why(fid: str, f: dict) -> dict:
        if "highlights" not in f:
            return {"frame": fid, "reason": "not_loaded"}
        lights = f.get("highlights")
        return {"frame": fid, "reason": "no_highlight_api" if lights is None else "not_declared",
                "highlights": list(lights or []), "beats": list(f.get("beats") or [])}

    def lit(fid: str, name: str) -> dict:
        return {"frame": fid, "highlight": name, "beat": name in (anims[fid].get("beats") or [])}

    scoped = re.match(r"^([#.]?[A-Za-z0-9._-]+):(.+)$", sel)
    if scoped:
        fid, name = re.sub(r"^[#.]", "", scoped.group(1)), scoped.group(2)
        f = anims.get(fid)
        if f is None:
            return None
        if name in (f.get("highlights") or []):
            return lit(fid, name)
        if name in (f.get("beats") or []):
            return None                      # a beat, as it always was
        return why(fid, f)
    if not re.fullmatch(r"[#.]?[A-Za-z0-9_-]+", sel):
        return None                          # CSS: the page's alone
    name = re.sub(r"^[#.]", "", sel)
    if name in frames:
        return None                          # the frame itself
    low = name.lower()
    if any(not f.get("hidden") and _dom_answers(f, name, sel.startswith(".")) for f in frames.values()):
        return None                          # an element on the page answers it: the DOM wins
    declared = [fid for fid, f in anims.items() if name in (f.get("highlights") or [])]
    if declared:
        out = lit(declared[0], name)
        if len(declared) > 1:
            out["also_in"] = declared[1:]
        return out
    named = [fid for fid, f in anims.items() if low in str(f.get("content") or "").lower()]
    return why(named[0], anims[named[0]]) if named else None


def _stamp_inside(st: CanvasState, lane: str, selector: str, inside: dict) -> None:
    """The timing log says why a point into an animation lit what it did. A stamp never stops the point."""
    name = getattr(st, "name", None)
    if not name:
        return
    try:
        from .. import timing
        timing.stamp(name, "canvas_point_inside", lane=lane, selector=str(selector)[:80], **inside)
    except Exception:  # noqa: BLE001
        pass


def _no_frame(fid: str, lane: str, st: CanvasState) -> dict:
    """The refusal for a `look` (and `say --show`) at a frame that is not on `lane`. A say about a
    frame that is not there would have him hear "on screen" and see nothing, so it is refused."""
    with _lock:
        frames = list(_rendered(st.lanes.get(lane, {})))
    return {"error": "no frame %r on lane %r" % (fid, lane), "code": "no_such_frame",
            "lane": lane, "frames": frames,
            "remedy": "name one of `frames`, or write the frame's file into your lane folder first "
                      "(`command-bridge status --lane %s` -> canvas.folder)" % lane}


def _off_lane_refusal(path: str, payload: dict, lane: str, st: CanvasState) -> dict:
    """A camera verb from a lane he is not on (`point`, `zoom`, a plain `cue`). The camera is the
    live lane's, so nothing moves — but `point --look` off-lane is not a dead end any more: the remedy
    is the say that CARRIES the frame, which opens his canvas on it when the clip plays.

    JJ, twice: *"You didn't focus the frame, so I didn't understand what you were saying
    ... That issue has happened multiple times already."* The old remedy ("just say what you have")
    was followed to the letter: the agent said "on screen: X", the clip was held, and when he came
    back he heard "on screen" over an old frame."""
    sel = str(payload.get("selector") or "")
    bare = re.sub(r"^[#.]", "", sel.split(":", 1)[0]) if sel else ""
    with _lock:
        frame = bare if bare and bare in st.lanes.get(lane, {}) else "<frame>"
    return {"error": "lane %r is not live — %r has the floor" % (lane, st.live),
            "code": "off_lane", "live_lane": st.live, "lane": lane,
            "remedy": "command-bridge say --lane %s --show %s \"...\" — the camera is the live lane's, "
                      "so carry the frame on your say: it is held for your lane (a raised hand) and "
                      "opens his canvas on that frame before the clip plays" % (lane, frame)}


def shown_frame(lane: str, session: str | None = None) -> dict | None:
    """`{id, age_s}` of the frame `lane` last showed, for `/canvas/status`; None when nothing is."""
    st = state(session)
    s = st.shown.get(lane)
    if not s or s["id"] not in _rendered(st.lanes.get(lane, {})):
        return None
    return {"id": s["id"], "age_s": round(time.time() - s["t"], 2), **({"judged": True} if s.get("judged") else {})}


def canvas_root(session: str) -> Path:
    """`sessions/<session>.canvas/` (spec 022 KD9): beside the turn log and timing log it belongs
    with, per-session prefixed, and inside the already-gitignored `sessions/` runtime-state dir."""
    from ..config import session_dir
    return Path(session_dir()) / ("%s.canvas" % session)


def edit_frame(lane: str, fid: str, base: object, text: object, force: bool = False,
               session: str | None = None) -> tuple[int, dict]:
    """HE EDITS A MARKDOWN FRAME ON THE CANVAS (JJ: "It'd be great if we could edit right in the
    canvas."; on the plan, a plain markdown text box: "Yeah, I agree with both."). Writes `text` over the
    frame's own file and returns (http code, body).

    Only an existing markdown frame, named by lane and id, never by a path from the page. CONFLICT-SAFE: `base` is the
    text his editor started from; if the file no longer holds it (the agent rewrote it while he typed), nothing is
    written and the body carries the file's `current` text, unless `force` (his "save anyway"). The file's line endings
    are kept. Written atomically and NOT recorded as already rendered, so the watcher re-renders it on every page."""
    from ..config import CANVAS_EDIT_MAX_BYTES
    from . import folder as canvas_folder
    st = state(session)
    if not st.store.enabled:
        return 409, {"error": "this canvas has no folder to write to", "code": "no_store",
                     "remedy": "start serve with a session directory (COMMAND_BRIDGE_DIR) so the canvas has lane folders"}
    if not isinstance(text, str) or not isinstance(base, str):
        return 400, {"error": "an edit is {lane, id, base, text}", "code": "bad_request",
                     "remedy": "POST /frame-edit {lane, id, base, text, force?}"}
    if len(text.encode("utf-8")) > CANVAS_EDIT_MAX_BYTES:
        return 413, {"error": f"an edit is at most {CANVAS_EDIT_MAX_BYTES} bytes", "code": "too_big",
                     "remedy": "split the frame, or edit its file directly"}
    with _lock:
        f = st.lanes.get(lane, {}).get(fid)
        name, kind = (f.get("file"), f.get("kind")) if f else (None, None)
    if not f:
        return 404, {"error": f"no frame {fid!r} on lane {lane!r}", "code": "no_frame",
                     "remedy": "the frame is gone from the canvas: copy your text and cancel"}
    # The file name is the canvas's own record of the frame, never the page's; still only a bare name in the lane folder.
    if kind != "markdown" or not isinstance(name, str) or Path(name).name != name or name in ("", ".", "..") \
            or "/" in name or "\\" in name or not name.lower().endswith((".md", ".markdown")):
        return 400, {"error": f"{fid!r} is not a markdown frame", "code": "not_editable",
                     "remedy": "only a markdown (.md) frame can be edited on the canvas"}
    path = st.store.lane_dir(lane) / name
    # ONE SAVE AT A TIME, read to write (review of f79d329, finding 8): two pages saving at once would both pass the
    # check and the second would silently replace the first.
    with _EDIT_LOCK:
        try:
            raw = path.read_bytes()
        except OSError:
            return 404, {"error": f"{name} is gone from lane {lane!r}", "code": "no_file",
                         "remedy": "the frame's file was moved or deleted: copy your text and cancel"}
        current = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
        if not force and current != base.replace("\r\n", "\n"):
            return 409, {"error": f"{fid} changed while he edited it", "code": "conflict", "current": current,
                         "remedy": "save anyway to replace it with his text, or cancel to keep the agent's"}
        out = text.replace("\r\n", "\n")
        if b"\r\n" in raw:
            out = out.replace("\n", "\r\n")
        try:
            canvas_folder._atomic_write(path, out.encode("utf-8"))
        except OSError as exc:      # held past replace()'s retries (Windows), or a full disk (review finding 6)
            try:
                path.with_name(path.name + ".tmp").unlink()
            except OSError:
                pass
            return 500, {"error": f"could not write {name}: {exc}", "code": "write_failed",
                         "remedy": "save again in a moment; if it keeps failing, another program holds the file"}
    return 200, {"saved": True, "lane": lane, "id": fid, "file": name, "path": str(path), "chars": len(text),
                 "forced": bool(force)}


_EDIT_LOCK = threading.Lock()
"""edit_frame's read-compare-write, one at a time. Its own lock, not `_lock`: a write can wait out a held file for up to
a second (folder.replace), and the canvas lock serves every page."""


def lane_folder(lane: str, session: str | None = None) -> str | None:
    """Where an agent writes a frame for `lane` — the path `status` and `describe` hand out."""
    st = state(session)
    if not st.store.enabled:
        return None
    return str(st.store.lane_dir(lane))


def set_liaisons(liaisons, session: str | None = None) -> None:
    state(session).liaisons = frozenset(liaisons or ())


def _on_file_upsert(lane: str, frame: dict, session: str | None = None) -> None:
    """The watcher saw a frame file created or changed: render it (spec 022 FR3). Nothing else.

    AN EDIT NEVER MOVES THE CAMERA, on any lane, in any mode. Spec 022 FR7 flew the camera to every
    edit and held the move off-lane; spec 037 turned that off in liaison mode, and JJ turned it off
    everywhere: *"we need to remove the feature or turn off the feature that makes
    the camera move whenever there are edits on a frame. I think the way to move the camera is through
    pointing [with point --look]."* An agent brings the camera with `point <id> --look`."""
    _ops.apply("/frame", {**frame, "lane": lane}, state(session))


def _hidden_count(st: CanvasState, lane: str) -> int:
    """How many of a lane's frames are past the expiry. Caller holds `_lock`."""
    return sum(1 for f in st.lanes.get(lane, {}).values() if f.get("hidden"))


DOCUMENT_KINDS = ("markdown", "html", "svg")


def _embedded(frames: dict[str, dict]) -> set[str]:
    """The image frames a document frame on the same lane draws inside itself: its media, not frames of their own
    (magnus 2026-11-18 13:32 via vela: a `canvas copy` of an .md brought its pictures, and each became a stray frame).
    A LINK to an image keeps it a frame (a link flies the camera to it), and an image an agent showed itself
    (`point`, `say --show`: `shown_at`) is a frame while that show is fresh (vela 13:40). From the frames in memory, a
    document's own text: nothing is read from disk. Caller holds `_lock`."""
    refs: set[str] = set()
    for f in frames.values():
        # Only a document still on the page holds its media, as only a staying frame keeps its sidecars in the
        # archive (mizar on 1ba5b8e): a document past its age gives its fresh images back.
        if f.get("kind") in DOCUMENT_KINDS and isinstance(f.get("content"), str) and not f.get("hidden"):
            refs |= canvas_folder.embedded_refs(f["content"])
    if not refs:
        return set()
    now, max_age = time.time(), canvas_frame_max_age_s()
    out = set()
    for fid, f in frames.items():
        if f.get("kind") != "image" or Path(str(f.get("file") or "")).name not in refs:
            continue
        shown = f.get("shown_at") or 0
        if not shown or (max_age and now - shown > max_age):
            out.add(fid)
    return out


def _rendered(frames: dict[str, dict]) -> dict[str, dict]:
    """A lane's frames as the page knows them: the ones not hidden, and not an image a document there embeds."""
    inside = _embedded(frames)
    return {fid: f for fid, f in frames.items() if not f.get("hidden") and fid not in inside}


def _publish_embedding(st: CanvasState, lane: str, before: set[str], skip: str | None = None) -> None:
    """After a lane changed: an image a document now embeds leaves the page, one no longer embedded comes back."""
    with _lock:
        frames = st.lanes.get(lane, {})
        after = _embedded(frames)
        back = [dict(frames[fid]) for fid in sorted(before - after)
                if fid != skip and fid in frames and not frames[fid].get("hidden")]
        gone = [fid for fid in sorted(after - before) if fid != skip]
    for fid in gone:
        _publish(st, "remove", {"id": fid, "lane": lane})
    for frame in back:
        frame.pop("at", None)
        _publish_frame(st, lane, frame)


def hidden_view(lane: str, st: CanvasState) -> list[dict]:
    """A lane's hidden frames as `status` lists them, most recently fresh first. Caller holds `_lock`."""
    now = time.time()
    rows = sorted((f for f in st.lanes.get(lane, {}).values() if f.get("hidden")),
                  key=canvas_folder.fresh_at, reverse=True)
    return [{"id": f.get("id"), **({"file": f["file"]} if f.get("file") else {}),
             "idle_h": round((now - canvas_folder.fresh_at(f)) / 3600.0, 1)} for f in rows]


def _publish_hidden(st: CanvasState, lane: str) -> None:
    """The lane's hidden count, for the page's empty state, on every change to it: a sweep's crossing, a
    bring-back, a hidden file deleted, an old file arriving. The page held "4 older frames are hidden" with
    2 on the server while only a crossing sent it (the verifier of b1b8862)."""
    with _lock:
        count = _hidden_count(st, lane)
    _publish(st, "hidden", {"lane": lane, "count": count})


def frame_ver(frame: dict) -> str:
    """The version of a frame a page draws: a hash of what decides its layout (kind, content, scale). The page names the
    version each reading is of, and a frame is judged only by a reading of the version it holds now. By content, not by
    write time: a file touched with the same bytes keeps its reading."""
    key = json.dumps([frame.get("kind"), frame.get("content"), frame.get("scale")], default=str, sort_keys=True)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _publish_frame(st: CanvasState, lane: str, frame: dict) -> int:
    """A frame's event, and a chart's rows after it or a late page renders empty axes."""
    n = _publish(st, "frame", {**frame, "ver": frame_ver(frame), "lane": lane})
    if frame.get("rows"):
        _publish(st, "rows", {"id": frame["id"], "lane": lane, "insert": frame["rows"], "remove_all": True,
                              "data_name": frame.get("data_name", "table")})
    return n


def sweep_expired(st: CanvasState | None = None, now: float | None = None,
                  why: str = "tick") -> dict[str, list[str]]:
    """Hide what has crossed the line since the last sweep, off every open page, without a reload
    (JJ: "We should have frames expiring automatically."). Nothing happens on disk.
    Returns {lane: [ids]} newly hidden. Survivors left far apart re-pack, as after a mass archive.
    `why` is what ran it (`tick`, the watcher's clock; `connect`, a page connecting), for that stamp."""
    st = st or state()
    now = time.time() if now is None else now
    max_age = canvas_frame_max_age_s()
    gone: dict[str, list[str]] = {}
    held: dict[str, set[str]] = {}
    with _lock:
        for lane, frames in st.lanes.items():
            inside = None
            for fid, f in frames.items():
                if not f.get("hidden") and canvas_folder.expired(f, now, max_age):
                    if inside is None:
                        inside = held[lane] = _embedded(frames)    # before this lane's documents leave
                    f["hidden"] = True
                    gone.setdefault(lane, []).append(fid)
    for lane, ids in gone.items():
        _publish_hidden(st, lane)        # first, so the last card leaving uncovers the right number
        for fid in ids:
            _publish(st, "remove", {"id": fid, "lane": lane})
        _publish_embedding(st, lane, held.get(lane, set()))   # a document gone by age gives its images back
        _on_lane_shrunk(lane, st.name, why=why)
    return gone


def _replay(st: CanvasState) -> tuple[list[tuple[str, dict]], dict[str, list[str]], dict[str, int]]:
    """What a page connecting is told (`/events`): the frames to render, the ids per lane it may keep,
    and how many each lane has hidden, which is what its empty state counts. A lane of only hidden frames
    stays listed, empty, so a page still holding its cards drops them. Caller holds `_lock`."""
    backlog = [(lane, {**f, "ver": frame_ver(f)}) for lane, frames in st.lanes.items()
               for f in _rendered(frames).values()]
    lane_ids = {lane: list(_rendered(frames)) for lane, frames in st.lanes.items()}
    hidden = {lane: n for lane in st.lanes if (n := _hidden_count(st, lane))}
    return backlog, lane_ids, hidden


def replay(st: CanvasState | None = None) -> tuple[list[tuple[str, dict]], dict[str, list[str]], dict[str, int]]:
    """`_replay` for a caller not already holding the lock, up to the moment: swept first, so a page
    connecting between two sweeps is not sent a frame it would have to drop a moment later."""
    st = st or state()
    sweep_expired(st, why="connect")
    with _lock:
        return _replay(st)


def _on_sidecar(lane: str, name: str, v: str, session: str | None = None) -> None:
    """A picture or video a frame draws was written (`folder.sidecar`): tell the pages its new URL. An html frame was shown again after
    the `_` picture it draws was overwritten in place, and his page still held the old pixels: a `_` image is not a
    frame, so nothing told the page the frame drawing it had changed. The page points every element that names the
    file at `?v=<version>`, as it already does for an image frame (`refreshEmbeds`)."""
    st = state(session)
    with _lock:
        st.files[(lane, name)] = v
    _publish(st, "file", {"lane": lane, "name": name, "v": v})


def _file_versions(st: CanvasState) -> list[dict]:
    """Every sidecar version this server has seen change, as `file` events for a page that connects. Caller holds
    `_lock`. The page keeps them and applies them to each frame as it places it, so their order against the frames
    does not matter."""
    return [{"lane": ln, "name": n, "v": v} for (ln, n), v in getattr(st, "files", {}).items()]


def _on_file_touched(lane: str, fid: str, mtime: float, session: str | None = None) -> None:
    """A frame's file settled with the bytes already on screen, and its mtime is what it is now. A running
    server has to agree with a restarted one, which reads only the mtime: a backdated file drops off, and
    a touched hidden one comes back."""
    st = state(session)
    now, max_age = time.time(), canvas_frame_max_age_s()
    with _lock:
        f = st.lanes.get(lane, {}).get(fid)
        if f is None or f.get("mtime") == mtime:
            return
        f["mtime"] = f["updated"] = mtime
        old = canvas_folder.expired(f, now, max_age)
        drop, back = old and not f.get("hidden"), f.get("hidden") and not old
        if drop:
            f["hidden"] = True
        if back:
            del f["hidden"]
            f.pop("at", None)                        # a stale spot: it takes a free one, as a new frame does
        frame = dict(f)
    if drop or back:
        _publish_hidden(st, lane)
    if drop:
        _publish(st, "remove", {"id": fid, "lane": lane})
        _on_lane_shrunk(lane, st.name, why="ingest")
    if back:
        _publish_frame(st, lane, frame)


def _on_file_delete(lane: str, fid: str, name: str, session: str | None = None) -> None:
    """The watcher saw a frame file deleted: remove the frame. Removing IS deleting the file (FR8)."""
    _ops.apply("/remove", {"id": fid, "lane": lane, "file_gone": True}, state(session))


def _on_lane_shrunk(lane: str, session: str | None = None, why: str = "delete") -> bool:
    """A lane's frame removals have settled (the watcher debounces the burst): if the survivors are
    left SCATTERED, re-pack the lane exactly as `command-bridge relayout` does. Also run on every lane
    at boot, for frames archived while the server was down. Returns whether it re-packed.

    JJ, after ~118 frames were archived and the 4 survivors sat tens of thousands of px
    apart: *"I wonder if that's something that can be part of the tooling and happens automatically
    … so that this doesn't happen again and you don't have to remember it to fix it."* Sticky layout
    still holds for an ordinary delete: only a band wider than `folder.scattered` allows triggers.

    Sizes come from the page's last report, else from the lane's index.json (which keeps the
    page's w/h across a restart, when no page has reported yet). Ink is exempt, as in the packer.

    A re-pack is stamped `canvas_repacked` in the timing log with the lane, what ran the check (`why`:
    `delete`, `tick` or `connect` for the expiry sweep, `ingest` for an old file, `boot`) and both axes'
    widest band against the limit, because the board moving under him used to leave no trace (2026-11-10)."""
    st = state(session)
    sizes: dict[str, dict] = {e["file"]: e for e in st.store.read_index(lane) or [] if e.get("file")}
    with _lock:
        geo = st.geometry.get(lane) or {}
        rows, cols = [], []
        for fid, f in (st.lanes.get(lane) or {}).items():
            at = f.get("at")
            # A hidden frame is not on the board, so it neither holds a gap open nor closes one.
            if not at or f.get("kind") == "ink" or f.get("hidden"):
                continue
            g, disk = geo.get(fid) or {}, sizes.get(f.get("file") or "") or {}

            def size(k: str, g: dict = g, disk: dict = disk) -> float | None:
                v = g.get(k) or disk.get(k)
                return v if isinstance(v, (int, float)) else None
            rows.append((at[1], size("h")))
            cols.append((at[0], size("w")))
    # both axes: the page packs toward the screen's shape, so a wide board scatters sideways too
    rows_gap, limit = canvas_folder.widest_band(rows)
    cols_gap, cols_limit = canvas_folder.widest_band(cols)
    if not (rows_gap > limit or cols_gap > cols_limit):
        return False
    _ops.apply("/relayout", {"lane": lane, "auto": why}, st)   # `auto`: the page waits until he can't see it
    try:
        from .. import timing
        timing.stamp(st.name, "canvas_repacked", lane=lane, why=why, frames=len(rows),
                     rows_gap=round(rows_gap), cols_gap=round(cols_gap), limit=round(limit),
                     cols_limit=round(cols_limit))
    except Exception:  # noqa: BLE001 — a log line must never stop the re-pack
        pass
    return True


def _unstarted(name: str) -> CanvasState:
    """Get-or-create a session's state WITHOUT starting it — for `start_folder`, which is the start."""
    with _states_lock:
        st = _states.get(name)
        if st is None:
            st = _states[name] = CanvasState(name)
        return st


def start_folder(session: str, fresh: bool = False, st: CanvasState | None = None) -> int:
    """Point a canvas at `sessions/<session>.canvas/`, migrate the old single-file store once, load
    every lane folder, and start the index writer and the watcher. Returns frames restored.

    `st` is the session state to load into; absent, the DEFAULT session's — what this function meant
    when a server had one canvas, so its existing callers keep that meaning."""
    if st is None:
        st = _unstarted(default_session())
    st.started = True
    root = canvas_root(session)
    migrated = canvas_folder.migrate(canvas_folder.LEGACY_FILE, root)
    if migrated:
        print(json.dumps({"canvas_migrated": migrated}), file=sys.stderr, flush=True)
    st.store = canvas_folder.FolderStore(root)
    restored = 0
    if not fresh:
        lanes, geo, _ = st.store.load()
        with _lock:
            st.lanes.update(lanes)
            st.geometry.update(geo)
        restored = sum(len(f) for f in lanes.values())
        for lane in lanes:
            _on_lane_shrunk(lane, st.name, why="boot")
    st.store.start(partial(_canvas_snapshot, st))
    if st.watcher is not None:
        st.watcher.stop()
    from .watcher import Watcher
    st.watcher = Watcher(st.store, partial(_on_file_upsert, session=st.name),
                         partial(_on_file_delete, session=st.name),
                         partial(_on_lane_shrunk, session=st.name),
                         on_touched=partial(_on_file_touched, session=st.name),
                         on_tick=partial(sweep_expired, st),
                         on_sidecar=partial(_on_sidecar, session=st.name))
    st.watcher.start()
    return restored

# Mirrors the voice tunnel's live lane, when there is one. Replaced by `serve`;
# the default is inert so importing the module never reaches for another tool.
_follower = Follower(enabled=False)


def set_live(lane: str, session: str | None = None) -> int:
    """Give a lane the floor — in one session's canvas (absent = the default). The one place a live
    lane moves.

    Factored out because there are now two callers with the same semantics: the
    human clicking a chip, and the canvas following the voice tunnel. A second
    copy of "switch, clear the hand, publish, persist" would drift.
    """
    st = state(session)
    with _lock:
        if st.live == lane:
            return 0
        st.live = lane
        st.hands.pop(lane, None)
        st.lanes.setdefault(lane, {})
        # The page fires its own copy on the switch. Drop ours so a browser
        # connecting AFTER the switch does not replay a schedule that has
        # already run.
        armed = st.armed.pop(lane, None)
        pt = st.point.get(lane)
        # A camera move held while this lane was in the background (spec 017). Popped here, published
        # below, and gone — it fires exactly once, on the switch it was waiting for.
        look = st.look_held.pop(lane, None)
    st.store.touch()
    # What was held may have crossed the line while it waited: its frame goes back on the page first.
    if look and look.get("id"):
        keep_fresh(lane, str(look["id"]), st)
        _owed_shown(st, lane, str(look["id"]))   # the held look fires now, on his switch
    if armed:
        _keep_cue_fresh(armed, lane, st)
    n = _publish(st, "switch", {"lane": lane})
    # REPLAY A HELD `look` BEFORE THE HELD CLIPS (spec 017 FR2/FR3). The voice server flushes this
    # lane's held voice clips immediately AFTER this returns (`_set_lane` → `set_live` → then
    # `_flush_lane_held`), so publishing the camera move here — synchronously, before the flush —
    # is what lands JJ on the frame FIRST, then starts the clip that talks about it. Published after
    # the `switch` event so the page has already made this lane's canvas current, and before the
    # point restore so the deliberate pre-position wins the camera and the highlight lands on top.
    if look:
        _publish_look(st, "look", look)
    # RESTORE THE LANE'S POINT (2026-09-07). The page renders the newly-live lane fresh, so a
    # highlight set on it earlier is gone until re-sent. Without this, pointing at a box, switching
    # away to another agent, and switching back left the box unmarked — the referent vanished the
    # moment his attention returned. Published AFTER the switch so the lane's canvas is up first.
    if pt:
        _publish(st, "point", pt)
    return n


def live_lane(session: str | None = None) -> str:
    return state(session).live


def _surface_canvas_turn(lane: str, text: str, session: str | None = None) -> dict | None:
    """Append a canvas-sourced turn so the agent's `watch` returns it (spec 015 AC4).

    The whole agent contract is `watch` → turns → act; an inbound canvas action (a draw, later a
    point) reaches the agent the SAME way speech does — as a turn on its watch — rather than a
    second inbound channel it would have to poll. Tagged `source="canvas"` so the agent knows to go
    `shot` the frame and read it, and addressed to `lane` (the live lane he drew on) so that lane's
    own lane-filtered watch delivers it and no one else's.

    Best-effort by design: the frame is already stored and on screen before this runs, so a log
    write that fails must never fail the draw. The turn-log store is imported lazily (and named to
    stay distinct from this module's canvas `Store`) so the module's import surface is unchanged.
    """
    from .. import store as turnlog

    try:
        now = time.time()
        return turnlog.append_turn(
            session=state(session).session, text=text, t_start=now, t_end=now,
            addressed=True, reason="canvas", lane=lane, stamp_lane=True, source="canvas")
    except Exception:  # noqa: BLE001 — surfacing is best-effort; the draw itself already succeeded
        return None


DRAW_SHOTS_DIR = Path.home() / ".command-bridge-draws"
"""Where an auto-shot of a human draw lands. Home-based so it is always writable, and the EXACT path
rides in the canvas turn's text — the agent reads the file the turn names, it never guesses the dir."""


def _draw_shot_path(lane: str, fid: str) -> Path:
    """A collision-free PNG path for this draw. The millisecond stamp keeps a re-drawn `ink-0` from
    overwriting a previous shot before the agent has read it, and the sanitise keeps a lane or frame
    id from escaping the directory."""
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in "%s-%s" % (lane, fid))
    return DRAW_SHOTS_DIR / ("%s-%d.png" % (safe, int(time.time() * 1000)))


def _spawn_draw_shot(lane: str, out: Path, session: str | None = None) -> None:
    """Shoot `lane`'s canvas in a private browser, in the BACKGROUND, so a human draw reaches the
    agent WITH its picture rather than a pointer to go run `shot` (JJ: "wouldn't it be
    better that whatever you receive is the screenshot").

    A subprocess, on purpose and twice over: the shot drives sync Playwright, which cannot run inside
    this server's event loop; and a separate process means a missing browser degrades to 'the file
    never appears', never a wedged draw. Fire-and-forget — the frame and the turn are already
    delivered, so the picture simply arrives a few seconds behind, at the path the turn already named.
    `python -m command_bridge` rather than the console script, so it runs whether or not `bin/` is on
    the server's PATH (the same reason __main__.py exists)."""
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [sys.executable, "-m", "command_bridge", "shot",
             "--session", state(session).session, "--lane", lane, "--out", str(out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    except Exception:  # noqa: BLE001 — a shot that cannot even start must not fail the draw
        pass


def _canvas_snapshot(st: CanvasState | None = None) -> dict:
    """What the writer thread persists (one session's canvas). Called off the request path."""
    st = st or state()
    with _lock:
        return {"lanes": {lane: dict(frames) for lane, frames in st.lanes.items()
                          if frames},
                "geometry": {lane: dict(g) for lane, g in st.geometry.items() if g},
                "live": st.live}


def _live_subscribers(st: CanvasState) -> list:
    """The queues whose stream is still open, the dead ones dropped from the list. Caller holds `_lock`.

    A stream's end marks its queue `dead` rather than removing it, because that end must never take `_lock`
    (canvas/aio.py handle_events): the removal happens here, under the lock its callers already hold."""
    if any(getattr(q, "dead", False) for q in st.subscribers):
        st.subscribers[:] = [q for q in st.subscribers if not getattr(q, "dead", False)]
    return st.subscribers


def subscriber_count(session: str | None = None) -> int:
    """How many streams are open on `session` (absent = the default), dead ones already dropped."""
    st = state(session)
    with _lock:
        return len(_live_subscribers(st))


SILENT_AFTER_S = 5.0
"""How long a page may go without answering a camera move sent to it before its stream counts as silent. A live page
answers at once (framed, waiting, parked); a page that took looks and said nothing for this long is a stream still
open on a page that is gone, frozen or asleep, which counted as delivered and was not."""


def tag_stream(q: Any, view: str | None, peer: str | None, agent: str) -> None:
    """Name a page's stream queue: its view id, where it connects from, a coarse client and when it opened."""
    q.view = view if view else None
    q.peer = peer
    q.client = "android" if "Android" in agent else "iphone" if "iPhone" in agent else "desktop" if agent else "unknown"
    q.opened = time.time()
    q.looks = []                       # the looks sent to it not yet answered, newest last, at most a few
    q.answered = 0.0


def _silent(q: Any, now: float) -> bool:
    """A stream sent a look SILENT_AFTER_S ago or more that its page has not answered since."""
    return any(at <= now - SILENT_AFTER_S and at > getattr(q, "answered", 0.0) for at in getattr(q, "looks", ()))


def _heard(st: CanvasState, view: str | None, peer: str | None, at: float) -> None:
    """A page answered the look `at`: its streams are not silent for it, or for anything sent before. Under _lock.

    Its streams are the ones carrying its view (the shell's and its canvas frame's); when none does (a canvas frame
    from before streams carried the view, a page reloaded mid-move), the view-less streams from where it posts."""
    subs = _live_subscribers(st)
    by_view = bool(view) and any(getattr(q, "view", None) == view for q in subs)
    for q in subs:
        if (by_view and getattr(q, "view", None) == view) or (not by_view and getattr(q, "view", None) is None
                                                              and getattr(q, "peer", None) == peer):
            q.answered = max(getattr(q, "answered", 0.0), at)
            q.looks = [a for a in getattr(q, "looks", []) if a > at]


def silent_streams(session: str | None = None, now: float | None = None) -> list[dict]:
    """The open streams whose page took a camera move and never answered it: `status` lists them, so a dead page is
    seen, not counted as one that got the look. Numbers and ids only."""
    st, now = state(session), time.time() if now is None else now
    with _lock:
        qs = [q for q in _live_subscribers(st) if _silent(q, now)]
        return [{"view": getattr(q, "view", None), "peer": getattr(q, "peer", None),
                 "client": getattr(q, "client", "unknown"), "open_s": int(now - getattr(q, "opened", now)),
                 "unanswered": len(getattr(q, "looks", [])),
                 "oldest_unanswered_s": int(now - min(getattr(q, "looks", [now])))} for q in qs]


def _fanout(st: CanvasState, event: str, payload: dict) -> int:
    with _lock:
        targets = list(_live_subscribers(st))
    for q in targets:
        q.put((event, payload))
    return len(targets)


def _publish(st: CanvasState, event: str, payload: dict) -> int:
    """Every canvas event goes out here. The default session's still goes through the module-level
    `publish` BY NAME, as it did when there was one canvas, so a wrapper installed on it (the suite's
    event tracers) keeps seeing it."""
    if st.name == default_session():
        return publish(event, payload)
    return _fanout(st, event, payload)


def _publish_look(st: CanvasState, event: str, payload: dict) -> int:
    """An agent's camera move: stamped on the server's clock and kept as its lane's last, for `last_look`."""
    msg = {**payload, "at": time.time()}
    with _lock:
        st.last_look[_lane_of(msg)] = (event, msg)
        # DELIVERED IS TO A PAGE THAT ANSWERS: a stream that took an earlier move and never answered it (`_silent`, a
        # page gone, frozen or asleep) is sent this one too, in case it wakes, but is not counted as having got it.
        targets = list(_live_subscribers(st))
        silent = sum(1 for q in targets if _silent(q, msg["at"]))
        for q in targets:
            q.looks = (list(getattr(q, "looks", [])) + [msg["at"]])[-8:]
    sent = _publish(st, event, msg)
    n = max(0, sent - silent)
    look_reached(st, msg["at"], n)
    # SENT, AND TO HOW MANY PAGES (backlog 10-02, focus misses on a long-open page; vela, 2026-11-14). The
    # page stamps what it did with it as `canvas_look_outcome`, keyed by the same `at`: a look sent to a page
    # with no outcome never arrived.
    # A stamp never stops the look it describes.
    name = getattr(st, "name", None)
    if name:
        try:
            from .. import timing
            timing.stamp(name, "canvas_look_sent", event=event, lane=_lane_of(msg), at=msg["at"],
                         target=str(msg.get("id") or msg.get("selector") or "")[:80], delivered_to=n,
                         **({"silent": silent} if silent else {}))
        except Exception:  # noqa: BLE001
            pass
    return n


def last_look(st: CanvasState, lane: str) -> tuple[str, dict] | None:
    """The live lane's last camera move, as a replay for a page connecting now (see `CanvasState.last_look`)."""
    with _lock:
        got = st.last_look.get(lane)
    return (got[0], {**got[1], "replay": True}) if got else None


LOOK_ANSWERS_KEPT = 24
"""How many recent looks keep their per-page answers for `look_verdict`: the newest, nothing grows."""


def _look_entry(st: CanvasState, at: float) -> dict:
    """The answers kept for the look `at`, made if new; the oldest dropped past LOOK_ANSWERS_KEPT. Under _lock."""
    got = st.look_answers.get(at)
    if got is None:
        got = st.look_answers[at] = {"reached": None, "pages": {}}
        for old in sorted(st.look_answers)[:max(0, len(st.look_answers) - LOOK_ANSWERS_KEPT)]:
            del st.look_answers[old]
    return got


def look_reached(st: CanvasState, at: float, n: int) -> None:
    """The look stamped `at` was sent to `n` pages (`canvas_look_sent`'s `delivered_to`)."""
    with _lock:
        _look_entry(st, at)["reached"] = n


def look_answered(st: CanvasState, at: float, view: str | None, outcome: str | None = None,
                  visible: bool | None = None, in_view: bool | None = None, peer: str | None = None) -> None:
    """A page said what it did with the look stamped `at` (`/canvas/look-outcome`): it got it, and what it did, kept
    per page (its latest word: `framed` then `landed`) for `look_verdict`.

    A page that names no view is keyed by `peer`, where it posts from: a key per answer counted its `framed` then
    `landed` as two pages, and the wait ended before another page could answer (mizar). Two view-less pages behind one
    address count as one, which errs the safe way: too few answers only lets the wait run to its grace. Their words
    share the key, so a landing in view on a visible page is the strongest a key holds: a later weaker word (the
    other tab's other_lane) never replaces it, or yes would flip to no (mizar)."""
    with _lock:
        _heard(st, view, peer, at)                      # its streams answered: not silent
        if outcome is not None:
            pages = _look_entry(st, at)["pages"]
            page = view or f"peer:{peer or '?'}"
            word = {"outcome": outcome, "visible": visible, "in_view": in_view}
            if not (_landed_in_front(pages.get(page)) and not _landed_in_front(word)):
                pages[page] = word
        if not view:
            return                                      # no view: not a page `canvas_view` can name
        if at > st.answered.get(view, 0.0):
            st.answered[view] = at
        if len(st.answered) > 24:                       # the newest two dozen pages, nothing grows
            for k, _ in sorted(st.answered.items(), key=lambda kv: kv[1])[:len(st.answered) - 24]:
                del st.answered[k]


def _landed_in_front(p: dict | None) -> bool:
    """A page's word is a landing he saw: it landed the look, in view, on a page that is visible."""
    return bool(p) and p["outcome"] == "landed" and p.get("visible") is True and p.get("in_view") is not False


NOT_LANDED_IN_FRONT = {"other_lane", "superseded", "expired", "hand"}
"""What a page in front answered that means the frame did not land there (and `landed` out of view)."""


def look_verdict(st: CanvasState, at: float) -> dict:
    """WHETHER THE LOOK `at` LANDED IN FRONT OF HIM: `yes` when a VISIBLE page landed it in view; `no` when a page in
    front answered and none landed it (another lane, superseded, expired, his hand, landed out of view); else
    `cannot_tell`, with `why` in the pages' own terms. A hidden page saying `landed` is no landing he saw: the case of
    a phone in the background that answered while three pages had been sent the look."""
    with _lock:
        got = st.look_answers.get(at) or {"reached": None, "pages": {}}
        pages = [dict(p) for p in got["pages"].values()]
        reached = got["reached"]
    front = [p for p in pages if p.get("visible") is True]
    out: dict = {"reached": reached, "answered": len(pages), "visible": len(front)}
    if any(_landed_in_front(p) for p in front):
        out["landed"] = "yes"
    elif any(p["outcome"] in NOT_LANDED_IN_FRONT or (p["outcome"] == "landed" and p.get("in_view") is False)
             for p in front):
        out["landed"] = "no"
    else:
        out["landed"] = "cannot_tell"
        out["why"] = (f"no page of his in front answered: {reached if reached is not None else '?'} pages reached, "
                      f"{len(pages)} answered, {len(front)} visible; it lands when he brings one forward")
    return out


async def await_landed(st: CanvasState, at: float, grace: float, step: float = 0.05) -> dict:
    """`look_verdict` for the look `at`, as soon as it is `yes` or `no`, else as it stands after `grace` seconds. Nothing
    is waited for when nothing can still answer: a look that reached no page (his canvas closed, nothing connected),
    or one whose every page has answered already."""
    import asyncio
    loop = asyncio.get_running_loop()
    end = loop.time() + grace
    while True:
        got = look_verdict(st, at)
        all_in = got["reached"] is not None and got["answered"] >= got["reached"]
        if got["landed"] != "cannot_tell" or all_in or loop.time() >= end:
            return got
        await asyncio.sleep(step)


def not_landed(st: CanvasState, lane: str | None, view: str | None, now: float) -> str | None:
    """The frame of `lane`'s last camera move when the page `view` has not answered it for LOOK_ANSWER_GRACE_S,
    else None (JJ, the app minimized: "the frame didn't move"). A page that can run a look
    answers it at once, whatever it did with it, so silence past the grace means the page never ran it: frozen
    in the background, or its stream dead until it reconnects. Only the answer of the page he is on counts: a
    page that names no view (a bare `/canvas` tab, `shot`, `inspect`, spectate) is never his, and counting it
    hid a frozen phone behind an agent's screenshot (the verifier)."""
    from ..config import LOOK_ANSWER_GRACE_S
    if not lane:
        return None
    with _lock:
        got = st.last_look.get(lane)
        heard = st.answered.get(view, 0.0) if view else 0.0
    if not got:
        return None
    msg = got[1]
    at = msg.get("at") or 0.0
    if now - at < LOOK_ANSWER_GRACE_S or heard >= at:
        return None
    return str(msg.get("id") or msg.get("selector") or "") or "(whole lane)"


def publish(event: str, payload: dict, session: str | None = None) -> int:
    """Fan one SSE event out to every browser showing `session` (absent = the default). Returns the
    count."""
    return _fanout(state(session), event, payload)


def publish_all(event: str, payload: dict) -> int:
    """Fan one SSE event out to every browser on EVERY session — for what is about the page itself
    (a `reload`), never about one conversation's canvas."""
    with _states_lock:
        sts = list(_states.values())
    return sum(_fanout(st, event, payload) for st in sts)


def _lane_of(payload: dict) -> str:
    return str(payload.get("lane") or DEFAULT_LANE)


def _frame_view(lane: str, fid: str, measured: bool = True, st: CanvasState | None = None) -> dict:
    """A frame as `status` reports it: what it is, plus where it landed.

    `measured` says whether a page is connected (its geometry can be trusted): with none, the spec-019
    legibility is nulled the same way the viewport is, since a stale reading is a lie (FR2)."""
    st = st or state()
    f = st.lanes[lane][fid]
    out = {"id": fid, "kind": f["kind"], "title": f["title"]}
    # A render failure the page reported (JJ) — carried on the frame, not the geometry, so
    # it survives with no live page and reaches an agent that drew off the lane JJ is watching.
    if f.get("render_error"):
        out["render_error"] = f["render_error"]
    if f.get("scale"):
        out["scale"] = f["scale"]
    if f.get("at"):
        out["at"] = f["at"]
    # Age in seconds, so the agent can decide whether a frame is stale without
    # doing clock arithmetic against a wall-clock string it has to parse.
    if f.get("created"):
        out["age_s"] = round(time.time() - f["created"], 1)
        out["created"] = f["created"]
    if f.get("updated"):
        out["updated_s"] = round(time.time() - f["updated"], 1)
    geo = (st.geometry.get(lane) or {}).get(fid)
    if geo and not _of_version(geo, frame_ver(f), st.geometry_at.get(lane) or 0.0, f.get("updated") or 0.0):
        geo = {k: v for k, v in geo.items() if k not in MEASURES}   # where it sits, but no verdict on this version
    if geo:
        out.update(geo)
    # spec 019: the effective min font, fit scale and `readable` verdict — nulled when no page is
    # connected (see `measured`). frame_legibility re-states min_font_px / fit_scale from the geometry
    # merged above and adds `readable`, so a stale geo value cannot leak in as a live reading.
    out.update(frame_legibility(geo if measured else None))
    if not measured:
        for k in ("image_px", "tall_x", "image_share", "pictures_loading", "contrast"):
            out.pop(k, None)        # merged from the raw geometry above; with no page it is a stale reading
    return out


def _lane_summary(st: CanvasState | None = None) -> list[dict]:
    # An EMPTY lane is not a lane, it is a name somebody typed. Switching to one
    # materialises it (`/switch` setdefaults so the floor always has somewhere to
    # land), and clicking a chip is a switch — so browsing the header used to
    # leave a permanent empty chip behind, and every agent that ever touched the
    # canvas added one. Show a lane when it has something to show, is live, or is
    # asking to be.
    st = st or state()
    return [
        {"lane": name, "frames": len(_rendered(frames)), "live": name == st.live,
         **({"raised": st.hands[name]} if name in st.hands else {})}
        for name, frames in sorted(st.lanes.items())
        if _rendered(frames) or name == st.live or name in st.hands
    ]


def viewport_with_aspect(vp: dict | None) -> dict | None:
    """The reported viewport with its DERIVED aspect ratio folded in (spec 018 FR3/KD2).

    `aspect = width / height` (2 dp) — a value an agent reads to author a diagram toward the canvas
    shape (a wide canvas gets a wide diagram) instead of guessing and drawing a tall frame that never
    fits. Derived here, from the single measured `width`/`height` the page pushes to `/placed`, so it
    is never a second inferable number that can disagree with the ratio the fit uses (NFR1). Returns
    None unchanged when there is no viewport (no page connected — a stale ratio is a lie), and leaves
    a viewport that carries no width/height untouched rather than inventing an aspect."""
    if not vp:
        return None
    out = dict(vp)
    w, h = out.get("width"), out.get("height")
    if w and h:
        out["aspect"] = round(w / h, 2)
    return out


def page_label(viewport: dict | None) -> str:
    """A page named by the shape of its canvas, which is what changes a frame's reading: `portrait 412x780`."""
    w, h = (viewport or {}).get("width"), (viewport or {}).get("height")
    if not (isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0):
        return "a page"
    return f"{'portrait' if h > w else 'landscape'} {int(w)}x{int(h)}"


def strictest_reading(readings: dict[str, dict], fid: str, showing: list[str]) -> dict | None:
    """One frame's reading, judged by the pages SHOWING its lane, the strictest of them on each measure: the
    smallest text, the tallest shape (with that page's picture share), the worst contrast. `on` names the page
    each came from, so a warning measured on his phone is not read as a laptop problem. None when none of
    them has measured the frame. PURE."""
    cand = [(r["frames"][fid], page_label(r.get("viewport"))) for v in showing
            if isinstance(r := readings.get(v), dict) and isinstance((r.get("frames") or {}).get(fid), dict)]
    if not cand:
        return None

    def worst(value, lower_is_worse: bool) -> tuple[dict, str] | None:
        best: tuple[float, dict, str] | None = None
        for g, label in cand:
            v = value(g)
            if isinstance(v, (int, float)) and (best is None or (v < best[0] if lower_is_worse else v > best[0])):
                best = (v, g, label)
        return (best[1], best[2]) if best else None

    geo, on = dict(cand[0][0]), {}
    for key in ("min_font_px", "fit_scale", "tall_x", "image_share", "pictures_loading", "contrast"):
        geo.pop(key, None)
    # Any page still waiting on pictures has no final shape yet, so the verdict is still coming.
    loading = max((g.get("pictures_loading") or 0 for g, _ in cand
                   if isinstance(g.get("pictures_loading"), int)), default=0)
    if loading > 0:
        geo["pictures_loading"] = loading
    small = worst(lambda g: g.get("min_font_px"), True)
    if small:
        geo["min_font_px"], on["min_font_px"] = small[0]["min_font_px"], small[1]
        if small[0].get("fit_scale") is not None:
            geo["fit_scale"] = small[0]["fit_scale"]
    tall = worst(lambda g: g.get("tall_x"), False)
    if tall:
        geo["tall_x"], on["tall_x"] = tall[0]["tall_x"], tall[1]
        if tall[0].get("image_share") is not None:
            geo["image_share"] = tall[0]["image_share"]
    con = worst(lambda g: g["contrast"].get("ratio") if isinstance(g.get("contrast"), dict) else None, True)
    if con:
        geo["contrast"], on["contrast"] = con[0]["contrast"], con[1]
    if on:
        geo["on"] = on
    return geo


MEASURES = ("min_font_px", "fit_scale", "tall_x", "image_share", "pictures_loading", "contrast", "image_px", "on")
"""What a page's reading says about how a frame READS (as against where it sits): the fields a reading of an older
version of the frame must not lend the current one."""


def _of_version(g: object, ver: str | None, arrived: float, since: float) -> bool:
    """Whether one page's reading of a frame is a reading of its current version. A page names the version it drew
    (`ver`); a page that predates that is held to arrival after the write instead."""
    if not isinstance(g, dict):
        return False
    if g.get("ver") is not None or ver is None:
        return g.get("ver") == ver
    return arrived >= since


def current_reading(readings: dict[str, dict], geometry: dict, geometry_at: float | None, fid: str,
                    showing: list[str], updated: float | None, ver: str | None = None) -> dict | None:
    """The reading a frame is judged by: the strictest of the pages named (`pages_showing`), counting only readings
    that arrived AFTER the frame's last write. With no page named, the last open canvas's. A named page that has not
    measured the frame leaves it unmeasured: another page's screen says nothing of his. PURE.

    A page measures a frame only when it lays it out, so after a rewrite the last reading can still be of the old
    version: a frame trimmed to fit was refused as too tall on the shape it had before the trim. A reading from before
    the write is no reading: the frame is unmeasured, which the say gate already waits on for its render window and
    then lets speak."""
    since = updated or 0.0
    fresh = {v: r for v, r in (readings or {}).items() if isinstance(r, dict)
             and _of_version(((r.get("frames") or {}).get(fid)), ver, r.get("at") or 0.0, since)}
    got = strictest_reading(fresh, fid, showing)
    if got is not None or showing:
        return got
    g = (geometry or {}).get(fid)
    return g if _of_version(g, ver, geometry_at or 0.0, since) else None


def frame_legibility(geo: dict | None) -> dict:
    """Per-frame legibility for `status` (spec 019 FR2) — the same page-measures / server-relays path
    as the viewport (KD1).

    Reads the EFFECTIVE min font + contain-fit scale the page pushed to `/placed` (`min_font_px`,
    `fit_scale`) out of the frame's geometry, and derives `readable = min_font_px >= READABLE_PX`. The
    server RELAYS; it never computes a font size (TC1). Pass `geo=None` when no page is connected — the
    values come back null, exactly as the viewport is null with no page, because a stale legibility is
    a lie an agent would author against."""
    g = geo or {}
    mf = g.get("min_font_px")
    fs = g.get("fit_scale")
    readable = (mf >= READABLE_PX) if isinstance(mf, (int, float)) else None
    out = {"min_font_px": mf, "readable": readable, "fit_scale": fs}
    # THE WORST PICTURE the page measured (low-res, 2026-11-13), relayed the same way and only with a page
    # connected. Left out of this projection, /canvas/status read image_px None for every frame and `say`
    # never warned (mizar's block C FAIL): the page measured it and /placed stored it for nothing.
    if isinstance(g.get("image_px"), dict):
        out["image_px"] = g["image_px"]
    # Its shape against the canvas's (`tall_x`) and its worst text against what is behind it (`contrast`),
    # measured on his page in the theme it shows, relayed the same way; the CLI judges both.
    if isinstance(g.get("tall_x"), (int, float)):
        out["tall_x"] = g["tall_x"]
    if isinstance(g.get("image_share"), (int, float)):
        out["image_share"] = g["image_share"]
    if isinstance(g.get("pictures_loading"), int) and g["pictures_loading"] > 0:
        out["pictures_loading"] = g["pictures_loading"]   # its shape is not final yet: the gate waits
    if isinstance(g.get("contrast"), dict):
        out["contrast"] = g["contrast"]
    if isinstance(g.get("on"), dict):
        out["on"] = g["on"]                 # which page each reading came from (strictest_reading)
    return out


def vendor_file(route: str) -> tuple[bytes, str] | None:
    """A vendored library for this standalone server, as `aio.setup` mounts them for the other: the page names them
    by `/vendor/...` wherever it is served from. None for anything outside that folder."""
    if not route.startswith("/vendor/"):
        return None
    root = os.path.realpath(VENDOR_DIR)
    path = os.path.realpath(os.path.join(root, route[len("/vendor/"):]))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return f.read(), mimetypes.guess_type(path)[0] or "application/octet-stream"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - the base class's signature
        if getattr(self.server, "verbose", False):
            sys.stderr.write("%s %s\n" % (self.address_string(), format % args))

    # ---- plumbing --------------------------------------------------------

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: dict) -> None:
        self._send(code, json.dumps(payload).encode(), "application/json")

    def _event(self, event: str, payload: dict) -> None:
        body = "event: %s\ndata: %s\n\n" % (event, json.dumps(payload))
        self.wfile.write(body.encode())
        self.wfile.flush()

    # ---- routes ----------------------------------------------------------

    def do_GET(self) -> None:
        # Match the PATH, not the raw request line: `/?shot=4000` is still the
        # page, and comparing `self.path == "/"` 404s it. Found by screenshotting
        # the surface and reading `{"error": "not found"}` off the image.
        route = self.path.split("?", 1)[0]
        if route == "/":
            self._send(200, render().encode(), "text/html; charset=utf-8")
        elif route == "/events":
            self._stream()
        elif route == "/status":
            self._status()
        elif route == "/settle":
            # A deliberately slow, empty script. `shot` injects it so the page's
            # LOAD EVENT waits for it — which is what makes a headless capture
            # deterministic instead of a race against the SSE delivering frames.
            # Virtual time cannot be used for this: an open SSE stream is a
            # pending fetch, so the budget never expires and the browser hangs.
            from urllib.parse import parse_qs, urlsplit
            q = parse_qs(urlsplit(self.path).query)
            ms = min(20000, max(0, int((q.get("ms") or ["2500"])[0])))
            time.sleep(ms / 1000)
            self._send(200, b"// settled", "application/javascript")
        elif (found := vendor_file(route)) is not None:
            self._send(200, *found)
        else:
            self._json(404, {"error": "not found"})

    def _status(self) -> None:
        # `status?lane=x` inspects a lane WITHOUT switching to it, so an agent
        # can check its own canvas while somebody else holds the floor.
        want = ""
        if "?" in self.path:
            from urllib.parse import parse_qs, urlsplit
            want = (parse_qs(urlsplit(self.path).query).get("lane") or [""])[0]
        st = state()   # the standalone canvas serves ONE session, the one `serve` started
        folder = lane_folder(want or st.live)
        with _lock:
            clients = len(_live_subscribers(st))
            lane = want or st.live
            frames = [_frame_view(lane, fid, measured=bool(clients), st=st)
                      for fid in _rendered(st.lanes.get(lane, {}))]
            # With nobody connected there IS no viewport. Say so rather than
            # reporting a stale one: an agent told "nothing is visible" behaves
            # correctly, an agent told a lie does not. When there IS one, its
            # aspect ratio rides along so an agent can author to the canvas shape
            # (spec 018 FR3).
            viewport = viewport_with_aspect(st.viewport.get(lane)) if clients else None
            body = {"clients": clients, "lane": lane, "live_lane": st.live,
                    "lanes": _lane_summary(st), "frames": frames,
                    "hidden": hidden_view(lane, st),
                    "viewport": viewport, "page_version": PAGE_VERSION,
                    # Named so a human can find, inspect or delete the record
                    # without being told where it lives.
                    "canvas_dir": str(st.store.root) if st.store.enabled else None,
                    "folder": folder,
                    # Says out loud whether the canvas is following the voice
                    # tunnel. A soft dependency that fails silently must still
                    # be visible when someone asks.
                    "follow": _follower.status()}
        self._json(200, body)

    def _stream(self) -> None:
        q: queue.Queue = queue.Queue()
        st = state()
        sweep_expired(st, why="connect")
        with _lock:
            st.subscribers.append(q)
            backlog, lane_ids, hidden = _replay(st)
            live, hands = st.live, dict(st.hands)
            armed = list(st.armed.values())
            files = _file_versions(st)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            # Announce the page version first. A tab running an older one
            # reloads itself, so the surface upgrades without anyone being
            # asked to refresh — the thing it exists to avoid.
            self._event("version", {"version": PAGE_VERSION})
            # The server is the source of truth for what exists, so say what it
            # believes in BEFORE replaying it: a page that survived a restart is
            # still holding cards this server never heard of, and without this
            # it would show a canvas nobody can address.
            self._event("sync", {"live": live, "lanes": lane_ids, "hands": hands,
                                 **({"hidden": hidden} if hidden else {})})
            # An armed cue is waiting for a switch that has not happened yet, so
            # a page connecting in the meantime has to receive it or the
            # highlights are lost to a reload.
            for a in armed:
                self._event("cue", a)
            for f in files:
                self._event("file", f)
            for lane, frame in backlog:
                self._event("frame", {**frame, "lane": lane})
                # A chart's accumulated rows follow its spec, or a late browser
                # renders empty axes and nothing else.
                if frame.get("rows"):
                    self._event("rows", {"id": frame["id"], "lane": lane,
                                         "insert": frame["rows"], "remove_all": True,
                                         "data_name": frame.get("data_name", "table")})
            while True:
                try:
                    event, payload = q.get(timeout=15)
                    self._event(event, payload)
                except queue.Empty:
                    # A comment line keeps proxies and the browser from
                    # deciding the connection died.
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with _lock:
                if q in st.subscribers:
                    st.subscribers.remove(q)

    # ---- mutations -------------------------------------------------------

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            self._json(400, {"error": "bad json: %s" % exc})
            return
        if self.path == "/batch":
            self._json(200, {"results": self._batch(payload)})
            return
        code, body = self.apply(self.path, payload)
        self._json(code, body)

    # Verb -> route, so a batch element can name the verb an agent already knows
    # rather than a URL it should never have had to learn.
    # spec 022: no draw/remove/clear/look/zoom op — a frame is a file in the lane folder, and the
    # camera moves only on `point --look`. What an agent still CALLS is pointing and switching.
    OPS = {"point": "/point", "cue": "/cue", "switch": "/switch", "relayout": "/relayout",
           "show": "/show"}

    def _batch(self, payload: dict, st: CanvasState | None = None) -> list[dict]:
        """Apply many operations in order, and never abort on one failure.

        A batch is a picture. Losing one frame is better than losing the
        picture, so a failed operation returns its error in place and the rest
        still run — the caller can see exactly which one went wrong.
        """
        st = st or state()
        ops = payload if isinstance(payload, list) else payload.get("ops") or []
        results = []
        for i, op in enumerate(ops):
            if not isinstance(op, dict):
                results.append({"error": "operation %d is not an object" % i})
                continue
            name = str(op.get("op") or "")
            route = self.OPS.get(name)
            if not route:
                results.append({"error": "unknown op %r" % name,
                                "known": sorted(self.OPS)})
                continue
            try:
                code, body = self.apply(route, {k: v for k, v in op.items() if k != "op"}, st)
            except Exception as exc:  # noqa: BLE001 - one bad op must not kill the batch
                results.append({"error": "%s: %s" % (type(exc).__name__, exc), "op": name})
                continue
            results.append(body if code == 200 else {**body, "status": code})
        return results

    def apply(self, path: str, payload: dict, st: CanvasState | None = None) -> tuple[int, dict]:
        """One operation on one session's canvas (absent = the default). Returns (status, body).

        Split out from `do_POST` so `/batch` can run many without re-parsing
        or re-dispatching through HTTP.
        """
        st = st or state()
        lane = _lane_of(payload)

        if path == "/frame":
            fid = str(payload.get("id") or DEFAULT_FRAME)
            frame = {"id": fid, "kind": payload.get("kind", "mermaid"),
                     "content": payload.get("content", ""),
                     "title": payload.get("title", "")}
            if payload.get("scale"):
                frame["scale"] = payload["scale"]
            if payload.get("at"):
                frame["at"] = payload["at"]
            # EVERY FRAME IS A FILE (spec 022 FR9). The watcher arrives here with the file it read
            # (`file`); anything else — a generator (`chart`, the human's ink), an internal script —
            # is written into the lane folder FIRST, atomically, with its hash recorded so the
            # watcher recognises it as already on screen (TC3). One ingestion path, one home for
            # content: the file.
            if payload.get("mtime"):
                frame["mtime"] = payload["mtime"]
            if payload.get("file"):
                frame["file"] = str(payload["file"])
            elif st.store.enabled:
                try:
                    frame["file"] = st.store.write_frame(lane, fid, str(frame["kind"]),
                                                       str(frame["content"]))
                except OSError as exc:
                    return 500, {"error": "could not write the frame file: %s" % exc,
                                 "folder": lane_folder(lane, st.name)}
            # The full path rides on the frame so the page's "copy path" button can hand it to him
            # (JJ: "another one to copy a path to the file the frame is rendering").
            folder = lane_folder(lane, st.name)
            if frame.get("file") and folder:
                frame["path"] = str(Path(folder) / str(frame["file"]))
            with _lock:
                before = _embedded(st.lanes.get(lane, {}))      # which images documents embed, before this one
                # STICKY (spec 022 FR6): a re-render keeps the position the frame already has, so
                # editing a file never makes it jump. A hidden frame has no position on the board any
                # more: its record is days stale, so it takes a free spot, as a new frame does.
                old = st.lanes.get(lane, {}).get(fid)
                if old and old.get("at") and not frame.get("at") and not old.get("hidden"):
                    frame["at"] = old["at"]
                if old and old.get("shown_at"):
                    frame["shown_at"] = old["shown_at"]
                # Age is stamped HERE, not by the caller: an agent that could
                # set its own timestamps could make a stale frame look fresh,
                # and the whole point of showing age is that it is not a claim.
                # Re-placing an id keeps `created` and moves `updated`, so a
                # chart refreshed all afternoon reads as old-and-live rather
                # than new.
                prev = st.lanes.get(lane, {}).get(fid)
                frame["created"] = prev["created"] if prev and prev.get("created") \
                    else time.time()
                frame["updated"] = time.time()
                # A file arriving with an old mtime (`cp -p`, a restored file) is as old as it says: a
                # restart would hide it, so this does too, and its page never gets a frame to drop.
                hide = canvas_folder.expired(frame, frame["updated"], canvas_frame_max_age_s())
                if hide:
                    frame["hidden"] = True
                # Re-placing an id replaces that frame in place. dict preserves
                # insertion order, so an existing id keeps its layout slot.
                st.lanes.setdefault(lane, {})[fid] = frame
                count = len(_rendered(st.lanes[lane]))
                inside = fid in _embedded(st.lanes[lane])
            st.store.touch()
            _publish_embedding(st, lane, before, skip=fid)   # a document's edit can take images off or put them back
            if inside:
                # An image a document on this lane draws: its media, never sent as a frame of its own.
                sent = _publish(st, "remove", {"id": fid, "lane": lane}) if fid not in before and old else 0
                return 200, {"ok": True, "delivered_to": sent, "id": fid, "lane": lane, "kind": frame["kind"],
                             "frames": count, "embedded": True,
                             **({"file": frame["file"]} if frame.get("file") else {})}
            if hide or (old and old.get("hidden")):
                _publish_hidden(st, lane)
            if hide:
                # On the page already, and this version of its file is past the line: it drops.
                sent = _publish(st, "remove", {"id": fid, "lane": lane}) \
                    if old and not old.get("hidden") else 0
                return 200, {"ok": True, "delivered_to": sent, "id": fid, "lane": lane, "kind": frame["kind"],
                             "frames": count, "hidden": True,
                             **({"file": frame["file"]} if frame.get("file") else {})}
            return 200, {"ok": True, "delivered_to": _publish(st, "frame", {**frame, "ver": frame_ver(frame), "lane": lane}),
                         "id": fid, "lane": lane, "kind": frame["kind"], "frames": count,
                         **({"file": frame["file"]} if frame.get("file") else {})}

        if path == "/draw":
            # THE HUMAN DREW (spec 015 T3, KD5). Draw-then-submit: the page hands the accumulated
            # strokes over as ONE svg, and this stores them as an `ink` frame and surfaces the sketch
            # to the agent as a turn its `watch` returns.
            #
            # A DEDICATED OP, NOT `/frame` with kind:ink — and both halves of that are load-bearing.
            # (1) His ink must land on the lane he is LOOKING AT — the live lane — never on a lane an
            # agent named in a payload; a human on a phone has no concept of the caller's lane. (2)
            # `/frame` is the agent's OUTBOUND verb (spec 011); firing a canvas turn on every agent
            # draw would be wrong, so the turn-surfacing lives HERE and `/frame` stays untouched (the
            # constraint: this adds the inbound direction, it does not touch the outbound one).
            target = st.live
            with _lock:
                existing = st.lanes.get(target, {})
                # A stable, collision-free id per sketch so several drawings coexist as SEPARATE
                # frames (KD4 — his raw sketch and the agent's polish sit side by side).
                fid = str(payload.get("id") or "")
                if not fid:
                    n = 0
                    while ("ink-%d" % n) in existing:
                        n += 1
                    fid = "ink-%d" % n
            # Reuse the `/frame` storage path verbatim (no second copy of the age/persist/fan-out
            # rules to drift) by handing it an ink frame pinned to the live lane. NOT under `_lock`:
            # `/frame` takes the lock itself and this Lock is not reentrant.
            code, body = self.apply("/frame", {
                "id": fid, "kind": "ink", "content": payload.get("content", ""),
                "title": payload.get("title") or "sketch", "lane": target,
                **({"at": payload["at"]} if payload.get("at") else {})}, st)
            if code != 200:
                return code, body
            # SURFACE IT (AC4), and PUSH THE PICTURE, not a pointer (JJ). The shot path is
            # computed FIRST so it rides in the very turn the draw surfaces; the shot itself runs in a
            # background process and lands at that path a few seconds later. Best-effort — the frame is
            # already stored and delivered to the page, so neither the turn nor the shot can fail it.
            shot_out = _draw_shot_path(target, fid)
            turn = _surface_canvas_turn(
                target, "drew on lane %s, frame %s · shot: %s" % (target, fid, shot_out), st.name)
            _spawn_draw_shot(target, shot_out, st.name)
            return 200, {**body, "kind": "ink", "source": "canvas", "shot": str(shot_out),
                         "turn": (turn.get("id") if turn else None)}

        if path == "/remove":
            fid = str(payload.get("id") or "")
            with _lock:
                before = _embedded(st.lanes.get(lane, {}))
                known = fid in st.lanes.get(lane, {})
                gone = st.lanes.get(lane, {}).pop(fid, None)
                (st.geometry.get(lane) or {}).pop(fid, None)
                if (st.shown.get(lane) or {}).get("id") == fid:
                    st.shown.pop(lane, None)
                # A held focus on a frame that no longer exists would replay a look at nothing.
                if (st.look_held.get(lane) or {}).get("id") == fid:
                    st.look_held.pop(lane, None)
                count = len(st.lanes.get(lane, {}))
            # Removing a frame IS deleting its file (spec 022 FR8) — otherwise it would come back
            # on the next restart. Skipped when the watcher is reporting the file already gone.
            if gone and gone.get("file") and not payload.get("file_gone") and st.store.enabled:
                st.store.delete_frame(lane, gone["file"])
            if not known:
                return 404, {"error": "no frame %r in lane %r" % (fid, lane),
                             "frames": list(st.lanes.get(lane, {}))}
            st.store.touch()
            if gone and gone.get("hidden"):
                _publish_hidden(st, lane)
            out = {"ok": True, "removed": fid, "lane": lane, "frames": count,
                   "delivered_to": _publish(st, "remove", {"id": fid, "lane": lane})}
            _publish_embedding(st, lane, before, skip=fid)   # its document gone, an embedded image comes back
            return 200, out

        if path == "/clear":
            # Scoped to the caller's lane on purpose: a lane must not be able
            # to delete another lane's work.
            # What is on his page, never a hidden frame: those are the files that "stay in the lane
            # folder" (magnus, 2026-11-06), and nothing he can see asked for them to go.
            with _lock:
                frames = st.lanes.pop(lane, None) or {}
                dropped = _rendered(frames)
                kept = {fid: f for fid, f in frames.items() if fid not in dropped}
                if kept:
                    st.lanes[lane] = kept
                st.geometry.pop(lane, None)
                st.geometry_at.pop(lane, None)
                st.viewport.pop(lane, None)
                st.shown.pop(lane, None)
                # A camera move held for a lane whose frames are being thrown away has nothing left
                # to focus (spec 017) — drop it so a later switch does not replay a look at nothing.
                st.look_held.pop(lane, None)
                empty = not any(st.lanes.values())
            # The files ARE the frames (spec 022): clearing a lane deletes its frame files.
            if st.store.enabled:
                for f in dropped.values():
                    if f.get("file"):
                        st.store.delete_frame(lane, f["file"])
            # `clear` is the explicit throw-this-away verb, so it must not leave
            # a copy that reappears on the next restart. Clearing the LAST lane
            # removes the file outright rather than writing an empty one.
            if empty:
                st.store.discard()
            else:
                st.store.touch()
            sent = _publish(st, "clear", {"lane": lane})
            if kept:
                _publish_hidden(st, lane)
            return 200, {"ok": True, "lane": lane, **({"hidden_kept": len(kept)} if kept else {}),
                         "delivered_to": sent}

        if path == "/rows":
            fid = str(payload.get("id") or DEFAULT_FRAME)
            frame = st.lanes.get(lane, {}).get(fid)
            # A row append with no chart to append to is a mistake worth naming:
            # silently drawing nothing would look like a rendering bug.
            if not frame or frame.get("kind") != "vega":
                return 404, {"error": "no chart %r in lane %r" % (fid, lane),
                             "remedy": "send the spec first: "
                                       "command-bridge chart --id %s --spec <file>" % fid,
                             "charts": [k for k, f in st.lanes.get(lane, {}).items()
                                        if f.get("kind") == "vega"]}
            msg = {"id": fid, "lane": lane,
                   "insert": payload.get("insert") or [],
                   "remove_all": bool(payload.get("remove_all")),
                   "data_name": payload.get("data_name") or "table"}
            # The rows ARE kept, and this was a bug before it was a decision.
            # Not storing them looked like the pure choice — the spec is the
            # frame, rows are a delta — but a browser that connects later gets
            # the spec and no data, so every `shot` photographed an empty chart.
            # The cost this tier saves is on the WIRE, per update; replaying
            # accumulated rows to a new client does not give any of that back.
            with _lock:
                if msg["remove_all"]:
                    frame["rows"] = []
                frame.setdefault("rows", []).extend(msg["insert"])
                frame["data_name"] = msg["data_name"]
            keep_fresh(lane, fid, st)   # a chart still taking rows is in use, whatever its file's age
            st.store.touch()
            return 200, {"ok": True, "delivered_to": _publish(st, "rows", msg),
                         "id": fid, "lane": lane,
                         "inserted": len(msg["insert"])}

        if path in ("/point", "/look", "/zoom", "/cue"):
            return self._camera(path, payload, lane, st)

        # A say marking the showing its gate judged: bookkeeping, not a camera move, so from any lane.
        if path == "/judged":
            return 200, _mark_judged(lane, str(payload.get("id") or ""), st)

        if path == "/reveal":
            # A click in a frame on a link to a hidden one. The frame is on disk, so "no frame" would be
            # false (JJ: a click flies the camera there). Same-lane and moves nothing itself.
            fid = str(payload.get("id") or "")
            if not _is_frame(lane, fid, st):
                return 404, _no_frame(fid, lane, st)
            return 200, {"ok": True, "id": fid, "lane": lane}

        if path == "/switch":
            target = str(payload.get("to") or lane)
            return 200, {"ok": True, "live_lane": target,
                         "delivered_to": set_live(target, st.name)}

        if path == "/inspect":
            global _ask_n
            with _lock:
                _ask_n += 1
                ask = "q%d" % _ask_n
                st.asked[ask] = [threading.Event(), None]
            sent = _publish(st, "inspect", {"id": ask, "lane": lane,
                                            "selector": payload.get("selector", "")})
            if not sent:
                with _lock:
                    st.asked.pop(ask, None)
                return 409, {"error": "nobody is looking — no browser is connected",
                             "remedy": "hand him the url from `status`"}
            ev, _ = st.asked[ask]
            # A short wait: this is a localhost round trip through an already-open
            # stream. If it does not answer in a second the page is wedged, and
            # saying so beats hanging.
            ok = ev.wait(1.5)
            with _lock:
                answer = st.asked.pop(ask, [None, None])[1]
            if not ok or answer is None:
                # Delivered but unanswered: every page that got the question is asleep. A hidden tab,
                # a locked phone or a sleeping browser keeps its stream open and runs no script, so it
                # counts as "delivered" and can never answer (live, 2026-10-21: orb off, pages hidden).
                return 504, {"error": "the page did not answer in time",
                             "code": "page_silent", "asked": sent,
                             "selector": payload.get("selector", ""),
                             "remedy": "his page(s) got the question but none answered — a hidden "
                                       "tab or locked phone runs no script. Ask him to bring the "
                                       "page to the front, or `command-bridge shot --lane <you>` "
                                       "to see the canvas headless"}
            return 200, {"ok": True, "selector": payload.get("selector", ""),
                         **answer}

        if path == "/inspected":
            ask = str(payload.get("id") or "")
            with _lock:
                slot = st.asked.get(ask)
                if slot:
                    slot[1] = {k: v for k, v in payload.items() if k != "id"}
                    slot[0].set()
            return 200, {"ok": True}

        if path == "/placed":
            # The page telling us what it measured. Not fanned out — this is
            # inbound truth, and echoing it would be a loop.
            with _lock:
                now = time.time()
                st.geometry[lane] = payload.get("frames") or {}
                st.geometry_at[lane] = now
                st.viewport[lane] = payload.get("viewport") or {}
                # This page's own reading, kept apart from the other pages'. A page that names no view (a bare
                # /canvas tab, `shot`, spectate) is never his, so it keeps none.
                view = payload.get("view")
                if isinstance(view, str) and 1 <= len(view) <= 64:
                    st.readings.setdefault(lane, {})[view] = {
                        "frames": st.geometry[lane], "viewport": st.viewport[lane], "at": now}
                # PIN each frame where the page laid it (spec 022 FR6): from then on it is an `at`,
                # replayed to every page and written into the lane's index.json, so neither a
                # reconnect nor a restart re-packs the board. The page is the only placer (it alone
                # knows sizes), so its report is the truth — including the one case it moves a
                # pinned frame, an overlap with an older one that grew. Only a frame it actually
                # measured (non-zero size): a still-rendering card has not found its real spot yet.
                for fid, g in st.geometry[lane].items():
                    f = st.lanes.get(lane, {}).get(fid)
                    if (f is not None and isinstance(g, dict)
                            and (g.get("w") or 0) > 0 and (g.get("h") or 0) > 0):
                        f["at"] = [g.get("x", 0), g.get("y", 0)]
            # Geometry is persisted so a restored canvas keeps its layout rather
            # than re-packing into a different one. This fires often; the
            # debounce is what makes that free.
            st.store.touch()
            return 200, {"ok": True}

        if path == "/relayout":
            # THE ON-DEMAND RE-PACK (spec 022 FR6). The board is sticky — a new frame never moves
            # the others — so when JJ WANTS it tidied, this forgets every pinned position on the lane
            # and has the page pack it once more from scratch; the new positions are then pinned again.
            # A hidden frame is off the board: it keeps its recorded spot, and takes a free one if it returns.
            with _lock:
                for f in _rendered(st.lanes.get(lane, {})).values():
                    f.pop("at", None)
                st.geometry.pop(lane, None)
                st.geometry_at.pop(lane, None)
                st.readings.pop(lane, None)
                hidden = _hidden_count(st, lane)
            st.store.touch()
            return 200, {"ok": True, "lane": lane,
                         **({"hidden_untouched": hidden} if hidden else {}),
                         "delivered_to": _publish(st, "relayout", {
                             "lane": lane, **({"auto": str(payload["auto"])} if payload.get("auto") else {})})}

        if path == "/show":
            # THE AGENT OPENS OR CLOSES ITS OWN CANVAS (JJ: *"I would also like a way for
            # you to control when to open and close the canvas"*, for any agent with its own lane).
            # Dumb relay: the page decides, and only acts when the lane is the one he is on.
            want = str(payload.get("action") or "")
            if want not in ("open", "close"):
                return 400, {"error": "action must be open or close", "code": "invalid_input"}
            # NEVER ANOTHER AGENT'S TO MOVE (JJ: "I would like you to have control on when to
            # show or hide the canvas"; magnus: only the lane he is on, and in liaison mode only the lead).
            # What he has on screen belongs to the lane he is on, so from anywhere else this is refused out
            # loud. It used to answer `ok` and do nothing, which an agent reads as done.
            if st.liaisons and lane not in st.liaisons:
                return 409, {"error": "liaison mode: only a liaison opens or closes his canvas (%s)"
                                      % ", ".join(sorted(st.liaisons)),
                             "code": "liaison_mode", "liaisons": sorted(st.liaisons), "lane": lane,
                             "remedy": "brief your liaison; it decides what he sees"}
            if lane != st.live:
                remedy = ("command-bridge say --lane %s --show <frame> \"...\" — carry the frame on your say: "
                          "it opens his canvas on that frame when he comes back and the clip plays" % lane
                          if want == "open" else
                          "nothing to do: he is looking at %s's canvas, not yours. Once `canvas_view.lane` on your "
                          "next `say` or `watch` is %s, run command-bridge canvas close --lane %s"
                          % (st.live, lane, lane))
                return 409, {"error": "lane %r is not live — %r has the floor, so its canvas is his to see"
                                      % (lane, st.live),
                             "code": "off_lane", "live_lane": st.live, "lane": lane, "remedy": remedy}
            # `at`: a `say --show` sent before this close must not undo it, and his page compares on this clock.
            at = time.time()
            if want == "close":
                st.closed_at[lane] = at
            return 200, {"ok": True, "lane": lane, "action": want,
                         "delivered_to": _publish(st, "show", {"lane": lane, "action": want, "at": at})}

        if path == "/rendered":
            # A diagram frame's RENDER OUTCOME (JJ): the page reports whether a mermaid
            # frame drew or threw. Merged onto the FRAME — not into `_geometry`, which /placed replaces
            # wholesale — and fired regardless of the live lane, so `status` (and `set` through
            # `_await_legibility`) can tell the DRAWING agent its diagram failed even when JJ is on
            # another lane. Without this the agent saw a silent "ok" on a blank frame and gave up.
            fid = str(payload.get("id") or "")
            err = payload.get("error")
            with _lock:
                frame = st.lanes.get(lane, {}).get(fid)
                if frame is not None:
                    if err:
                        frame["render_error"] = str(err)
                    else:
                        frame.pop("render_error", None)
                    # The VERDICT, so `say` can tell "drew fine" from "never reported" (2026-10-15).
                    # `pending` = the page only PARSED it (its lane is hidden, so it is not drawn yet)
                    # — and mermaid.parse passes sources mermaid.render then rejects, so it is not ok.
                    # A rewrite replaces the frame dict in /frame, which resets this to unreported.
                    frame["render"] = ("error" if err else
                                       "pending" if payload.get("pending") else "ok")
                    # An animation's names (2026-11-20): what it declared it can light (None: no API) and its
                    # beats, so a point into it can say what it lit or why not (`_anim_inside`).
                    if "highlights" in payload:
                        h = payload.get("highlights")
                        frame["highlights"] = None if h is None else _short_names(h)
                        frame["beats"] = _short_names(payload.get("beats"), cap=256)
            return 200, {"ok": True}

        return 404, {"error": "not found"}

    def _camera(self, path: str, payload: dict, lane: str,
                st: CanvasState | None = None) -> tuple[int, dict]:
        """`point` / `look` / `zoom` — refused from a lane that is not live.

        This is the rule the whole lanes design exists for: an agent cannot
        take the camera from the agent that has it. The refusal names the live
        lane so the caller knows to just SAY what it has instead of retrying —
        an off-lane `say` is held for that lane and raises a hand with a count,
        which is the signal that brings him back (there is no `raise` command).
        """
        st = st or state()
        # LIAISON MODE (spec 037): the camera is the liaison's alone. Any other lane's camera move is
        # refused, live or not, held or not.
        if st.liaisons and lane not in st.liaisons:
            return 409, {"error": "liaison mode: only a liaison moves the camera (%s)" % ", ".join(sorted(st.liaisons)),
                         "code": "liaison_mode", "liaisons": sorted(st.liaisons), "lane": lane,
                         "remedy": "write your frame and brief your liaison; the liaison points at it"}
        # 🔴 ARMING is the one camera-adjacent thing a BACKGROUND lane may do,
        # and refusing it defeats the whole feature: an armed cue exists
        # precisely because the lane is not live yet. Nothing moves now — the
        # schedule is stored and only runs if and when he switches here, which
        # is still his decision. Everything else stays refused.
        if lane != st.live and not (path == "/cue" and payload.get("arm")):
            # 🔴 A `look` from a background lane is HELD, not refused (spec 017). It is the one camera
            # move that is meaningful WITHOUT a clip — pre-positioning — and the verb JJ hit. `point`
            # and `cue` are speech-synced and ride their clip's schedule, so they replay when that
            # held clip replays and need no separate hold; `zoom` is a live-only attention nudge.
            # Everything but `look` therefore stays refused off-lane (TC1/KD2).
            if path == "/look":
                return self._hold_look(payload, lane, st)
            return 409, _off_lane_refusal(path, payload, lane, st)

        if path == "/look":
            msg = {"id": payload.get("id") or "", "all": bool(payload.get("all")),
                   "lane": lane}
            # `clip`: `say --show`'s look, ahead of a say that can still be refused. It only validates. The
            # camera moves once the say is accepted (`look_for_clip`): a refused say changes nothing on his
            # board (the verifier, on main: the frame he was ruling on went from 100% in view to 0%, with
            # nothing said, while he was mid-sentence).
            clip = bool(payload.get("clip"))
            if msg["id"] and not _is_frame(lane, msg["id"], st, revive=not clip):
                return 404, _no_frame(msg["id"], lane, st)
            if clip:
                return 200, {"ok": True, "rides_clip": True, **msg,
                             **({"deferred": "hidden: comes back when the say is accepted"}
                                if _is_hidden(lane, msg["id"], st) else {})}
            if msg["id"]:
                _mark_shown(lane, msg["id"], st, new_showing=True)
                _owed_shown(st, lane, str(msg["id"]))
            return 200, {"ok": True, "delivered_to": _publish_look(st, "look", msg), **msg}

        if path == "/point":
            msg = {"selector": payload.get("selector", ""),
                   "zoom": bool(payload.get("zoom")),
                   "look": bool(payload.get("look")), "lane": lane}
            # A point at a frame whose file is there but not rendered yet renders it first; a point at
            # something that cannot be there is refused — an "ok" for a look at nothing left him on an
            # old frame while the agent talked about a new one (JJ).
            if msg["selector"]:
                missing = _no_target(str(msg["selector"]), lane, st)
                if missing:
                    return 404, missing
            # PERSIST so the highlight survives a switch-away-and-back and a reconnect (see
            # `_point`). An empty selector is the CLEAR, so it removes the stored point rather than
            # storing a highlight of nothing. Only the HIGHLIGHT is kept: replaying `--look` on a
            # reconnect, a reload or a switch-back re-ran a camera move he may have panned away from
            # since, and only a fresh `point --look` moves the camera (JJ).
            if msg["selector"]:
                st.point[lane] = {**msg, "zoom": False, "look": False}
            else:
                st.point.pop(lane, None)
            moves = msg["selector"] and (msg["zoom"] or msg["look"])
            out = {"ok": True, "delivered_to": (_publish_look if moves else _publish)(st, "point", msg), **msg}
            inside = _anim_inside(str(msg["selector"] or ""), lane, st)
            if inside:
                out["inside"] = inside
                _stamp_inside(st, lane, msg["selector"], inside)
            # A highlight the viewer cannot see is a reference with no referent.
            target = str(msg["selector"] or "").lstrip("#.")
            # a no-op unless the selector names a frame on this lane; a camera move to it is a new showing
            _mark_shown(lane, target, st, new_showing=bool(msg["look"] or msg["zoom"]))
            if msg["look"] or msg["zoom"]:
                _owed_shown(st, lane, target.split(":", 1)[0])   # a camera move; a no-op unless it names a frame
            vp = st.viewport.get(lane) or {}
            if target and target in (vp.get("offscreen") or []) \
                    and not (msg["zoom"] or msg["look"]):
                # spec 022 retired `look`; `point --look` is the camera move an agent still has.
                out["warning"] = ("frame %r is off screen — re-run `point %s --look` to bring "
                                  "the camera there, or he will not see it" % (target, target))
            return 200, out

        if path == "/cue":
            return self._cue(payload, lane, st)

        msg = {"selector": payload.get("selector", ""), "scale": payload.get("scale"),
               "lane": lane}
        return 200, {"ok": True, "delivered_to": _publish(st, "zoom", msg), **msg}

    def _hold_look(self, payload: dict, lane: str,
                   st: CanvasState | None = None) -> tuple[int, dict]:
        """Hold an off-lane `look` (spec 017 FR1) instead of refusing it, and record the target so
        `set_live` can replay it the moment this lane goes live — before the lane's held clips.

        Validated exactly as the live `/look` is: an `id` naming a frame that is not on THIS lane
        (the caller's own canvas) is a typo worth catching, so it 404s rather than holding a camera
        move at nothing. An empty `id` (and no `--all`) is the deliberate 'frame the whole canvas'
        look, held as-is. Storing overwrites any earlier held `look` on this lane, which IS the
        collapse rule (FR4): the camera has one position, so two consecutive holds with nothing
        spoken between them keep only the last.

        `clip: true` is `say --show`'s look: the frame rides THAT clip's header, and his page opens
        the canvas on it when the clip plays (JJ: *"You didn't focus the frame, so I
        didn't understand what you were saying"*). So it is only validated: an accepted say marks it
        shown, and it is NOT held for the lane: a lane slot fires once on the switch and is
        overwritten by the next look, so two held clips about two frames played over one of them,
        and a say refused after its look left a camera move behind with nothing to say about it."""
        st = st or state()
        fid = str(payload.get("id") or "")
        clip = bool(payload.get("clip"))
        if fid and not _is_frame(lane, fid, st, revive=not clip):
            return 404, _no_frame(fid, lane, st)
        msg = {"id": fid, "all": bool(payload.get("all")), "lane": lane}
        if fid and not clip:
            _mark_shown(lane, fid, st, new_showing=True)
        if clip and fid:
            return 200, {"held": True, "id": fid, "all": False, "lane": lane,
                         "live_lane": st.live, "reason": "off_lane", "rides_clip": True,
                         **({"deferred": "hidden: comes back when the say is accepted"}
                            if _is_hidden(lane, fid, st) else {})}
        with _lock:
            st.look_held[lane] = msg
            live = st.live
        return 200, {"held": True, "id": fid or None, "all": msg["all"], "lane": lane,
                     "live_lane": live, "reason": "off_lane",
                     "next": "HELD — it focuses your frame when he switches to your lane, "
                             "before your held clip."}

    def _cue(self, payload: dict, lane: str, st: CanvasState | None = None) -> tuple[int, dict]:
        """One clip's worth of highlights, sent as ONE event.

        The schedule runs in the page, not here: N separately-timed messages
        would put the network jitter inside the sentence, and a CLI that slept
        for the length of its own clip could not listen while it spoke.
        """
        st = st or state()
        if payload.get("cancel"):
            with _lock:
                st.armed.pop(lane, None)
            msg = {"cancel": True, "lane": lane}
            return 200, {"ok": True, "cancelled": True, "lane": lane,
                         "delivered_to": _publish(st, "cue", msg)}
        if closed_since(lane, payload.get("said_at"), st):
            return 200, {"ok": True, "closed_since": True, "lane": lane, "delivered_to": 0}

        text = str(payload.get("text") or "")
        if not text:
            return 400, {"error": "cue needs --text (or --cancel)",
                         "remedy": "command-bridge cue --text 'the box [point:a] on the left'"}

        plan = cue_schedule(text, payload.get("words"), payload.get("seconds"))
        msg = {"marks": plan["marks"], "timing": plan["timing"], "lane": lane}
        if payload.get("clip"):
            msg["clip"] = str(payload["clip"])   # the page starts the marks when this clip starts playing
        _keep_cue_fresh(msg, lane, st)

        # ARMED: the schedule is set but the clock does not start until this lane
        # goes live. That is the held-clip case — a background agent's clip plays
        # BY ITSELF the moment he switches, and the agent gets no event at that
        # instant, so the timers have to already be in the page.
        if payload.get("arm"):
            msg["arm"] = True
            msg["lead_ms"] = int(float(payload.get("lead") or 0) * 1000)
            # An armed cue may bring the camera with it. Without this the first
            # highlight can land on a frame that is not in view — a reference
            # with no referent — and the agent cannot fix it, because it is not
            # live at the moment the schedule starts.
            if payload.get("look"):
                msg["look"] = str(payload["look"])
                _is_frame(lane, msg["look"], st)   # a file not rendered yet is rendered before the cue
            with _lock:
                st.armed[lane] = msg
            out = {"ok": True, "armed": True, "lane": lane,
                   "delivered_to": _publish(st, "cue", msg), **plan,
                   "lead_ms": msg["lead_ms"],
                   "note": "fires when lane %r goes live, after lead_ms" % lane}
            return 200, out

        out = {"ok": True, "delivered_to": _publish(st, "cue", msg), **plan, "lane": lane}

        # Same referent check `point` makes, once per mark. The server only knows
        # about FRAMES — a selector naming something inside one is resolved in the
        # page and skipped there if it misses, exactly as a plain `point` does.
        frames = st.lanes.get(lane, {})
        vp = st.viewport.get(lane) or {}
        offscreen = set(vp.get("offscreen") or [])
        warnings = []
        for mk in plan["marks"]:
            sel = str(mk.get("selector") or "").lstrip("#.")
            if not sel:
                warnings.append("a mark has an empty selector and will do nothing")
            elif sel in offscreen:
                warnings.append("frame %r is off screen — he will not see that mark"
                                % sel)
            elif sel in frames:
                mk["frame"] = True
            inside = _anim_inside(str(mk.get("selector") or ""), lane, st)
            if inside:
                mk["inside"] = inside
        if warnings:
            out["warnings"] = warnings
        return 200, out


# ---- module-level access to the operations, for an aiohttp host ------------
# `apply` / `_camera` / `_cue` / `_batch` touch only the module state and
# `publish()` — never the request socket — and return `(code, body)` rather than
# writing HTTP. So a Handler instance built WITHOUT its socket-bound __init__ can
# run them, which is what lets command-bridge's aiohttp server reuse the exact
# frame-op logic instead of keeping a second copy that would drift.
_ops = Handler.__new__(Handler)


def apply(path: str, payload: dict, session: str | None = None) -> tuple[int, dict]:
    """One canvas operation by route (`/frame`, `/point`, `/switch`, …) on one session's canvas
    (absent = the default). Pure w.r.t. HTTP: mutates that canvas, fans an SSE event to the browsers
    showing it, and returns `(status, body)`."""
    return _ops.apply(path, payload, state(session))


def run_batch(payload: dict, session: str | None = None) -> list[dict]:
    """Many operations in order; one failure returns its error in place and the rest still run."""
    return _ops._batch(payload, state(session))


def serve(port: int = DEFAULT_PORT, verbose: bool = False,
          fresh: bool = False, follow: bool = True,
          session: str | None = None) -> None:
    """Run until interrupted. Binds loopback only — nothing else can reach it.

    The STANDALONE canvas holds one session, kept in the default slot so its routes need no
    `session` parameter."""
    global _follower
    session = session or default_session()
    st = state()
    st.session = session  # spec 015: the log a human draw surfaces its canvas turn into (AC4)
    # spec 022: the lane folders under sessions/<session>.canvas/, watched. `--fresh` starts empty
    # WITHOUT destroying what is on disk — "not today's canvas", not "throw the canvas away".
    restored = start_folder(session, fresh=fresh, st=st)

    # Soft: if there is no voice tunnel, this finds nothing, says so in
    # `status`, and never mentions it again.
    _follower = Follower(session=session, enabled=follow)
    _follower.start(set_live, live_lane)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.verbose = verbose  # type: ignore[attr-defined]
    url = "http://127.0.0.1:%d/" % port
    # The state file is how the client finds a server on a non-default port,
    # so the agent never has to remember which one it started.
    STATE_FILE.write_text(json.dumps({"port": port, "url": url, "started": time.time()}))
    print(json.dumps({"serving": url, "port": port, "page_version": PAGE_VERSION,
                      "canvas_dir": str(st.store.root),
                      "restored_frames": restored,
                      "restored_lanes": sorted(st.lanes)}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STATE_FILE.unlink(missing_ok=True)
