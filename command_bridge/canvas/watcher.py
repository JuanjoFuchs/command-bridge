"""The watcher: the whole ingestion engine of the file-backed canvas (spec 022 FR3).

A file created in a lane folder becomes a frame, a changed file re-renders just that frame, a deleted
file removes it — and no command mediates any of it. The watcher does nothing the old `set` did not;
it just does it for the agent, off a file the agent already wrote with its normal tools.

**Notifications decide WHEN to scan; the scan stays the one engine (spec 055).** The original design
polled every 200 ms because native events do not fire reliably on every path (WSL's /mnt/c, network
drives, some container mounts) and a silently dead watcher is indistinguishable from "no edits"
(NFR5). It assumed "a handful of files"; by 2026-10-15 the dev canvas held 410, and the poll was the
largest share of ~22,600 file operations a second (spec 054). So a watchdog observer (ReadDirectoryChangesW
on Windows) now WAKES the same scan: on a change, every POLL while a change settles, else every
FALLBACK_POLL as the safety net for a path that delivers no events. No event ever ingests anything by
itself, so there is still one ingestion path. No watchdog, or an observer that dies: poll at POLL.

**The burst is coalesced three ways** (TC2 / AC4):
  1. DEBOUNCE — a path is ingested only once its (mtime, size) has held still for `SETTLE` seconds,
     so an atomic save's temp + rename + chmod churn is one ingest, not three.
  2. HASH-DIFF — a settled file whose bytes hash to what is already on screen is dropped, so a `touch`
     or a no-op rewrite re-renders nothing, and a file the TOOL itself just wrote (its hash already
     recorded by `FolderStore.write_frame`) never loops back as a second render (TC3).
  3. IGNORE — an editor's temp/swap/backup file and the index itself are never frames (`folder.ignored`).

**Boot is not N new frames.** The first scan only SEEDS the stat table from what `FolderStore.load`
already rendered, so starting the server does not re-announce every file as freshly drawn (TC2).
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..config import CANVAS_FRAME_SWEEP_S
from . import folder as fs

POLL = 0.2
SETTLE = 0.15
# Spec 055: with OS change notifications (watchdog) a scan runs when something changed, every POLL
# while a change is settling, and otherwise only every FALLBACK_POLL — the safety net for a drive that
# delivers no events (a network share, WSL's /mnt/c). JJ: "Yes, I would use watchdog too."
FALLBACK_POLL = 5.0
COALESCE = 0.05   # a save is several events (temp, rename, chmod): one scan after the first settles


class Watcher:
    """Scans `store.root/<lane>/` and calls `on_upsert(lane, frame)` / `on_delete(lane, fid, name)`.

    `scan(now)` is one pass and is what the tests drive, with an explicit clock; `start()` runs it on a
    daemon thread. The callbacks run on that thread — the canvas state they touch is lock-guarded and
    thread-agnostic, the same contract the voice-lane follower already relies on."""

    def __init__(self, store: fs.FolderStore,
                 on_upsert: Callable[[str, dict], None],
                 on_delete: Callable[[str, str, str], None],
                 on_shrunk: Callable[[str], object] | None = None,
                 on_touched: Callable[[str, str, float], object] | None = None,
                 on_tick: Callable[[], object] | None = None,
                 on_sidecar: Callable[[str, str, str], object] | None = None) -> None:
        self.store = store
        self.on_upsert = on_upsert
        self.on_delete = on_delete
        # A picture or video a frame draws, not a frame itself (`folder.sidecar`), settled after a change: (lane, name,
        # version). Its frames' elements still hold the old pixels, so the page is told the new version to ask for.
        self.on_sidecar = on_sidecar
        # A settled file whose bytes are what is on screen, with its mtime: nothing to render, but what
        # the frame's age goes by has moved (`touch`, a backdate, the tool's own write).
        self.on_touched = on_touched
        # Called every CANVAS_FRAME_SWEEP_S by the running thread: a frame ages with no file event at all.
        self.on_tick = on_tick
        self._ticked = 0.0
        # Called once per lane when its removals have SETTLED — a mass archive (a `mv` of 118 files
        # can straddle several scans) is one call, so the server judges the survivors once, not
        # mid-burst while a page re-packs around frames about to vanish.
        self.on_shrunk = on_shrunk
        self._removed_at: dict[str, float] = {}
        # (lane, name) -> (mtime_ns, size) as last seen, and when it last changed.
        self._seen: dict[tuple[str, str], tuple[int, int]] = {}
        self._changed: dict[tuple[str, str], float] = {}
        self._seeded = False
        self._stop = threading.Event()
        self._wake = threading.Event()       # set by a change notification
        self._observer = None                # the watchdog Observer, when one started
        self._events = {"woke": 0, "quiet": 0}   # notifications that woke a scan, and those `wakes` let pass
        self._thread: threading.Thread | None = None
        self.ingested = 0          # counters `status` can surface; also what the tests assert on
        self.removed = 0

    # ---- one pass ---------------------------------------------------------

    def _listing(self) -> dict[tuple[str, str], tuple[int, int]]:
        # os.scandir, not iterdir + stat (spec 054): on Windows a DirEntry carries its size, mtime and
        # type from the directory listing itself, so a scan is one enumeration per lane folder instead
        # of two stat calls per file. With 410 files that was ~3,300 OS operations every 200 ms, the
        # biggest share of the ~22,600 a second that kept Defender busy.
        out: dict[tuple[str, str], tuple[int, int]] = {}
        for lane in self.store.lanes_on_disk():
            try:
                with os.scandir(self.store.lane_dir(lane)) as it:
                    entries = list(it)
            except OSError:
                continue
            for e in entries:
                if fs.sidecar(e.name):
                    try:
                        if e.is_file():
                            st = e.stat()
                            out[(lane, e.name)] = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        pass
                    continue
                if fs.ignored(e.name) or fs.bookkeeping(e.name) or not fs.kind_of(e.name):
                    continue
                try:
                    if e.is_dir():
                        # A live frame folder: its manifest, page and data, as one signature (live.signature).
                        if e.name.endswith(fs.LIVE_SUFFIX):
                            from .. import live
                            sig = live.signature(Path(e.path))
                            if sig is not None:
                                out[(lane, e.name)] = sig
                        continue
                    if not e.is_file():
                        continue
                    st = e.stat()
                except OSError:
                    continue
                out[(lane, e.name)] = (st.st_mtime_ns, st.st_size)
        return out

    def scan(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        cur = self._listing()
        if not self._seeded:
            self._seen = cur
            self._seeded = True
            return
        # Anything whose stat moved (or appeared) restarts its settle clock.
        for key, sig in cur.items():
            if self._seen.get(key) != sig:
                self._changed[key] = now
        # Deletions are immediate: there is nothing to settle about a file that is gone.
        for key in [k for k in self._seen if k not in cur]:
            self._changed.pop(key, None)
            lane, name = key
            with self.store.known_lock:
                was = self.store.known.get(lane, {}).pop(name, None)
            if was is not None:
                kk = fs.kind_of(name)
                if kk:
                    self.removed += 1
                    self._removed_at[lane] = now
                    self.on_delete(lane, kk[1], name)
        self._seen = cur
        for lane in [ln for ln, t in self._removed_at.items() if now - t >= SETTLE]:
            del self._removed_at[lane]
            if self.on_shrunk:
                self.on_shrunk(lane)
        # Ingest every changed path that has held still long enough, the oldest save first: the server stamps each as it
        # arrives and the canvas opens on the latest stamp. Linux lists a folder in no useful order, so two frames
        # saved together could open on the one he drew first.
        due = [k for k, t in self._changed.items() if now - t >= SETTLE]
        for key in sorted(due, key=lambda k: cur[k][0]):
            self._changed.pop(key, None)
            lane, name = key
            if fs.sidecar(name):
                sig = cur.get(key)
                if sig and self.on_sidecar:
                    self.on_sidecar(lane, name, sidecar_version(sig))
                continue
            self._ingest(lane, self.store.lane_dir(lane) / name)

    def _ingest(self, lane: str, path: Path) -> None:
        frame = claim(self.store, lane, path)
        if frame is None:
            kk = fs.kind_of(path.name)
            if self.on_touched and kk:
                try:
                    self.on_touched(lane, kk[1], _touched_at(path))
                except OSError:
                    pass
            return
        self.ingested += 1
        self.on_upsert(lane, frame)

    # ---- the thread -------------------------------------------------------

    def start(self) -> None:
        # SEED NOW, not on the first pass: with notifications the first pass may be the first change,
        # and seeding then would record that change as already on screen.
        if not self._seeded:
            try:
                self.scan()
            except Exception:                        # noqa: BLE001
                pass
        self._start_observer()
        self._thread = threading.Thread(target=self._run, daemon=True, name="canvas-watcher")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._observer is not None:
            try:
                self._observer.stop()
            except Exception:                        # noqa: BLE001
                pass

    def _start_observer(self) -> None:
        """Subscribe to change events under the canvas root. Any failure (watchdog missing, the root
        not there yet, the OS refusing) leaves `_observer` None, and the watcher polls at POLL."""
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            return
        wake = self._wake
        root = str(self.store.root)
        counts = self._events

        class _Wake(FileSystemEventHandler):
            def on_any_event(self, event) -> None:
                dest = getattr(event, "dest_path", None) or None
                if wakes(root, event.event_type, os.fsdecode(event.src_path), os.fsdecode(dest) if dest else None):
                    counts["woke"] += 1
                    wake.set()
                else:
                    counts["quiet"] += 1
        try:
            self.store.root.mkdir(parents=True, exist_ok=True)
            obs = Observer()
            obs.daemon = True
            obs.schedule(_Wake(), str(self.store.root), recursive=True)
            obs.start()
            self._observer = obs
        except Exception:                            # noqa: BLE001
            self._observer = None

    def _observing(self) -> bool:
        return self._observer is not None and self._observer.is_alive()

    def _interval(self) -> float:
        settling = bool(self._changed or self._removed_at)
        return POLL if settling or not self._observing() else FALLBACK_POLL

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._wake.wait(self._interval()):
                self._stop.wait(COALESCE)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.scan()
            except Exception:                        # noqa: BLE001 — a bad pass must not kill the engine
                pass
            self._tick()

    def _tick(self) -> None:
        now = time.monotonic()
        if self.on_tick is None or now - self._ticked < CANVAS_FRAME_SWEEP_S:
            return
        self._ticked = now
        try:
            self.on_tick()
        except Exception:                            # noqa: BLE001 — nor may a bad sweep
            pass

    def status(self) -> dict:
        return {"engine": "watchdog" if self._observing() else "poll", "poll_s": self._interval(),
                "alive": bool(self._thread and self._thread.is_alive()),
                "ingested": self.ingested, "removed": self.removed, "events": dict(self._events)}


# A CHANGE WAKES A SCAN ONLY IF A SCAN COULD MAKE A FRAME OF IT. Every event under the canvas root used to wake a listing
# of every lane folder, and agents keep their own bookkeeping there (`_msgs/`, `_runs/`, `_plants/`, `_history.md`),
# written all the time and never a frame: the watcher thread was the server's third-largest CPU user. The rule is the
# scan's own (`_listing`): a lane folder appearing or going, a file at a lane's top level that is not ignored, not
# bookkeeping and of a known kind, or anything inside a live frame folder. A path it can't place wakes it.
def wakes(root: str, kind: str, src: str, dest: str | None = None) -> bool:
    return _wakes_one(root, kind, src) or (dest is not None and _wakes_one(root, kind, dest))


def _wakes_one(root: str, kind: str, path: str) -> bool:
    try:
        rel = os.path.relpath(path, root)
    except ValueError:                           # another drive
        return True
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
    if not parts or parts[0] == "..":
        return True
    if len(parts) == 1:
        # A lane folder's own "modified" is its listing changing, and the file that changed has an event of its own.
        return kind != "modified"
    name = parts[1]
    if len(parts) == 2 and fs.sidecar(name):
        return True
    if fs.ignored(name) or fs.bookkeeping(name) or not fs.kind_of(name):
        return False
    return len(parts) == 2 or name.endswith(fs.LIVE_SUFFIX)


def sidecar_version(sig: tuple[int, int]) -> str:
    """A sidecar's version for its URL (`?v=`), from the stat the scan already has: its mtime and size, never its bytes.
    A video can be hundreds of MB, and hashing it on every save would stall the watcher thread. The server keeps a `v`
    URL for good (`CANVAS_FILE_HASHED_CACHE`), so a new mtime or size has to mean a new URL, and it does."""
    return "%x-%x" % (sig[0], sig[1])


def _touched_at(path: Path) -> float:
    """When a frame's file was last touched, as its frame's `mtime` counts it: a file's own mtime, or for a live frame
    folder the newest of its manifest, page and data (live.signature, as live.frame_record stamps it). A folder's own
    mtime moves only when a file is added or removed, so a refresh that touched data.json never counted."""
    if path.name.endswith(fs.LIVE_SUFFIX) and path.is_dir():
        from .. import live
        sig = live.signature(path)
        if sig:
            return sig[0] / 1e9
    return path.stat().st_mtime


def claim(store: fs.FolderStore, lane: str, path: Path) -> dict | None:
    """Read one frame file and claim it as on screen: the frame to render, or None when there is
    nothing new to render. Shared by the watcher and by a `point` that cannot wait for the watcher, so
    whichever reaches a file first renders it and the other sees its hash already recorded."""
    got = fs.read_frame(path, lane)
    if not got:
        return None                                  # partial / empty / unreadable: keep the last good
    frame, h = got
    with store.known_lock:
        known = store.known.setdefault(lane, {})
        if known.get(path.name) == h:
            return None                              # same bytes as on screen: a touch, or our own write
        known[path.name] = h
    return frame
