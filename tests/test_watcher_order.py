"""Frames saved together reach the canvas oldest first, whatever order the folder lists them in.

The server stamps a frame as it arrives, and opening a lane lands on the latest stamp. Linux lists a folder newest first
or in hash order, so the frame drawn first was stamped last and his canvas opened on it (canvasstays L11).
"""
import os

import pytest

from command_bridge.canvas import folder as fs
from command_bridge.canvas import watcher as wmod


@pytest.mark.parametrize("names", [("large", "wee"), ("wee", "large")])
@pytest.mark.parametrize("flip", [False, True])
def test_the_last_saved_frame_arrives_last(tmp_path, monkeypatch, names, flip):
    store = fs.FolderStore(tmp_path)
    folder = store.lane_dir("tiny")
    folder.mkdir(parents=True)
    got: list[str] = []
    w = wmod.Watcher(store, lambda lane, f: got.append(f["id"]), lambda *a: None)
    w.scan(now=0.0)
    for i, name in enumerate(names):
        path = folder / f"{name}.html"
        path.write_text(f"<p>{name}</p>", encoding="utf-8")
        os.utime(path, ns=(1_800_000_000_000_000_000 + i, 1_800_000_000_000_000_000 + i * 1_000_000))
    listing = w._listing
    monkeypatch.setattr(w, "_listing", lambda: dict(sorted(listing().items(), reverse=flip)))
    w.scan(now=1.0)
    w.scan(now=1.0 + wmod.SETTLE + 1)
    assert got == list(names)
