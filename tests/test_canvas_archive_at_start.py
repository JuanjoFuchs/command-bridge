"""The canvas archive runs on its own at every serve start: no schedule, no agent, never in serving's way.

JJ, 2026-11-18 12:39:04-14 (via magnus): *"I think we should run it on startup."* · *"something that Command Bridge should
just run as part of its startup procedures, without the need for an agent to spend inference on it."* vela, 12:41: code,
no schtasks, never blocks serving, stamp what it archived.

The archive itself (what moves, what never does) is tests/test_canvas_archive.py's; here only the start: that a real serve
runs it, a built app never does, serving doesn't wait for it, and the timing log says what it moved or why it couldn't.
Everything on a temp sessions folder (COMMAND_BRIDGE_DIR), never the live one.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import types
from pathlib import Path
from typing import Any, cast

import pytest

from command_bridge import server, timing
from command_bridge.canvas import folder as fs

DAY = 24 * 3600.0


@pytest.fixture(autouse=True)
def _sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_CANVAS_FRAME_MAX_AGE_H", "24")
    return tmp_path


def frame(tmp_path: Path, name: str, age_s: float = 0.0, lane: str = "magnus", session: str = "main") -> Path:
    p = tmp_path / f"{session}.canvas" / lane / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# %s" % name, encoding="utf-8")
    if age_s:
        then = time.time() - age_s
        os.utime(p, (then, then))
    return p


def stamps(session: str = "main", stage: str | None = None) -> list[dict]:
    return [r for r in timing.read(session) if stage is None or r.get("stage") == stage]


def app_of(port: int | None, first: str, *more: str) -> dict:
    """The two keys the start hook reads: the port (None: a built app) and the state, a hub when it hosts more than one."""
    sessions = [first, *more]
    hub = types.SimpleNamespace(sessions={s: types.SimpleNamespace(session=s) for s in sessions}) if more else None
    return {"port": port, "state": types.SimpleNamespace(session=first, hub=hub)}


# ---- what it does, and what it says --------------------------------------------------------------

def test_it_moves_the_old_frames_and_stamps_what_it_moved(tmp_path):
    frame(tmp_path, "old.md", age_s=2 * DAY)
    frame(tmp_path, "fresh.md")
    out = server.archive_canvas_at_start("main")
    assert out is not None and out["moved"] == 1
    assert not (tmp_path / "main.canvas" / "magnus" / "old.md").exists()
    assert (tmp_path / "main.canvas" / "magnus" / "fresh.md").exists()
    [s] = stamps(stage="canvas_archived")
    assert s["moved"] == 1 and s["lanes"] == {"magnus": ["old.md"]}


def test_nothing_old_is_still_stamped_so_the_log_says_it_ran(tmp_path):
    frame(tmp_path, "fresh.md")
    server.archive_canvas_at_start("main")
    [s] = stamps(stage="canvas_archived")
    assert s["moved"] == 0 and s["lanes"] == {}


def test_no_canvas_folder_yet_is_nothing_to_do_and_no_stamp(tmp_path):
    assert server.archive_canvas_at_start("main") is None
    assert stamps(stage="canvas_archived") == [] and stamps(stage="canvas_archive_failed") == []


def test_a_failure_is_stamped_and_never_raised(tmp_path, monkeypatch):
    frame(tmp_path, "old.md", age_s=2 * DAY)

    def boom(*_a, **_k):
        raise PermissionError("held open")
    monkeypatch.setattr(fs, "archive", boom)
    assert server.archive_canvas_at_start("main") is None
    [s] = stamps(stage="canvas_archive_failed")
    assert "PermissionError" in s["error"] and "held open" in s["error"]


# ---- when it runs ---------------------------------------------------------------------------------

def test_the_start_hook_is_registered():
    app = server.build_app(session="archive-start-test", token="t")
    assert server._archive_canvas_on_start in app.on_startup


def test_a_built_app_never_archives(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(server, "archive_canvas_at_start", lambda s: ran.append(s))

    async def run():
        app = app_of(None, "main")
        await server._archive_canvas_on_start(cast(Any, app))
        await asyncio.sleep(0.05)
        return app
    app = asyncio.run(run())
    assert ran == [] and "canvas_archive_task" not in app


def test_a_real_serve_does_not_wait_for_it(tmp_path, monkeypatch):
    gate, ran = threading.Event(), []

    def slow(session):
        gate.wait(5)
        ran.append(session)
    monkeypatch.setattr(server, "archive_canvas_at_start", slow)

    async def run():
        app = app_of(8765, "main")
        t0 = time.monotonic()
        await server._archive_canvas_on_start(cast(Any, app))
        took = time.monotonic() - t0
        assert ran == []                 # serving went on: the archive is still running
        gate.set()
        await asyncio.wait_for(app["canvas_archive_task"], 5)
        return took
    took = asyncio.run(run())
    assert took < 0.5 and ran == ["main"]


def test_every_hosted_session_gets_its_own(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(server, "archive_canvas_at_start", lambda s: ran.append(s))

    async def run():
        app = app_of(8765, "main", "other")
        await server._archive_canvas_on_start(cast(Any, app))
        await asyncio.wait_for(app["canvas_archive_task"], 5)
    asyncio.run(run())
    assert sorted(ran) == ["main", "other"]


def test_a_stamped_record_is_one_json_line(tmp_path):
    frame(tmp_path, "old.md", age_s=2 * DAY)
    server.archive_canvas_at_start("main")
    lines = Path(timing.path("main")).read_text(encoding="utf-8").splitlines()
    assert any(json.loads(ln).get("stage") == "canvas_archived" for ln in lines)
