"""Spec 022 — a frame is a file, the folder is the canvas.

Pure halves (the folder store, the index, the ignore rules, the doctor, migration) and the
integration half (a real temp folder -> the watcher -> the same frame ops and SSE events the old
`set` produced). No browser: the render and the sticky layout's geometry are checked by `shot`.
"""
from __future__ import annotations

import json
import os
import queue
import time
from pathlib import Path

import pytest

from command_bridge.canvas import folder as fs
from command_bridge.canvas import server as canvas
from command_bridge.canvas.watcher import SETTLE, Watcher

# ---- fixtures -----------------------------------------------------------------------------------

@pytest.fixture()
def root(tmp_path) -> Path:
    return tmp_path / "dev.canvas"


@pytest.fixture()
def live_canvas(root, monkeypatch):
    """The module canvas pointed at a temp folder, with an SSE subscriber recording events. The
    watcher is built but NOT threaded — each test drives `scan(now)` with an explicit clock."""
    store = fs.FolderStore(root)
    monkeypatch.setattr(canvas, "_store", store)
    saved = {k: dict(v) for k, v in canvas._lanes.items()}
    for lane in ("_fa", "_fb"):
        canvas._lanes.pop(lane, None)
        canvas._look_held.pop(lane, None)
        canvas._geometry.pop(lane, None)
    monkeypatch.setattr(canvas, "_live", "_fa")
    q: queue.Queue = queue.Queue()
    canvas._subscribers.append(q)
    w = Watcher(store, canvas._on_file_upsert, canvas._on_file_delete, canvas._on_lane_shrunk)
    w.scan(0.0)                    # seed (boot) — an empty folder, nothing to announce
    yield store, w, q
    canvas._subscribers.remove(q)
    for lane in ("_fa", "_fb"):
        canvas._lanes.pop(lane, None)
        canvas._look_held.pop(lane, None)
        canvas._geometry.pop(lane, None)
    canvas._lanes.update({k: v for k, v in saved.items() if k not in canvas._lanes})


def events(q) -> list[tuple[str, dict]]:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def settle(w: Watcher, t: float) -> float:
    """One scan to notice, one after SETTLE to ingest. Returns the clock."""
    w.scan(t)
    t += SETTLE + 0.01
    w.scan(t)
    return t


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---- pure: kinds, ignore, index ---------------------------------------------------------------

def test_the_extension_is_the_render_kind_and_the_stem_is_the_id():
    assert fs.kind_of("plan.mmd") == ("mermaid", "plan")
    assert fs.kind_of("notes.md") == ("markdown", "notes")
    assert fs.kind_of("board.html") == ("html", "board")
    assert fs.kind_of("ink-0.ink.svg") == ("ink", "ink-0")      # compound suffix wins
    assert fs.kind_of("arch.svg") == ("svg", "arch")
    assert fs.kind_of("costs.vl.json") == ("vega", "costs")
    assert fs.kind_of("shot.png") == ("image", "shot")
    assert fs.kind_of("data.csv") is None                         # not a render kind
    assert fs.kind_of(".mmd") is None


@pytest.mark.parametrize("name", ["plan.mmd~", "plan.mmd.tmp", ".plan.mmd.swp", ".hidden.md",
                                  "index.json", "index.json.tmp", "x.md.tmp.123", "#plan.md#"])
def test_editor_and_writer_scratch_is_never_a_frame(name):
    assert fs.ignored(name)


def test_the_index_holds_ids_files_and_positions_and_never_content(root):
    store = fs.FolderStore(root)
    frames = {"plan": {"id": "plan", "kind": "mermaid", "content": "graph TD; SECRET-->X",
                       "file": "plan.mmd", "at": [940, 0]},
              "notes": {"id": "notes", "kind": "markdown", "content": "# SECRET",
                        "file": "notes.md"}}
    geometry = {"notes": {"x": 0, "y": 0, "w": 900, "h": 520}}
    (root / "_fa").mkdir(parents=True)
    store.write({"lanes": {"_fa": frames}, "geometry": {"_fa": geometry}})
    raw = (root / "_fa" / "index.json").read_text(encoding="utf-8")
    assert "SECRET" not in raw and "content" not in raw and "render" not in raw   # AC3 / TC4
    idx = json.loads(raw)["frames"]
    assert {"id": "plan", "file": "plan.mmd", "x": 940, "y": 0} in idx
    assert {"id": "notes", "file": "notes.md", "x": 0, "y": 0, "w": 900, "h": 520} in idx


def test_load_reads_content_from_the_file_and_position_from_the_index(root):
    write(root / "_fa" / "plan.mmd", "graph TD; A-->B")
    write(root / "_fa" / "index.json",
          json.dumps({"version": 1, "frames": [{"id": "plan", "file": "plan.mmd", "x": 7, "y": 9}]}))
    lanes, _, _ = fs.FolderStore(root).load()
    f = lanes["_fa"]["plan"]
    assert f["content"] == "graph TD; A-->B" and f["kind"] == "mermaid"
    assert f["at"] == [7, 9]                                      # AC6: sticky across a restart
    assert f["path"] == str(root / "_fa" / "plan.mmd")            # the page's "copy path" after a restart


def test_an_unparseable_index_keeps_the_files_and_reports_rather_than_emptying_the_board(root):
    write(root / "_fa" / "plan.mmd", "graph TD; A-->B")
    write(root / "_fa" / "index.json", '{"version": 1, "frames": [')      # a crash mid-write
    lanes, _, _ = fs.FolderStore(root).load()
    assert "plan" in lanes["_fa"]                                 # AC11: the board survives


def test_a_zero_length_file_is_not_trusted(root):
    write(root / "_fa" / "plan.mmd", "")
    assert fs.read_frame(root / "_fa" / "plan.mmd", "_fa") is None


# ---- integration: the watcher is the whole loop -----------------------------------------------

def test_creating_a_file_renders_a_frame_with_no_command(live_canvas, root):
    store, w, q = live_canvas
    write(root / "_fa" / "plan.mmd", "graph TD; A-->B")
    settle(w, 1.0)
    evs = [e for e in events(q) if e[0] == "frame"]
    assert len(evs) == 1                                          # AC1
    ev = evs[0][1]
    assert ev["id"] == "plan" and ev["kind"] == "mermaid" and ev["lane"] == "_fa"
    assert ev["content"] == "graph TD; A-->B" and ev["file"] == "plan.mmd"
    assert canvas._lanes["_fa"]["plan"]["file"] == "plan.mmd"


def test_editing_re_renders_only_that_frame_and_deleting_removes_it(live_canvas, root):
    store, w, q = live_canvas
    write(root / "_fa" / "a.md", "# A")
    write(root / "_fa" / "b.md", "# B")
    t = settle(w, 1.0)
    events(q)
    write(root / "_fa" / "a.md", "# A, edited")
    os.utime(root / "_fa" / "a.md", ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
    t = settle(w, t + 1)
    frames = [e[1] for e in events(q) if e[0] == "frame"]
    assert [f["id"] for f in frames] == ["a"] and frames[0]["content"] == "# A, edited"   # AC2
    (root / "_fa" / "b.md").unlink()
    settle(w, t + 1)
    assert [e[1]["id"] for e in events(q) if e[0] == "remove"] == ["b"]
    assert "b" not in canvas._lanes["_fa"]


def test_a_save_burst_is_one_render_and_a_touch_is_none(live_canvas, root):
    store, w, q = live_canvas
    p = root / "_fa" / "plan.mmd"
    # An atomic save: temp written, renamed over, chmod — all inside one settle window.
    write(root / "_fa" / "plan.mmd.tmp", "graph TD; A-->B")
    w.scan(1.0)
    os.replace(root / "_fa" / "plan.mmd.tmp", p)
    w.scan(1.05)
    os.chmod(p, 0o644)
    w.scan(1.1)
    w.scan(1.1 + SETTLE + 0.01)
    assert len([e for e in events(q) if e[0] == "frame"]) == 1   # AC4: debounced to one
    # A touch: new mtime, identical bytes.
    later = time.time_ns() + 5 * 10**9
    os.utime(p, ns=(later, later))
    settle(w, 3.0)
    assert [e for e in events(q) if e[0] == "frame"] == []        # AC4: hash-diff, zero renders


def test_a_file_the_tool_itself_wrote_does_not_loop_back(live_canvas, root):
    store, w, q = live_canvas
    code, body = canvas.apply("/frame", {"id": "costs", "kind": "vega", "content": '{"mark":"bar"}',
                                         "lane": "_fa"})
    assert code == 200 and body["file"] == "costs.vl.json"
    assert (root / "_fa" / "costs.vl.json").read_text(encoding="utf-8") == '{"mark":"bar"}'
    events(q)
    settle(w, 1.0)
    assert [e for e in events(q) if e[0] == "frame"] == []        # TC3: idempotent per hash


def test_remove_deletes_the_file_so_it_does_not_come_back(live_canvas, root):
    store, w, q = live_canvas
    canvas.apply("/frame", {"id": "gone", "kind": "markdown", "content": "# x", "lane": "_fa"})
    assert (root / "_fa" / "gone.md").exists()
    canvas.apply("/remove", {"id": "gone", "lane": "_fa"})
    assert not (root / "_fa" / "gone.md").exists()
    events(q)
    settle(w, 1.0)
    assert [e for e in events(q) if e[0] == "frame"] == []


def test_boot_does_not_announce_existing_files_as_new(root):
    write(root / "_fa" / "old.md", "# already here")
    store = fs.FolderStore(root)
    store.load()
    seen: list = []
    w = Watcher(store, lambda lane, f: seen.append(f), lambda *a: seen.append(a))
    w.scan(0.0)
    w.scan(1.0)
    assert seen == []                                             # TC2


# ---- sticky layout ------------------------------------------------------------------------------

def test_a_placed_frame_is_pinned_and_a_re_render_keeps_its_spot(live_canvas, root):
    store, w, q = live_canvas
    write(root / "_fa" / "a.md", "# A")
    t = settle(w, 1.0)
    canvas.apply("/placed", {"lane": "_fa", "frames": {"a": {"x": 120, "y": 40, "w": 300, "h": 200}},
                             "viewport": {}})
    assert canvas._lanes["_fa"]["a"]["at"] == [120, 40]
    write(root / "_fa" / "a.md", "# A again")
    os.utime(root / "_fa" / "a.md", ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
    settle(w, t + 1)
    assert canvas._lanes["_fa"]["a"]["at"] == [120, 40]            # FR6: an edit never moves it
    store.write(canvas._canvas_snapshot())
    lanes, _, _ = fs.FolderStore(root).load()
    assert lanes["_fa"]["a"]["at"] == [120, 40]                   # AC6: survives a restart


def test_relayout_forgets_the_lanes_positions(live_canvas, root):
    store, w, q = live_canvas
    canvas.apply("/frame", {"id": "a", "kind": "markdown", "content": "# A", "lane": "_fa",
                            "at": [5, 5]})
    events(q)
    code, _ = canvas.apply("/relayout", {"lane": "_fa"})
    assert code == 200 and "at" not in canvas._lanes["_fa"]["a"]
    assert [e[0] for e in events(q)] == ["relayout"]


# ---- auto re-pack after a mass removal (JJ, 2026-10-15) ---------------------------------------------
# ~118 frames were archived out of the magnus lane; the 4 survivors kept their sticky spots at these
# tops, tens of thousands of px apart, and the roster frame could not be found until a hand `relayout`.
SCATTERED_TOPS = [19059, 35321, 41579, 41884]


def pin(lane: str, tops: list[int], h: int = 600) -> None:
    """Report the page placing frames f0..fn at `tops`, the way a real browser pins them."""
    canvas.apply("/placed", {"lane": lane, "viewport": {}, "frames": {
        "f%d" % i: {"x": 0, "y": y, "w": 900, "h": h} for i, y in enumerate(tops)}})


def test_scattered_survivors_are_detected_and_a_packed_lane_is_not():
    assert fs.scattered([(y, 600) for y in SCATTERED_TOPS])
    packed = [(i * 648, 600) for i in range(6)]                     # 600-tall rows + 48px gutter
    assert not fs.scattered(packed)
    assert not fs.scattered(packed[:2] + packed[3:])                # one row deleted: a normal hole
    assert not fs.scattered([(0, 5000), (5048, 5000), (10096, 600)])   # tall frames, no hole
    assert fs.scattered([(0, None), (19059, None)])                 # no size known: the floor alone


def test_a_mass_removal_that_scatters_the_survivors_repacks_the_lane(live_canvas, root):
    store, w, q = live_canvas
    for i in range(len(SCATTERED_TOPS) + 1):
        write(root / "_fa" / ("f%d.md" % i), "# %d" % i)
    t = settle(w, 1.0)
    pin("_fa", SCATTERED_TOPS + [0])                                # f4 sits at the top, then is archived
    events(q)
    (root / "_fa" / "f4.md").unlink()
    settle(w, t + 1)
    assert all("at" not in f for f in canvas._lanes["_fa"].values())
    assert "relayout" in [e[0] for e in events(q)]


def test_survivors_scattered_sideways_repack_the_lane(live_canvas, root):
    """The page packs toward the screen's shape (skyline, 2026-10-22), so a wide board's survivors can
    sit tens of thousands of px apart on ONE row — the same scatter, on the other axis."""
    store, w, q = live_canvas
    lefts = SCATTERED_TOPS + [0]
    for i in range(len(lefts)):
        write(root / "_fa" / ("f%d.md" % i), "# %d" % i)
    t = settle(w, 1.0)
    canvas.apply("/placed", {"lane": "_fa", "viewport": {}, "frames": {
        "f%d" % i: {"x": x, "y": 0, "w": 900, "h": 600} for i, x in enumerate(lefts)}})
    events(q)
    (root / "_fa" / "f4.md").unlink()
    settle(w, t + 1)
    assert all("at" not in f for f in canvas._lanes["_fa"].values())
    assert "relayout" in [e[0] for e in events(q)]


@pytest.fixture
def stamps(monkeypatch):
    """Every timing stamp the canvas makes, as (event, fields)."""
    from command_bridge import timing
    got: list = []
    monkeypatch.setattr(timing, "stamp", lambda session, event, **kw: got.append((event, kw)))
    return got


def test_an_automatic_repack_is_stamped_with_its_lane_gap_and_trigger(live_canvas, root, stamps):
    """The re-pack used to leave no trace, so one he saw could not be explained (2026-11-10)."""
    store, w, q = live_canvas
    for i in range(len(SCATTERED_TOPS) + 1):
        write(root / "_fa" / ("f%d.md" % i), "# %d" % i)
    t = settle(w, 1.0)
    pin("_fa", SCATTERED_TOPS + [0])
    (root / "_fa" / "f4.md").unlink()
    settle(w, t + 1)
    repacks = [kw for e, kw in stamps if e == "canvas_repacked"]
    assert len(repacks) == 1
    r = repacks[0]
    assert r["lane"] == "_fa" and r["why"] == "delete"
    assert r["rows_gap"] >= 19059 - 600 and r["rows_gap"] > r["limit"]   # the band that triggered it
    assert r["cols_gap"] <= r["limit"]


def test_an_ordinary_delete_stamps_no_repack(live_canvas, root, stamps):
    store, w, q = live_canvas
    for i in range(5):
        write(root / "_fa" / ("f%d.md" % i), "# %d" % i)
    t = settle(w, 1.0)
    pin("_fa", [i * 648 for i in range(5)])
    (root / "_fa" / "f2.md").unlink()
    settle(w, t + 1)
    assert [e for e, _ in stamps if e == "canvas_repacked"] == []


def test_the_expiry_sweep_names_what_ran_it(live_canvas, root, monkeypatch):
    store, w, q = live_canvas
    write(root / "_fa" / "f0.md", "# 0")
    settle(w, 1.0)
    monkeypatch.setattr(fs, "expired", lambda f, now, max_age: True)
    seen: list = []
    monkeypatch.setattr(canvas, "_on_lane_shrunk", lambda lane, session=None, why="delete": seen.append(why))
    canvas.sweep_expired(why="connect")
    # Every lane in the shared state expires here, other tests' lanes too, so the trigger is the claim, not the count.
    assert seen and set(seen) == {"connect"}


def test_an_ordinary_delete_leaves_every_other_frame_where_it_was(live_canvas, root):
    store, w, q = live_canvas
    tops = [i * 648 for i in range(5)]
    for i in range(len(tops)):
        write(root / "_fa" / ("f%d.md" % i), "# %d" % i)
    t = settle(w, 1.0)
    pin("_fa", tops)
    events(q)
    (root / "_fa" / "f2.md").unlink()
    settle(w, t + 1)
    assert {fid: f["at"][1] for fid, f in canvas._lanes["_fa"].items()} == {
        "f0": 0, "f1": 648, "f3": 1944, "f4": 2592}
    assert "relayout" not in [e[0] for e in events(q)]


def test_a_scattered_index_on_disk_is_repacked_at_boot(root, monkeypatch):
    """Frames archived while the server was down: index.json still names them, the survivors are
    scattered. Boot must repack, not replay the scatter."""
    from command_bridge.canvas import watcher as watcher_mod
    monkeypatch.setattr(canvas, "canvas_root", lambda session: root)
    monkeypatch.setattr(fs.FolderStore, "start", lambda self, snapshot: None)
    monkeypatch.setattr(watcher_mod.Watcher, "start", lambda self: None)
    entries = [{"id": "gone", "file": "gone.md", "x": 0, "y": 0, "w": 900, "h": 600}]
    for i, y in enumerate(SCATTERED_TOPS):
        write(root / "_fa" / ("f%d.md" % i), "# %d" % i)
        entries.append({"id": "f%d" % i, "file": "f%d.md" % i, "x": 0, "y": y, "w": 900, "h": 600})
    write(root / "_fa" / "index.json", json.dumps({"version": 1, "frames": entries}))
    canvas._lanes.pop("_fa", None)
    try:
        canvas.start_folder("boot-test")
        assert set(canvas._lanes["_fa"]) == {"f0", "f1", "f2", "f3"}
        assert all("at" not in f for f in canvas._lanes["_fa"].values())
    finally:
        canvas._lanes.pop("_fa", None)
        canvas._geometry.pop("_fa", None)


def test_a_packed_index_on_disk_keeps_its_positions_at_boot(root, monkeypatch):
    from command_bridge.canvas import watcher as watcher_mod
    monkeypatch.setattr(canvas, "canvas_root", lambda session: root)
    monkeypatch.setattr(fs.FolderStore, "start", lambda self, snapshot: None)
    monkeypatch.setattr(watcher_mod.Watcher, "start", lambda self: None)
    entries = []
    for i in range(3):
        write(root / "_fa" / ("f%d.md" % i), "# %d" % i)
        entries.append({"id": "f%d" % i, "file": "f%d.md" % i, "x": 0, "y": i * 5048,
                        "w": 900, "h": 5000})                        # tall frames, tightly packed
    write(root / "_fa" / "index.json", json.dumps({"version": 1, "frames": entries}))
    canvas._lanes.pop("_fa", None)
    try:
        canvas.start_folder("boot-test")
        assert [f["at"][1] for f in canvas._lanes["_fa"].values()] == [0, 5048, 10096]
    finally:
        canvas._lanes.pop("_fa", None)
        canvas._geometry.pop("_fa", None)


# ---- an edit never moves the camera (JJ, 2026-10-22; supersedes spec 022 FR7) ----------------------
# The page-level proof (the camera's transform in a real browser) is test_edits_never_move_the_camera.py;
# this is the browser-free half: no edit, live or off-lane, sends or holds a camera move.

def test_no_edit_on_any_lane_sends_or_holds_a_camera_move(live_canvas, root):
    store, w, q = live_canvas
    write(root / "_fa" / "plan.mmd", "graph TD; A-->B")            # the live lane
    write(root / "_fb" / "a.md", "# A")                            # off-lane
    t = settle(w, 1.0)
    write(root / "_fb" / "b.md", "# B")
    settle(w, t + 1)
    canvas.set_live("_fb")                                         # he switches to the edited lane
    evs = events(q)
    canvas.set_live("_fa")
    assert sorted(e[1]["id"] for e in evs if e[0] == "frame") == ["a", "b", "plan"]
    assert not any(e[1].get("focus") for e in evs if e[0] == "frame")
    assert "look" not in [e[0] for e in evs]


# ---- doctor + migration ---------------------------------------------------------------------------

def test_the_doctor_finds_and_repairs_the_four_drifts(root):
    d = root / "_fa"
    write(d / "orphan.md", "# not in the index")
    write(d / "plan.mmd", "graph TD; A-->B")
    write(d / "plan.md", "# same id, other kind")
    write(d / "notes.docx", "binary-ish")
    write(d / "index.json", json.dumps({"version": 1, "frames": [
        {"id": "plan", "file": "plan.mmd", "x": 0, "y": 0},
        {"id": "ghost", "file": "ghost.md", "x": 1, "y": 1}]}))
    rep = fs.doctor(root)
    lane = rep["lanes"]["_fa"]
    assert "orphan.md" in lane["orphan"]                           # AC10
    assert lane["dangling"] == ["ghost.md"]
    assert set(lane["duplicate"]["plan"]) == {"plan.mmd", "plan.md"}
    assert lane["unknown"] == ["notes.docx"]
    assert not rep["ok"]
    fixed = fs.doctor(root, fix=True)
    assert fixed["lanes"]["_fa"].get("renamed")
    again = fs.doctor(root)
    assert set(again["lanes"]["_fa"]) == {"unknown"}               # only the not-ours finding left
    files = {e["file"] for e in json.loads((d / "index.json").read_text())["frames"]}
    assert "ghost.md" not in files and "orphan.md" in files


def test_migration_splits_the_single_json_into_lane_folders(tmp_path, root):
    legacy = tmp_path / "old-canvas.json"
    legacy.write_text(json.dumps({"version": 1, "lanes": {
        "magnus": {"plan": {"id": "plan", "kind": "mermaid", "content": "graph TD; A-->B",
                            "at": [10, 20]},
                   "ink-0": {"id": "ink-0", "kind": "ink", "content": "<svg></svg>"}},
        "atlas": {"notes": {"id": "notes", "kind": "markdown", "content": "# N"}}},
        "geometry": {"atlas": {"notes": {"x": 3, "y": 4, "w": 10, "h": 10}}}}), encoding="utf-8")
    out = fs.migrate(legacy, root)
    assert out and out["frames"] == 3                               # AC12: no frame lost
    assert (root / "magnus" / "plan.mmd").read_text() == "graph TD; A-->B"
    assert (root / "magnus" / "ink-0.ink.svg").exists()
    assert (root / "atlas" / "notes.md").exists()
    assert not legacy.exists() and legacy.with_name(legacy.name + ".migrated").exists()
    lanes, _, _ = fs.FolderStore(root).load()
    assert lanes["magnus"]["plan"]["at"] == [10, 20] and lanes["atlas"]["notes"]["at"] == [3, 4]
    # A lane that already has frames drawn the new way is never overwritten — and it does not stop
    # the OTHER lanes from migrating (caught live: one lane's early file blocked the whole upgrade).
    legacy.write_text(json.dumps({"lanes": {
        "magnus": {"plan": {"id": "plan", "kind": "mermaid", "content": "OLD"}},
        "orion": {"o": {"id": "o", "kind": "markdown", "content": "# O"}}}}), encoding="utf-8")
    again = fs.migrate(legacy, root)
    assert again["skipped"] == ["magnus"] and again["lanes"] == {"orion": 1}
    assert (root / "magnus" / "plan.mmd").read_text() == "graph TD; A-->B"
    assert (root / "orion" / "o.md").exists()
