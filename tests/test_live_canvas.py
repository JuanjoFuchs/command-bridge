"""A live frame folder on the canvas: found as a frame, re-sent when its data or page changes, its files served.

JJ: "the frame itself should be self-contained into a single thing." The folder `<id>.live/` is one
frame of kind `live`; its record carries the page's URL (cache-busted by the page's bytes), the data and its version.
Its own web files are served under /canvas/live/<lane>/<id>/..., never its manifest, data or scripts, with a CSP that
gives the page no network: the channel is the only way out. Light: the store and the watcher scan with an explicit
clock, no server, no browser.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from command_bridge import live
from command_bridge.canvas import folder as fs
from command_bridge.canvas import watcher as wmod


def _folder(lane: Path, fid: str = "ant", version: int = 3) -> Path:
    f = lane / f"{fid}.live"
    f.mkdir(parents=True)
    (f / live.MANIFEST).write_text(json.dumps({"page": "index.html", "size": [900, 600],
                                               "actions": {"refresh": {"argv": ["{python}", "fetch.py"]}}}),
                                   encoding="utf-8")
    (f / "index.html").write_text("<p>chart</p><script src='chart.js'></script>", encoding="utf-8")
    (f / "chart.js").write_text("// draws", encoding="utf-8")
    (f / "fetch.py").write_text("print('{}')", encoding="utf-8")
    (f / live.DATA).write_text(json.dumps({"version": version, "data": {"price": 10}}), encoding="utf-8")
    return f


def test_the_folder_is_one_frame_whose_record_carries_page_data_and_version(tmp_path):
    folder = _folder(tmp_path / "rigel")
    got = fs.read_frame(folder, "rigel")
    assert got is not None
    frame, _ = got
    assert frame["id"] == "ant" and frame["kind"] == "live" and frame["file"] == "ant.live"
    c = json.loads(frame["content"])
    assert c["src"].startswith("/canvas/live/rigel/ant/index.html?v=")
    assert c["data"] == {"price": 10} and c["version"] == 3 and c["size"] == [900, 600]


def test_a_folder_without_a_manifest_or_a_file_named_live_is_not_a_frame(tmp_path):
    lane = tmp_path / "rigel"
    (lane / "half.live").mkdir(parents=True)
    (lane / "file.live").write_text("x", encoding="utf-8")
    assert fs.read_frame(lane / "half.live", "rigel") is None
    assert fs.read_frame(lane / "file.live", "rigel") is None


def test_the_store_loads_it_with_the_lanes_other_frames(tmp_path):
    _folder(tmp_path / "rigel")
    (tmp_path / "rigel" / "notes.md").write_text("# n", encoding="utf-8")
    lanes, _, _ = fs.FolderStore(tmp_path).load()
    assert sorted(lanes["rigel"]) == ["ant", "notes"] and lanes["rigel"]["ant"]["kind"] == "live"


def _scan_until(w, now):
    for t in (now, now + 0.2, now + 0.4):
        w.scan(t)


def _write_later(path: Path, text: str) -> None:
    """Write a live frame's file and date it a second after the newest one in its folder, as a later refresh or edit
    is. The watcher compares the folder's newest mtime and total size, so a same-size write in one tick of the clock
    (a Windows runner's is coarse) would read as no change."""
    newest = max(p.stat().st_mtime_ns for p in path.parent.iterdir() if p.is_file())
    path.write_text(text, encoding="utf-8")
    t = max(path.stat().st_mtime_ns, newest + 1_000_000_000)
    os.utime(path, ns=(t, t))


def test_new_data_re_sends_the_frame_and_a_page_edit_does_too(tmp_path):
    folder = _folder(tmp_path / "rigel")
    store = fs.FolderStore(tmp_path)
    got: list[dict] = []
    w = wmod.Watcher(store, lambda lane, f: got.append(f), lambda *a: None)
    store.load()
    w.scan(0.0)                                         # seeds
    _write_later(folder / live.DATA, json.dumps({"version": 4, "data": {"price": 11}}))   # the same size as version 3's
    _scan_until(w, 1.0)
    assert [json.loads(f["content"])["version"] for f in got] == [4]
    _write_later(folder / "index.html", "<p>chart v2</p>")
    _scan_until(w, 2.0)
    assert len(got) == 2 and json.loads(got[1]["content"])["src"] != json.loads(got[0]["content"])["src"]


def test_removing_the_folder_removes_the_frame(tmp_path):
    import shutil
    folder = _folder(tmp_path / "rigel")
    store = fs.FolderStore(tmp_path)
    gone: list[str] = []
    w = wmod.Watcher(store, lambda *a: None, lambda lane, fid, name: gone.append(fid))
    store.load()
    w.scan(0.0)
    shutil.rmtree(folder)
    _scan_until(w, 1.0)
    assert gone == ["ant"]


def test_only_its_web_files_are_served(tmp_path):
    folder = _folder(tmp_path / "rigel")
    assert live.served_file(folder, "index.html") == folder.resolve() / "index.html"
    assert live.served_file(folder, "chart.js") is not None
    for bad in ("../x.html", "live.json", "data.json", "fetch.py", "C:/Windows/win.ini", "/etc/passwd", "nope.js"):
        assert live.served_file(folder, bad) is None, bad


def test_the_page_is_served_with_cbs_key_kit_and_its_other_files_as_they_are(tmp_path):
    # vela 12:43: Left/Right must still step the canvas with focus inside a live frame. CB adds its own small script to
    # the frame's PAGE as it serves it (as ANIM_DRIVER is added to an animation): it forwards those two keys only.
    folder = _folder(tmp_path / "rigel")
    page = live.served_bytes(folder, folder.resolve() / "index.html")
    assert page.startswith(b"<p>chart</p>") and live.LIVE_KIT.encode("utf-8") in page
    assert live.served_bytes(folder, folder.resolve() / "chart.js") == b"// draws"


def test_the_kit_forwards_only_the_step_keys_and_never_while_typing():
    kit = live.LIVE_KIT
    assert "cb-live-key" in kit and "ArrowLeft" in kit and "ArrowRight" in kit
    for guard in ("INPUT", "TEXTAREA", "SELECT", "isContentEditable", "ctrlKey", "altKey", "metaKey", "shiftKey", "repeat"):
        assert guard in kit, guard


def test_the_page_gets_no_network():
    csp = live.PAGE_CSP
    assert "connect-src 'none'" in csp and "default-src 'self'" in csp and "form-action 'none'" in csp
    # vela 13:05: no eval. data.json is the one file not pinned, so code compiled from it could run in the box.
    assert "unsafe-eval" not in csp and "wasm-unsafe-eval" not in csp


def test_doctor_counts_it_as_a_frame_not_an_unknown(tmp_path):
    _folder(tmp_path / "rigel")
    rep = fs.doctor(tmp_path, "rigel")
    lane = rep["lanes"].get("rigel") or {}
    assert "unknown" not in lane and "ant.live" in (lane.get("orphan") or [])
