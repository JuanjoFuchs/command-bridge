"""Mount the canvas onto command-bridge's aiohttp server: the SSE stream, the frame-op routes, and
the canvas page. The operation logic and state live in `canvas.server` (apply / run_batch / publish
/ the module globals); this file is only the aiohttp shell around them, so there is no second copy
of the frame rules to drift.

Two things worth knowing:

- **One multiplexed SSE stream** (spec 003 NFR3). Every browser shares `/events`; a push fans out to
  all of them. It is one stream, not one per lane, because a browser caps concurrent connections per
  origin and the voice WebSocket already spends one.
- **Any thread can publish; no thread waits.** The canvas fans events out by `put` from any thread
  (a `switch`, the follower, a CLI op run on the executor). Each SSE stream's subscriber hands the
  item to its own `asyncio.Queue` on the loop (`_LoopQueue`), so an open stream holds no thread.

Only ADDED to the app — the voice routes (WS, turn log, /status, /say …) are untouched, so the voice
contract holds by construction (spec 003 NFR1).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time

from aiohttp import web

from .. import config, timing
from . import server as canvas


def _sse(event: str, payload: dict) -> bytes:
    return ("event: %s\ndata: %s\n\n" % (event, json.dumps(payload))).encode()


def _st(request: web.Request) -> canvas.CanvasState:
    """WHICH SESSION'S CANVAS a request is about (spec 059): its `session` query parameter, absent =
    the default session — never the one the page happens to show. Every canvas route resolves it
    here, so there is one rule. A name that is not a session name is a 400 with its remedy, never a
    folder: the name becomes `sessions/<name>.canvas/`."""
    # A READ NEVER MAKES A SESSION. An op may still start one, as drawing in it always has.
    session = request.query.get("session")
    try:
        if request.method in ("GET", "HEAD") and not canvas.exists(session):
            raise web.HTTPNotFound(
                text=json.dumps({"error": "no such session: %r" % str(session), "code": "unknown_session",
                                 "remedy": "draw a frame in it first, or omit ?session= for the default "
                                           "session"}),
                content_type="application/json")
        return canvas.state(session)
    except canvas.InvalidSession as exc:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "not a session name: %r" % str(exc), "code": "invalid_session",
                             "remedy": "a session name is lowercase letters, digits and dashes, "
                                       "e.g. ?session=tinkerers; omit it for the default session"}),
            content_type="application/json") from None


# THE TWO PAGE DOCUMENTS' SIGNATURES (spec 023). `web/shell.html` is the top-level AUDIO SHELL — it
# holds the AudioContext, the microphone and the voice socket — and `web/index.html` is the UI frame
# inside it, which in turn holds the canvas iframe. A UI edit reloads only the UI frame, live; a
# shell edit is the one change that still needs a full, deferred reload (FR6).
#
# Each page is SERVED stamped with the signature of the file it came from (`stamp_page`), and a
# `reload` event carries the signatures now on disk, so the open page compares the two and decides
# for itself. That is what closes the old gap where a server restart re-baselined the server's own
# record and a pushed reload then reported `canvas` to a tab still running the old page.
#
# `_sigs` is only what `reload` REPORTS back to the CLI (which file moved since the last reload);
# the page never depends on it. Seeded in `setup()`.
SHELL_PAGE = "shell.html"
UI_PAGE = "index.html"
SIG_PLACEHOLDER = "__CB_PAGE_SIG__"
_sigs: dict[str, str | None] = {}


def _web_path(name: str) -> str:
    """Kept in this module (not imported from server.WEB_DIR) so the canvas shell has no load-time
    dependency on the voice server; the directory is the same `command_bridge/web/`."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", name)


def _sig(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


_SIG_BY_STAT: dict[str, tuple[tuple, str]] = {}


def page_signature(name: str) -> str | None:
    """A short SHA-256 of one page document on disk, or None if it
    cannot be read. Hashed again only when the file changed (its size or modification time): every /status asked for
    it, and hashing the whole page each time was a fifth of the status snapshot's samples (py-spy, idle server)."""
    path = _web_path(name)
    try:
        st = os.stat(path)
        key = (st.st_ino, st.st_size, st.st_mtime_ns)
        hit = _SIG_BY_STAT.get(path)
        if hit is not None and hit[0] == key:
            return hit[1]
        with open(path, "rb") as f:
            sig = _sig(f.read())
    except OSError:
        return None
    _SIG_BY_STAT[path] = (key, sig)
    return sig


def stamp_page(name: str) -> tuple[str, str | None] | None:
    """The page's text with its own signature written in where `SIG_PLACEHOLDER` stands, or None if
    the file cannot be read. Hashing the bytes that are served is what makes the stamp true."""
    try:
        with open(_web_path(name), "rb") as f:
            raw = f.read()
    except OSError:
        return None
    sig = _sig(raw)
    return raw.decode("utf-8").replace(SIG_PLACEHOLDER, sig), sig


def _reload_target(prev: dict[str, str | None], cur: dict[str, str | None]) -> str:
    """What a pushed reload will do, for the CLI's report: `page` (a full, deferred reload) when the
    SHELL changed since the last reload, `ui` (the UI frame reloads live) when the UI changed, else
    `canvas` (only the canvas iframe reloads).

    Biased away from `page` on any uncertainty — a first-ever hash or an unreadable file. `page` is
    the expensive verdict: it waits for the orb to go off, so it is reported only on evidence."""
    def moved(name: str) -> bool:
        a, b = prev.get(name), cur.get(name)
        return a is not None and b is not None and a != b
    if moved(SHELL_PAGE):
        return "page"
    if moved(UI_PAGE):
        return "ui"
    return "canvas"


_END = object()
"""What `_LoopQueue.end` puts: the stream returns when it reads it."""


class _StreamEnded(Exception):
    """Raised inside `handle_events` when it reads `_END`, from the replay or the live loop alike."""


def end_streams() -> int:
    """END EVERY OPEN CANVAS STREAM, on every session (a graceful shutdown; mizar, vela). His page holds
    `/events` open, and aiohttp's graceful shutdown waits out its whole `shutdown_timeout` (60 s under `run_app`)
    on a handler still running, so with his page open a POSIX stop hung a minute even with the voice sockets
    closed. Each stream reads the end and returns. Returns how many were told."""
    with canvas._states_lock:
        states = list(canvas._states.values())
    n = 0
    for st in states:
        with canvas._lock:
            # the live ones: a queue marked dead belongs to a stream already in its `finally` (and `put` drops on it)
            subs = list(canvas._live_subscribers(st))
        for q in subs:
            if isinstance(q, _LoopQueue):
                q.end()
                n += 1
    return n


class _LoopQueue:
    """An SSE stream's subscriber: the canvas `put`s to it from any thread, the stream `await`s it on
    the loop. It replaced a `queue.Queue` read with `run_in_executor(q.get)`, which parked one worker
    of the loop's default executor per open stream FOR ITS WHOLE LIFE — with his pages, panes and
    not-yet-reaped stale streams that pool was full, and everything else that needs it (an `inspect`
    and the page's `/inspected` answer, the fleet activity) queued behind them: every inspect 504'd
    live on 2026-10-21. Waiting on the loop costs no thread at all."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._q: asyncio.Queue = asyncio.Queue()
        # Set when the stream ends; the publisher drops a dead queue under the lock it already holds
        # (canvas._live_subscribers). One attribute write, so the end needs no lock (see handle_events).
        self.dead = False

    def put(self, item, block: bool = True, timeout: float | None = None) -> None:
        if self.dead:
            return
        try:
            self._loop.call_soon_threadsafe(self._q.put_nowait, item)
        except RuntimeError:          # the loop is closing: this stream is going away anyway
            pass

    def end(self) -> None:
        """Tell the stream to finish (a shutdown): it returns at its next read, never at a keep-alive."""
        self.put(_END)

    async def get(self, timeout: float):
        return await asyncio.wait_for(self._q.get(), timeout)

    def get_nowait(self):
        """The next event already waiting, or None."""
        try:
            return self._q.get_nowait()
        except asyncio.QueueEmpty:
            return None


class _ReplayGate:
    """LIVE EVENTS DON'T WAIT FOR THE WHOLE REPLAY (2026-11-10). A page connecting is replayed every frame first,
    1.32 MB for 149 frames that day, and a look published meanwhile used to go out after all of it: seconds over
    the phone tunnel, so a `say --show` on a reconnect landed after the first word. Now what is waiting goes out
    between replayed frames, in the order it was published, and an event waits only while it needs a frame not
    sent yet:
    - a `look` at a frame waits for that frame; a `point`, `cue`, `zoom`, `rows`, `relayout` or `inspect` on a lane
      waits for that lane's replay (a selector can't be resolved to one frame here);
    - a live `frame`, `remove` or `clear` goes out at once, and the backlog copy it supersedes is never sent, so an
      edit made mid-replay is not overwritten by its older copy arriving after it.
    The first waiting event holds everything behind it, so live events keep their own order."""

    LANE_SCOPED = {"point", "cue", "zoom", "rows", "relayout", "inspect"}

    def __init__(self, backlog: list[tuple[str, dict]]) -> None:
        self.pending: set[tuple[str, str]] = {(lane, str(f.get("id"))) for lane, f in backlog}
        self.skip: set[tuple[str, str]] = set()
        self.held: list[tuple[str, dict]] = []

    def _lane_pending(self, lane) -> bool:
        return any(lane_ == lane for lane_, _ in self.pending)

    def ready(self, event: str, payload: dict) -> bool:
        lane = payload.get("lane")
        if event == "look" and payload.get("id") is not None and lane is not None:
            return (lane, str(payload["id"])) not in self.pending
        if event in self.LANE_SCOPED and lane is not None:
            return not self._lane_pending(lane)
        return True

    def sent_live(self, event: str, payload: dict) -> None:
        """A live event went out: what it supersedes in the backlog is not sent."""
        lane = payload.get("lane")
        if event in ("frame", "remove") and lane is not None and payload.get("id") is not None:
            key = (lane, str(payload["id"]))
            if key in self.pending:
                self.pending.discard(key)
                self.skip.add(key)
        elif event == "clear" and lane is not None:
            for key in [k for k in self.pending if k[0] == lane]:
                self.pending.discard(key)
                self.skip.add(key)

    def sent_backlog(self, key: tuple[str, str]) -> None:
        self.pending.discard(key)


KEEPALIVE_S = 15.0
"""How long a quiet stream waits before a keep-alive comment. A write is also how a stream to a page that
died without a word (a crash) is found to be closed. A phone out of signal behind a relay that still
acknowledges may not be found this way at all; PAGE_VIEW_STALE_S is the backstop."""

EVENTS_CLOSED = "canvas_events_closed"
"""The app key for `fn(request, view, load)`, called when a stream that named its page's view ends. The
voice server sets it, so the view report that page made stops counting as what he sees (2026-11-10).

Called only when the LAST open stream for that view and load ends: EventSource reconnects with the same
view and load, and the new stream can be up before the old one is found closed at its next keep-alive
write, so the old end must not end a page that is still there (mizar, 2026-11-10)."""
PAGES_SHOWING = "canvas_pages_showing"
"""The app key for `fn(request, lane) -> [view id]`: the pages that show `lane` on an open canvas now, from the
voice server's page view reports. `/canvas/status` judges each frame by those pages' own readings, the strictest
(canvas/server.py strictest_reading), so the say gate does not turn on which screen reported last. Unset (the
standalone canvas server, a test), it judges by the last open canvas's reading as before."""
_view_streams: dict[tuple[str, str, str], int] = {}   # (resolved session, view, load) -> open streams; loop thread only
STREAM_RECONNECT_WHY = {"dropped", "stalled"}
"""Why a canvas page reopened its stream (page.py `stream()`): it ended or was refused, or went silent past the stall
bound. The only names `canvas_stream_open` stamps; the route is open."""


def _key_secret(request: web.Request) -> str | None:
    """What this server keys a live frame with (live.frame_key): ITS token, read from the app that took the request, so
    two servers in one process never share one. None on the standalone canvas server, which has no token."""
    st = request.app.get("state") if hasattr(request, "app") else None
    return getattr(st, "token", None) or None


async def handle_events(request: web.Request) -> web.StreamResponse:
    """The canvas SSE stream. Replays version -> sync -> armed cues -> backlog frames, then streams
    live events until the browser goes away. A UI page names its view and load (`?view=&load=`) so
    that when its stream ends, its report of what he sees ends with it."""
    resp = web.StreamResponse(status=200, headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-store",
        "Connection": "keep-alive",
    })
    st = _st(request)
    await resp.prepare(request)
    # A LIVE FRAME GOES OUT WITH ITS KEY, for this server's token and this stream's session (live.keyed_frame).
    from .. import live as _live
    secret = _key_secret(request)

    def keyed(event: str, payload: dict) -> dict:
        return _live.keyed_frame(payload, secret, st.name) if event == "frame" else payload

    canvas.sweep_expired(st, why="connect")   # up to the moment, so this page is never sent a frame it would drop next
    q = _LoopQueue(asyncio.get_running_loop())
    # WHO THIS STREAM IS, so a page that takes camera moves and never answers them can be named (canvas.silent_streams)
    # (read defensively: naming a stream must never stop it from opening)
    canvas.tag_stream(q, request.query.get("view"), getattr(request, "remote", None),
                      (getattr(request, "headers", None) or {}).get("User-Agent") or "")
    with canvas._lock:
        st.subscribers.append(q)  # type: ignore[arg-type]  # duck-typed: `put` is all a subscriber needs
        backlog, lane_ids, hidden = canvas._replay(st)
        live, hands = st.live, dict(st.hands)
        armed = list(st.armed.values())
        point = dict(st.point.get(live) or {})
        files = canvas._file_versions(st)

    # A PAGE RECONNECTING ITS STREAM SAYS SO, AND WHY (G3, vela): nothing in the log showed
    # that his phone's canvas stream had died in the background and was catching up when a look arrived. The page
    # names `reconnect` (dropped | stalled) and how long it was down; a first connect names nothing and stamps nothing.
    why = request.query.get("reconnect")
    opened = time.monotonic()
    if why in STREAM_RECONNECT_WHY:
        try:
            down = _bounded(int(request.query.get("down_ms", "")), 8.64e7)
        except ValueError:
            down = None
        timing.stamp(st.name, "canvas_stream_open", reconnect=why, down_ms=down, frames=len(backlog),
                     live=live, peer=request.remote)
    view, load = request.query.get("view"), request.query.get("load")
    # The RESOLVED session, never the raw query: one page asks with no session and then with
    # `session=<default>`, and counted apart the first one ending marked a live view gone (mizar, 2026-11-10).
    key = (st.name, view, load) if view and load else None
    if key is not None:
        _view_streams[key] = _view_streams.get(key, 0) + 1
    try:
        # Version first, so a tab on an older build reloads itself (no refresh ever). Then `sync`,
        # the server's truth about what exists, BEFORE replaying it — a page that survived a restart
        # may be holding cards this process never heard of.
        await resp.write(_sse("version", {"version": canvas.PAGE_VERSION}))
        # `now`: the server's clock, which a replayed look's `at` is on (see `canvas.last_look`).
        await resp.write(_sse("sync", {"live": live, "lanes": lane_ids, "hands": hands, "now": time.time(),
                                       **({"hidden": hidden} if hidden else {})}))
        # The first stream since the serve started to get its `sync`, on the loop-lag clock (looplag.py): the shot
        # first-sync card, measured over 11 s after a start. Through the server's sink, so it lands in the
        # same log as the loop's lag whichever session this page asked for.
        from .. import looplag
        looplag.first_sync()
        for a in armed:
            await resp.write(_sse("cue", a))
        for f in files:            # before the frames: the page keeps them and applies each as its frame lands
            await resp.write(_sse("file", f))
        gate = _ReplayGate(backlog)

        async def pump() -> None:
            """Write what is waiting and may go now, oldest first; stop at the first that must still wait."""
            while True:
                item = q.get_nowait()
                if item is None:
                    break
                if item is _END:
                    raise _StreamEnded
                gate.held.append(item)
            while gate.held and gate.ready(*gate.held[0]):
                event, payload = gate.held.pop(0)
                await resp.write(_sse(event, keyed(event, payload)))
                gate.sent_live(event, payload)

        for lane, frame in backlog:
            fkey = (lane, str(frame.get("id")))   # not `key`: that one is this stream's view count
            if fkey in gate.skip:
                continue                       # a live edit or removal already said what this frame is now
            await resp.write(_sse("frame", keyed("frame", {**frame, "lane": lane})))
            if frame.get("rows"):
                await resp.write(_sse("rows", {"id": frame["id"], "lane": lane,
                                               "insert": frame["rows"], "remove_all": True,
                                               "data_name": frame.get("data_name", "table")}))
            gate.sent_backlog(fkey)
            await asyncio.sleep(0)             # let what was published meanwhile reach the queue
            await pump()
        # The live lane's static point, AFTER its frames so the referent it names already exists
        # (2026-09-07). A highlight set before this page connected — or before it reconnected — is
        # otherwise lost, which is half of why "the pointing didn't work".
        if point.get("selector"):
            await resp.write(_sse("point", point))
        # ...and its last camera move, last of all (JJ, twice: a look sent while his phone slept went to a
        # stream that had died). Marked `replay`: the page runs it only if it is newer than what it last landed or
        # his own hand since, so a reconnect never undoes his pan.
        look = canvas.last_look(st, live)
        if look:
            await resp.write(_sse(*look))
        await pump()                            # the replay is done: nothing waits on a frame any more
        if why in STREAM_RECONNECT_WHY:
            # How long the catch-up took on this socket, which is how long a look sent meanwhile could wait (G3).
            timing.stamp(st.name, "canvas_stream_caught_up", reconnect=why, frames=len(backlog),
                         ms=round((time.monotonic() - opened) * 1000), peer=request.remote)
        while True:
            try:
                item = await q.get(KEEPALIVE_S)
            except asyncio.TimeoutError:
                # A comment line keeps proxies and the browser from deciding the connection died.
                await resp.write(b": keep-alive\n\n")
                continue
            if item is _END:
                break
            event, payload = item
            await resp.write(_sse(event, keyed(event, payload)))
    except (ConnectionResetError, ConnectionError, asyncio.CancelledError, _StreamEnded):
        pass
    finally:
        # THE END NEVER TAKES `canvas._lock` (procyon, 2026-11-20; vela 18:31). This `finally` also runs when the
        # garbage collector closes a handler whose loop went away without cancelling it, on whatever thread
        # collects it, and that thread can be inside `canvas.apply` holding the lock: the full suite hung so, one
        # run in two, a thread waiting on itself. So the queue is only marked dead, and the publisher drops it.
        q.dead = True
        if key is not None:
            left = _view_streams.get(key, 1) - 1
            if left > 0:
                _view_streams[key] = left
            else:
                _view_streams.pop(key, None)
                closed = request.app.get(EVENTS_CLOSED)
                if closed is not None:
                    try:
                        closed(request, key[1], key[2])
                    except Exception:  # noqa: BLE001 — a stream's end must never raise out of the handler
                        pass
    return resp


async def _apply(request: web.Request, path: str) -> web.Response:
    st = _st(request)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400, not a crash
        return web.json_response({"error": "bad json"}, status=400)
    if path == "/batch":
        # Off the loop too (mizar, vela 2026-11-18 13:58): a batch writes frames, and a write waits out a held file
        # for up to 0.84 s (folder.replace), which on the loop thread stalled every request and socket that long.
        results = await asyncio.get_running_loop().run_in_executor(None, canvas.run_batch, payload, st.name)
        return web.json_response({"results": results, "session": st.name})
    # OFF the event loop: `/inspect` waits for the page to POST `/inspected` back to THIS server, and a
    # wait on the loop thread blocks the very request it is waiting for — every inspect timed out
    # (live, 2026-10-21). The ops are thread-safe under `canvas._lock`, as the threaded canvas server is.
    code, body = await asyncio.get_running_loop().run_in_executor(
        None, canvas.apply, path, payload, st.name)
    # Every result says which session it acted on (spec 059 FR10): a lane is an agent, a session is a
    # conversation, and an agent that drew into the wrong one must be able to see that it did.
    return web.json_response({**body, "session": st.name}, status=code)


async def handle_canvas_op(request: web.Request) -> web.Response:
    """`POST /canvas/<op>` — the CLI-driven frame ops (frame, point, look, zoom, cue, raise, switch,
    remove, clear, rows, inspect, batch). Prefixed so `/cue` does not collide with the voice `/cue`."""
    return await _apply(request, "/" + request.match_info["op"])


async def handle_switch(request: web.Request) -> web.Response:
    return await _apply(request, "/switch")


async def handle_placed(request: web.Request) -> web.Response:
    return await _apply(request, "/placed")


async def handle_inspected(request: web.Request) -> web.Response:
    return await _apply(request, "/inspected")


async def handle_page_trouble(request: web.Request) -> web.Response:
    """`POST /canvas/page-trouble {what, missing?}`: a canvas page tells the timing log it could not load a
    library or its own script died. On 2026-11-06 nothing recorded the failure that left his canvas empty, so it
    could only be inferred from a Tailscale event and a heartbeat's phase. Only known names are stamped: this
    route is open like `/placed`, and the log must not take arbitrary text from it."""
    st = _st(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400, not a crash
        return web.json_response({"error": "bad json"}, status=400)
    what = body.get("what") if isinstance(body, dict) else None
    if what not in {"libs_missing", "libs_recovered", "script_died", "gave_up", "handler_threw"}:
        return web.json_response({"error": "unknown what", "code": "bad_request"}, status=400)
    missing = body.get("missing")
    named = [m for m in missing if isinstance(m, str)] if isinstance(missing, list) else []
    known = {"mermaid", "hljs", "marked", "vega", "vegaLite", "vegaEmbed"}
    timing.stamp(st.name, "canvas_page_trouble", what=what, peer=request.remote, missing=sorted(known.intersection(named)))
    return web.json_response({"ok": True})


LOOK_REPORTS_PER_WINDOW = 30
LOOK_REPORT_WINDOW_S = 10.0
"""At most 30 look outcomes per 10 s are stamped; past it the route answers 429 and stamps nothing, so
nothing that can reach it grows the timing log (mizar, 2026-11-14). A page reports one per camera move,
and an agent sends a few a minute; 30 in 10 s is far past any real burst."""
_look_reports: list[float] = []

LOOK_KINDS = {"point", "look", "clip", "link", "shown"}
# `waiting`: its frame isn't drawn yet, so `framed` or `expired` follows; `replay_skipped`: a reconnect's catch-up
# the page had already landed, or his hand has moved since. Both say the page got it (`canvas.not_landed`).
# `hand`: his own gesture ended a waiting look (`gesture`: one of LOOK_GESTURES), told apart from `superseded` by a
# newer camera move (vela, the phone miss).
# `following`: its card was on the page with no size yet, so nothing was framed; `framed` follows when it gets one
# (mizar's N1, vela), or how the hold ended.
# `landed`: after `framed`, where the camera stopped: `in_view` (the view's centre on the target, or all of it on screen)
# and `seen` (its share on screen). A `framed` look that lands out of view is the miss `framed` alone read as a success
# (page.py `checkLanded`; vela).
LOOK_OUTCOMES = {"framed", "parked_hidden", "superseded", "expired", "other_lane", "waiting", "replay_skipped", "hand",
                 "following", "landed"}
LOOK_GESTURES = {"wheel", "pinch", "touch", "edit"}   # (edit: opening his editor on a frame)
LOOK_SUPERSEDED_BY = {"look", "replay", "point", "cue", "clip", "link", "zoom", "step", "move"}
"""What newer gesture replaced a look still waiting or following (page.py `dropLook`; vela): a say
--show on his phone came back `superseded` and the log could not say by what. Only these names are stamped."""
_LANE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
_VIEW_ID = re.compile(r"^[A-Za-z0-9]{1,64}$")
_FRAME_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
REPACK_WHY = {"repack", "lane", "open", "resize", "chart", "frame", "drawn", "remove", "clear", "hidden", "other"}
"""Why the page re-packed a lane (page.py `layout(why)`): only these names are stamped.
`frame` is one that arrived or changed, `drawn` the same one once its content has landed."""


_repack_reports: list[float] = []   # the re-pack log's own LOOK_REPORTS_PER_WINDOW


def _frame_name(v):
    return v if isinstance(v, str) and _FRAME_NAME.match(v) else None


async def handle_repack(request: web.Request) -> web.Response:
    """`POST /canvas/repack {lane, why, anchor, seen_frame, in_view, moved, cam_moved, hidden}`: a page re-packed a lane
    and frames moved. Stamped as `canvas_repack`: which lane, why, the frame it kept under him (`anchor`), the one it
    last settled on (`seen_frame`), the one at the view's centre after, how many frames moved, whether the camera
    followed, and whether the tab was hidden. A look that landed and was off his screen ten seconds later could not be
    read from the log without it. Bounded like `/canvas/look-outcome`: only known names, frame-shaped ids and bounded
    numbers, and at most LOOK_REPORTS_PER_WINDOW of its own per window."""
    st = _st(request)
    now = time.monotonic()
    # ITS OWN BUDGET, never the look answers': a burst of re-packs (a resize, fonts settling) spending theirs would 429
    # the answers that keep a live page from reading silent (canvas.silent_streams).
    _repack_reports[:] = [t for t in _repack_reports if now - t < LOOK_REPORT_WINDOW_S]
    if len(_repack_reports) >= LOOK_REPORTS_PER_WINDOW:
        return web.json_response({"error": "too many reports", "code": "rate_limited"}, status=429)
    _repack_reports.append(now)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400, not a crash
        return web.json_response({"error": "bad json"}, status=400)
    if not isinstance(body, dict) or body.get("why") not in REPACK_WHY:
        return web.json_response({"error": "unknown why", "code": "bad_request"}, status=400)
    lane = body.get("lane")
    flags = {k: body[k] for k in ("cam_moved", "hidden") if isinstance(body.get(k), bool)}
    timing.stamp(st.name, "canvas_repack", why=body["why"],
                 lane=lane if isinstance(lane, str) and _LANE_NAME.match(lane) else None,
                 anchor=_frame_name(body.get("anchor")), seen_frame=_frame_name(body.get("seen_frame")),
                 in_view=_frame_name(body.get("in_view")), moved=_bounded(body.get("moved"), 10000),
                 peer=request.remote, **flags)
    return web.json_response({"ok": True})


def _bounded(v, hi):
    """A finite number in [0, hi], else None: the route is open, so nothing unbounded reaches the log."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= hi else None


async def handle_look_outcome(request: web.Request) -> web.Response:
    """`POST /canvas/look-outcome {at, kind, outcome, lane, waited_ms, page_age_s, visible, shown, found?,
    settled?}`: what a page did with a camera move. Backlog 10-02, "canvas focus misses on a long-open page",
    could only be caught live; vela, 2026-11-14 12:30: stamp each request and what the page did with it, so
    the next miss shows its cause. Joined to `canvas_look_sent` on `at`. Open like `/canvas/page-trouble`,
    so only known names, a lane-shaped name and bounded numbers are stamped, and at most
    LOOK_REPORTS_PER_WINDOW per LOOK_REPORT_WINDOW_S. On the home Wi-Fi every route already needs the token
    or a device key (`server._lan_gate`, spec 034 FR2).

    Reading them: join `canvas_look_outcome` to `canvas_look_sent` on `at`. Each open page reports, so a
    look sent to two pages has two outcomes, and a look replayed to a page that connects later reports
    again under the same `at`."""
    st = _st(request)
    now = time.monotonic()
    _look_reports[:] = [t for t in _look_reports if now - t < LOOK_REPORT_WINDOW_S]
    capped = len(_look_reports) >= LOOK_REPORTS_PER_WINDOW
    if not capped:
        _look_reports.append(now)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400, not a crash
        return web.json_response({"error": "bad json"}, status=400)
    if not isinstance(body, dict) or body.get("kind") not in LOOK_KINDS \
            or body.get("outcome") not in LOOK_OUTCOMES:
        return web.json_response({"error": "unknown kind or outcome", "code": "bad_request"}, status=400)
    # The page got the look (`canvas.not_landed`), which counts even past the cap: the cap is on the log.
    view = body.get("view")
    at = _bounded(body.get("at"), 1e10)
    if at:
        canvas.look_answered(st, at, view if isinstance(view, str) and _VIEW_ID.match(view) else None,
                             outcome=body["outcome"],
                             visible=body["visible"] if isinstance(body.get("visible"), bool) else None,
                             in_view=body["in_view"] if isinstance(body.get("in_view"), bool) else None,
                             peer=request.remote)
    if capped:
        return web.json_response({"error": "too many look reports", "code": "rate_limited"}, status=429)
    lane = body.get("lane")
    flags = {k: body[k] for k in ("visible", "shown", "found", "settled", "whole", "in_view")
             if isinstance(body.get(k), bool)}
    if "seen" in body:
        flags["seen"] = _bounded(body.get("seen"), 1)
    if body.get("gesture") in LOOK_GESTURES:                  # an open route: only names it knows
        flags["gesture"] = body["gesture"]
    if body.get("by") in LOOK_SUPERSEDED_BY:
        flags["by"] = body["by"]
    if _frame_name(body.get("seen_frame")):                   # the frame a re-pack would keep under him now
        flags["seen_frame"] = body["seen_frame"]
    timing.stamp(st.name, "canvas_look_outcome", at=_bounded(body.get("at"), 1e10), kind=body["kind"],
                 outcome=body["outcome"], lane=lane if isinstance(lane, str) and _LANE_NAME.match(lane) else None,
                 waited_ms=_bounded(body.get("waited_ms"), 3.6e6),
                 page_age_s=_bounded(body.get("page_age_s"), 3.2e7), peer=request.remote, **flags)
    return web.json_response({"ok": True})


async def handle_last_look(request: web.Request) -> web.Response:
    """`GET /canvas/last-look`: the live lane's last camera move, marked `replay`, exactly as a connecting stream
    gets it. A page coming back to the front asks for it (JJ, the app minimized: "the frame
    didn't move"), because its stream may have died while it was away and would bring the look only once it
    reconnected. The page runs it under the replay rules, so it never undoes his own pan."""
    st = _st(request)
    with canvas._lock:
        live = st.live
    got = canvas.last_look(st, live)
    return web.json_response({"event": got[0], "payload": got[1]} if got else {"event": None},
                             headers={"Cache-Control": "no-store"})


async def handle_rendered(request: web.Request) -> web.Response:
    return await _apply(request, "/rendered")


async def handle_draw(request: web.Request) -> web.Response:
    """`POST /draw` — the human handed over a sketch (spec 015 T3). An INBOUND-from-the-page route,
    sibling of `/placed` and `/inspected` (root-level, not under /canvas/ where the agent's ops live):
    the drawing surface posts here on `send`, and `apply("/draw")` stores it as an `ink` frame on the
    live lane and surfaces the canvas turn. Kept off the agent's `/frame` verb on purpose — see the
    `/draw` comment in canvas.server."""
    return await _apply(request, "/draw")


async def handle_canvas_file(request: web.Request) -> web.StreamResponse:
    """`GET /canvas/file/<lane>/<name>` — an IMAGE frame's pixels (spec 022), and the video and audio
    a frame plays (2026-10-28). The frame carries this URL instead of the bytes, so a file an agent
    drops into its lane folder renders without being inlined anywhere. Only a plain file name directly
    inside a lane folder, and only an image or media type: no separators, no traversal, and never the
    frame sources or the index. `FileResponse` answers Range requests, which is what lets a video seek."""
    from . import folder as fs
    store = _st(request).store
    lane, name = request.match_info["lane"], request.match_info["name"]
    ext = os.path.splitext(name)[1].lower()
    if (not store.enabled or "/" in name or "\\" in name or ".." in name
            or fs.ignored(name) or ext not in fs.SERVED_TYPES):
        return web.json_response({"error": "not found"}, status=404)
    path = store.lane_dir(lane) / name
    if not path.is_file():
        return web.json_response({"error": "not found"}, status=404)
    # An image frame's URL names its content (`?v=<hash>`, folder.read_frame), so the bytes under it never
    # change and the browser may keep them: without this every canvas reload pulled every lane's pictures
    # again, 25 MB a PNG on dexter's. A bare name can be overwritten in place, so it is never kept.
    cache = config.CANVAS_FILE_HASHED_CACHE if request.query.get("v") else "no-store"
    return web.FileResponse(path, headers={"Content-Type": fs.SERVED_TYPES[ext], "Cache-Control": cache})


async def handle_live_file(request: web.Request) -> web.StreamResponse:
    """`GET /canvas/live/<lane>/<frame>/<path>` — a live frame's own web files (live.py): its page and the CSS, JS and
    libraries beside it, for the sandboxed iframe the canvas shows it in. Only inside its folder, only web types,
    never its manifest, data or scripts; under PAGE_CSP, so the page has no network but its own folder."""
    from .. import live
    from . import folder as fs
    # NO REFERER ON ANYTHING A LIVE FRAME LOADS: its path carries its key (live.frame_key), so a page that pulled in an
    # outside URL would otherwise send the key out with it. Every answer here says so, a refusal included.
    no_ref = {"Referrer-Policy": "no-referrer"}
    missing = web.json_response({"error": "not found"}, status=404, headers=no_ref)
    st = _st(request)
    lane, frame, rel = request.match_info["lane"], request.match_info["frame"], request.match_info["path"]
    if fs.safe_name(lane) != lane or fs.safe_name(frame) != frame:
        return missing
    # THE SESSION AND THE KEY THE CANVAS BUILT INTO THE SRC (`@<session>/~<key>/`), taken off: the session is the path's,
    # since the page's sibling files never carry its `?session=`; another frame's (or session's) key is refused here too.
    route = live.route_of(rel, _key_secret(request), st.name, lane, frame)
    if route is None:
        return missing
    session, rel = route
    if session != st.name:
        try:
            if not canvas.exists(session):          # (a read never makes a session: see _st)
                return missing
            st = canvas.state(session)
        except canvas.InvalidSession:
            return missing
    store = st.store
    if not store.enabled:
        return missing
    folder = live.folder_of(store.lane_dir(lane), frame)
    path = live.served_file(folder, rel)
    if path is None:
        return missing
    # Bytes, not a FileResponse: the page gets CB's key kit appended (live.LIVE_KIT). A live frame's files are small.
    return web.Response(body=live.served_bytes(folder, path),
                        headers={"Content-Type": live.WEB_TYPES[path.suffix.lower()],
                                 "Content-Security-Policy": live.PAGE_CSP,
                                 "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", **no_ref})


async def handle_canvas_page(request: web.Request) -> web.Response:
    # no-store: the page carries the server's clock at serving (SERVED_AT, a tab's `looks.from`), so a cached copy
    # would carry an old one and replay looks a new tab should not see (mizar, 2026-11-12).
    return web.Response(text=canvas.render(), content_type="text/html", headers={"Cache-Control": "no-store"})


async def handle_settle(request: web.Request) -> web.Response:
    """The `shot` settle script. A deliberately slow, empty script the capture page loads so its LOAD
    EVENT waits for the SSE to deliver frames — which is what makes a headless capture deterministic
    instead of a race against the stream (an open SSE never reaches network-idle, so that is not the
    wait to use). It mirrors the ThreadingHTTPServer's `/settle`, and it is needed HERE because a
    lane-scoped `shot --lane` targets the aiohttp `/canvas` (cli.cmd_shot): without this route the
    page's `/settle?ms=` 404s, its `onerror` closes the stream early, and every capture of this
    server's canvas comes back empty. `asyncio.sleep`, never `time.sleep`, so a long settle does not
    block the event loop the SSE frames arrive on."""
    try:
        ms = int(request.query.get("ms", "2500"))
    except (TypeError, ValueError):
        ms = 2500
    ms = min(20000, max(0, ms))
    await asyncio.sleep(ms / 1000)
    return web.Response(body=b"// settled", content_type="application/javascript")


async def handle_canvas_status(request: web.Request) -> web.Response:
    """The canvas half of `command-bridge status` (spec 005 FR4): which lane is live and the frames
    present per lane. A GET — the draw ops are POSTs under /canvas/<op> — so it never mutates.
    Optional ?lane= scopes the frame list to one lane."""
    from .folder import needs_script, server_picture, wall_of_text

    st = _st(request)
    which = request.query.get("lane") or ""

    def advice(lane: str, f: dict) -> dict:
        # spec 022: with no `set` to return them, the draw-time feedback rides on each frame here —
        # its file, a render failure the page reported, and the wall-of-text advisory.
        out: dict = {}
        if f.get("file"):
            out["file"] = f["file"]
        if f.get("render_error"):
            out["render_error"] = f["render_error"]
        else:
            # A frame that needs a <script> to draw will not draw, whatever the page reports
            # (2026-10-15, strip-mock.html): its source says so, so it is a render error here,
            # which is what `say`'s frame gate and `canvas_check` refuse and report on.
            script = needs_script(str(f.get("content") or ""), str(f.get("kind") or ""))
            if script:
                out["render_error"] = script
        if f.get("render"):
            out["render"] = f["render"]          # ok | error | pending (parsed, not drawn)
        if f.get("updated"):
            # How long since it changed: a page's verdict can still be on its way only just after an
            # edit, which is how long `say --show` waits for one.
            out["updated_s"] = round(time.time() - f["updated"], 1)
        nudge = wall_of_text(str(f.get("content") or ""), str(f.get("kind") or ""))
        if nudge:
            out["wall_of_text"] = nudge
        folder = st.store.lane_dir(lane) / str(f["file"]) if f.get("file") and f.get("kind") == "live" else None
        named = server_picture(str(f.get("content") or ""), str(f.get("kind") or ""), folder)
        if named:
            out["server_picture"] = named
        return out

    shows = request.app.get(PAGES_SHOWING)
    showing: dict[str, list[str]] = {}
    if shows is not None:
        for lane in list(st.lanes):
            if not which or lane == which:
                try:
                    showing[lane] = list(shows(request, lane) or [])
                except Exception:  # noqa: BLE001 — judge by the last reading rather than fail the status
                    showing[lane] = []

    def reading(lane: str, fid: str) -> dict | None:
        # The page his hand was on last, or those showing the lane; with neither, the last open canvas's. Only a
        # reading taken after the frame's last write counts (canvas.current_reading).
        f = (st.lanes.get(lane) or {}).get(fid) or {}
        return canvas.current_reading(st.readings.get(lane) or {}, st.geometry.get(lane) or {},
                                      st.geometry_at.get(lane), fid, showing.get(lane) or [], f.get("updated"),
                                      canvas.frame_ver(f) if f else None)

    with canvas._lock:
        live = st.live
        clients = len(canvas._live_subscribers(st))
        lanes = {
            lane: [{"id": f.get("id"), "kind": f.get("kind"), "title": f.get("title", ""),
                    **advice(lane, f),
                    # spec 019 FR2: each frame carries its legibility — the page-measured effective
                    # min font, the contain-fit scale, and `readable` against READABLE_PX. Null when
                    # no page is connected (nothing to measure), the same contract as the viewport.
                    **canvas.frame_legibility(reading(lane, str(f.get("id"))) if clients else None)}
                   for f in canvas._rendered(frames).values()]
            for lane, frames in st.lanes.items()
            if not which or lane == which
        }
        # The frames not sent to his page, apart from `lanes` so nothing measures or nags about them, and
        # a lane's old frames cost no advice to compute on every `say`.
        hidden = {lane: rows for lane in lanes if (rows := canvas.hidden_view(lane, st))}
        # The viewport of the lane being reported (the one in question, else the live one), with its
        # DERIVED aspect ratio (spec 018 FR3) so `command-bridge status` — which folds this in under
        # `canvas` — carries the canvas shape an agent authors toward. Null when no page is connected
        # (there is no viewport, and a stale one is a lie), exactly as the standalone `_status` does.
        vp = canvas.viewport_with_aspect(st.viewport.get(which or live)) if clients else None
        # The frame each lane last put in front of him, which `say` gates on (2026-10-15).
        shown = {lane: s for lane in lanes if (s := canvas.shown_frame(lane, st.name))}
    # spec 022: where each lane's frames live — the folder an agent writes a file into to draw.
    folder = canvas.lane_folder(which or live, st.name)
    return web.json_response({"session": st.name, "live_lane": live, "clients": clients,
                              "lanes": lanes, "viewport": vp, "folder": folder, "shown": shown,
                              "hidden": hidden, "hide_after_h": config.canvas_frame_max_age_s() / 3600.0,
                              "canvas_dir": str(st.store.root) if st.store.enabled else None})


def init_canvas(session: str | None = None, fresh: bool = False, follow: bool = True) -> int:
    """Mirror `canvas.server.serve()`'s state setup, minus the ThreadingHTTPServer: load the
    persisted canvas, start the debounced writer, and start the voice-lane follower. Returns the
    number of frames restored. Call once, on serve — not at app creation (it starts threads).

    Spec 059: the server holds every session's canvas side by side. This starts `session`'s (the
    one `serve` named) and the default's, and from here on any other session's canvas starts the
    first time a request names it — `canvas.state` does that — so a new session needs no restart."""
    from .follow import Follower

    # spec 022: the canvas is the lane folders under sessions/<session>.canvas/, and a watcher turns
    # every file an agent writes there into a frame. The old single JSON is migrated once, here.
    # spec 015 AC4: each session's canvas surfaces a human draw as a turn in THAT session's log —
    # the same one the voice server appends to and `command-bridge watch` reads.
    session = canvas.resolve_session(session)
    restored = canvas.start_folder(session, fresh=fresh, st=canvas._unstarted(session))
    canvas._serving = True
    canvas.state()                       # the default session's canvas, if `serve` named another

    # Soft: with no voice tunnel this finds nothing, says so in status, and never mentions it again.
    canvas._follower = Follower(session=session, enabled=follow)
    canvas._follower.start(canvas.set_live, canvas.live_lane)
    return restored


async def handle_reload(request: web.Request) -> web.Response:
    """Hot-reload the UI WITHOUT dropping the session (JJ: "can't we auto-reload the
    server part... for the UI at least?" / "I want these UI updates to not mess with the audio").

    The page's HTML/CSS/JS are baked into `PAGE` at import, so a code edit used to need a full
    `stop`+`serve` — which drops the audio, the lanes and every other agent. Instead: re-import the
    page module IN PLACE, re-bind the running server's view of it, then fan a `reload` event.

    spec 013 + 023 — WHICH document reloads. The audio shell (`web/shell.html`) holds the
    AudioContext, the microphone and the voice socket; the UI frame (`web/index.html`) sits inside it
    and the canvas iframe inside that. The event always carries `shell_sig` and `ui_sig`, the
    signatures now on disk: the canvas iframe reloads itself on every event (spec 013), the shell
    reloads the UI frame when the UI's stamp differs — immediately, even while live — and does its
    own full reload, deferred until the orb is off, only when the shell's stamp differs. `target` is
    the server's report of which of those the edit needed (`canvas` | `ui` | `page`). The voice
    WebSocket, the lanes and the turn log are never touched. Content/state updates already stream
    live over `/events`; this is only for changes to a page's own code. Unauthenticated like the
    page it reloads."""
    import importlib

    from . import page as _page
    global _sigs
    try:
        importlib.reload(_page)
    except Exception as exc:                       # noqa: BLE001 — a broken edit must not kill the server
        return web.json_response(
            {"reloaded": 0, "error": "page module failed to re-import; the old UI is still serving",
             "detail": str(exc)[:300]}, status=500)
    canvas.PAGE_VERSION = _page.PAGE_VERSION        # re-bind the names server.py imported at startup
    canvas.render = _page.render
    cur = {SHELL_PAGE: page_signature(SHELL_PAGE), UI_PAGE: page_signature(UI_PAGE)}
    target = _reload_target(_sigs, cur)
    _sigs = cur
    # Every session's browsers: the page's code is not one conversation's.
    n = canvas.publish_all("reload", {"target": target, "shell_sig": cur[SHELL_PAGE], "ui_sig": cur[UI_PAGE]})
    return web.json_response({"reloaded": n, "version": _page.PAGE_VERSION, "target": target,
                              "full_reload": target == "page"})


def setup(app: web.Application) -> None:
    """Register the canvas routes on command-bridge's aiohttp app. Additive only — the voice routes
    are untouched. The page's own URLs (/events, /switch, /placed, /inspected) live at the root; the
    CLI ops live under /canvas/ so /cue does not collide with the voice cue."""
    global _sigs
    # Baseline both pages so the first reload can report which one moved (spec 023).
    _sigs = {SHELL_PAGE: page_signature(SHELL_PAGE), UI_PAGE: page_signature(UI_PAGE)}
    # The page's libraries (web/vendor) and the parent's d3: local, not a CDN, and mounted here because the canvas
    # page needs them wherever it is served. Unauthenticated like the page: a library is not secret, and the LAN gate
    # still covers it.
    app.router.add_static("/vendor/", canvas.VENDOR_DIR)
    app.router.add_get("/events", handle_events)
    app.router.add_get("/canvas", handle_canvas_page)
    app.router.add_get("/settle", handle_settle)  # shot's load-event hold — see handle_settle
    app.router.add_get("/canvas/status", handle_canvas_status)
    app.router.add_get("/canvas/last-look", handle_last_look)
    app.router.add_get("/canvas/file/{lane}/{name}", handle_canvas_file)  # spec 022: image frames
    app.router.add_get("/canvas/live/{lane}/{frame}/{path:.+}", handle_live_file)  # a live frame's own files
    app.router.add_post("/canvas/page-trouble", handle_page_trouble)    # before {op}, which would swallow it
    app.router.add_post("/canvas/look-outcome", handle_look_outcome)    # likewise
    app.router.add_post("/canvas/repack", handle_repack)                # likewise
    app.router.add_post("/canvas/{op}", handle_canvas_op)
    app.router.add_post("/switch", handle_switch)
    app.router.add_post("/placed", handle_placed)
    app.router.add_post("/inspected", handle_inspected)
    # The page's mermaid render-outcome report (JJ). It was only ever mounted on the
    # standalone canvas server, so on this one every report 404'd and `render_error` never reached
    # `status` — found 2026-09-25 in the page console while verifying spec 022.
    app.router.add_post("/rendered", handle_rendered)
    app.router.add_post("/draw", handle_draw)  # spec 015: the page's `send` posts the sketch here
    app.router.add_post("/reload", handle_reload)
