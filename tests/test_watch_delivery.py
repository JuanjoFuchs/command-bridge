"""A watch whose result cannot reach the agent must not take its lane, and a watch that takes a lane says so.

A `watch` folded into another command, its output sent to /dev/null, would supersede the agent's real background watch.
Two guards in the tool:
- `watch --background` refuses when its stdout is a device (the null device, a console) rather than a file or a pipe
  the harness reads. Refused before anything is asked of the server, so the live watch keeps its lane.
- a watch that takes over a lane from a live watch carries `took_over` in its result, naming the watch it replaced.
"""
import argparse
import os
import tempfile

from command_bridge import cli


def _args(**kw):
    ns = argparse.Namespace(session="t", since=-1, timeout=None, force=False, all_turns=False, lane=None)
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


def test_stdout_kind_tells_a_file_and_a_pipe_from_the_null_device():
    with open(os.devnull, "w") as null:
        assert cli._stdout_kind(null.fileno()) == "device"
    with tempfile.TemporaryFile() as fh:
        assert cli._stdout_kind(fh.fileno()) == "file"
    r, w = os.pipe()
    try:
        assert cli._stdout_kind(w) == "pipe"
    finally:
        os.close(r)
        os.close(w)


def test_stdout_kind_is_unknown_for_a_stream_with_no_descriptor(monkeypatch):
    """An in-process stream (a test's capture) has no descriptor to judge, so it is never refused."""
    import io
    monkeypatch.setattr(cli.sys, "stdout", io.StringIO())
    assert cli._stdout_kind() == "unknown"


def test_a_background_watch_into_the_null_device_is_refused_before_it_takes_the_lane(monkeypatch):
    asked: list = []
    monkeypatch.setattr(cli, "_request", lambda *a, **k: asked.append(a) or {})
    monkeypatch.setattr(cli, "_stdout_kind", lambda fd=None: "device")
    monkeypatch.setattr(cli.store, "watch", lambda _s, cursor, **k: ([], cursor))
    # (a short ceiling, so a watch that is NOT refused returns at once and fails here, instead of waiting the idle cap)
    out = cli.cmd_watch(_args(lane="mizar", background=True, timeout=0.01))
    assert out.get("code") == "undeliverable_background", out
    assert out["finished"] is False and "next" not in out, "nothing to run until it is run where its output lands"
    assert "--background" in out["remedy"] and "mizar" in out["remedy"], out
    assert asked == [], "refused before the server is asked, so the live watch keeps its lane"


def test_a_background_watch_into_a_file_or_pipe_is_not_refused(monkeypatch):
    monkeypatch.setattr(cli, "_request", lambda *a, **k: {
        "running": True, "watching_lanes": [], "lane": "mizar", "clients": 1, "consumed_cursor": -1})
    monkeypatch.setattr(cli.store, "watch", lambda _s, cursor, **k: ([], cursor))
    for kind in ("file", "pipe", "unknown"):
        monkeypatch.setattr(cli, "_stdout_kind", lambda fd=None, k=kind: k)
        out = cli.cmd_watch(_args(lane="mizar", background=True, timeout=0.01))
        assert out.get("code") != "undeliverable_background", (kind, out)


def test_a_foreground_watch_is_not_judged_by_its_stdout(monkeypatch):
    """A foreground watch's output comes back with the call; a person at a console reads it there."""
    monkeypatch.setattr(cli, "_request", lambda *a, **k: {
        "running": True, "watching_lanes": [], "lane": "mizar", "clients": 1, "consumed_cursor": -1})
    monkeypatch.setattr(cli.store, "watch", lambda _s, cursor, **k: ([], cursor))
    monkeypatch.setattr(cli, "_stdout_kind", lambda fd=None: "device")
    out = cli.cmd_watch(_args(lane="mizar", timeout=0.01))
    assert out.get("code") != "undeliverable_background", out


def test_a_watch_that_takes_over_a_live_watch_says_so(monkeypatch):
    monkeypatch.setattr(cli, "_request", lambda *a, **k: {
        "running": True, "watch_open": True, "watching_lanes": ["mizar"], "lane": "mizar", "clients": 1,
        "consumed_cursor": -1, "lane_watch_ids": {"mizar": "the-real-one"}})
    monkeypatch.setattr(cli.store, "watch", lambda _s, cursor, **k: ([], cursor))
    out = cli.cmd_watch(_args(lane="mizar", timeout=0.01))
    took = out.get("took_over")
    assert took and took["watch_id"] == "the-real-one", out
    assert "superseded" in took["note"], took


def test_a_watch_on_a_free_lane_says_nothing_about_taking_over(monkeypatch):
    monkeypatch.setattr(cli, "_request", lambda *a, **k: {
        "running": True, "watching_lanes": ["vela"], "lane": "mizar", "clients": 1, "consumed_cursor": -1,
        "lane_watch_ids": {"vela": "vela-watch"}})
    monkeypatch.setattr(cli.store, "watch", lambda _s, cursor, **k: ([], cursor))
    out = cli.cmd_watch(_args(lane="mizar", timeout=0.01))
    assert "took_over" not in out, out
