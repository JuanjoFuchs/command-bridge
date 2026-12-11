"""Clips said to nobody are visible by id, their restore is stamped, and a slow restart never discards them.

procyon's trace, 2026-11-14 19:15 (vela): magnus's clip looked lost after the 19:13 restart because the held list was
empty, but it had gone to the UNDELIVERED queue (no page connected) and survived; status showed that queue only as a
count, so "did my clip survive" could not be answered by id. Reading the restore, a second risk: the held file was
discarded as stale after 120 s, silently, while a restart may take up to the restart mark (cli.RESTART_MARK_S, 180 s).
"""
import asyncio
import json
import os
import pickle
import time

from command_bridge import cli, server, timing


def _clip(cid: str, lane: str, at: float | None = None) -> dict:
    return {"header": {"id": cid, "lane": lane, "text": "done"}, "pcm": b"\x00\x01",
            "at": time.time() if at is None else at, "lane": lane}


def _rows(session: str, stage: str) -> list[dict]:
    try:
        with open(timing.path(session), encoding="utf-8") as f:
            return [r for r in map(json.loads, f) if r["stage"] == stage]
    except FileNotFoundError:
        return []


def test_status_names_the_undelivered_clips_per_lane_oldest_first(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("dev", "tok", True)
    st.undelivered = [_clip("u1", "magnus"), _clip("u2", "vela"), _clip("u3", "magnus")]
    snap = st.snapshot()
    assert snap["undelivered"] == 3
    assert snap["undelivered_ids"] == {"magnus": ["u1", "u3"], "vela": ["u2"]}


def test_a_restore_stamps_the_ids_it_brought_back(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("dev", "tok", True)
    st.undelivered = [_clip("u1", "magnus"), _clip("u2", "vela")]
    server._persist_held(st)
    fresh = server.TunnelState("dev", "tok", True)
    asyncio.run(server._restore_held_on_startup({"state": fresh}))
    [row] = _rows("dev", "undelivered_restored")
    assert row["ids"] == {"magnus": ["u1"], "vela": ["u2"]} and row["count"] == 2


def _aged_file(seconds_old: float) -> None:
    os.makedirs(server.config.session_dir(), exist_ok=True)
    with open(server._held_path("dev"), "wb") as fh:
        pickle.dump({"saved_at": time.time() - seconds_old, "lane_held": {"atlas": [_clip("h1", "atlas")]},
                     "undelivered": [_clip("u1", "magnus")]}, fh)


def test_a_restart_slower_than_two_minutes_still_restores(monkeypatch, tmp_path):
    """150 s: past the old 120 s window, inside the restart mark. A start that loads the models can take this long."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    assert cli.RESTART_MARK_S > 150
    _aged_file(150)
    fresh = server.TunnelState("dev", "tok", True)
    asyncio.run(server._restore_held_on_startup({"state": fresh}))
    assert [c["header"]["id"] for c in fresh.undelivered] == ["u1"]
    assert fresh.lane_held["atlas"][0]["header"]["id"] == "h1"
    assert not _rows("dev", "held_file_discarded_stale")


def test_a_file_past_the_restart_mark_is_restored_held_for_review_and_says_what_it_held(monkeypatch, tmp_path):
    """vela, ruling the open edge (JJ, "I don't want a expiration"): the file used
    to be dropped whole. Mutation: put the early return back, or keep the chain mark, or skip the wake, and this goes
    red."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    os.makedirs(server.config.session_dir(), exist_ok=True)
    chained = dict(_clip("h2", "magnus"), chain=True)          # was queued to follow on a receipt
    with open(server._held_path("dev"), "wb") as fh:
        pickle.dump({"saved_at": time.time() - (cli.RESTART_MARK_S + 60),
                     "lane_held": {"atlas": [_clip("h1", "atlas")], "magnus": [chained]},
                     "undelivered": [_clip("u1", "vela")]}, fh)
    fresh = server.TunnelState("dev", "tok", True)
    fresh.lanes.add("atlas")
    fresh.lanes.add("vela")
    asyncio.run(server._restore_held_on_startup({"state": fresh}))
    assert [c["header"]["id"] for c in fresh.undelivered] == ["u1"]
    assert fresh.lane_held["atlas"][0]["header"]["id"] == "h1"
    assert not fresh.lane_held["magnus"][0].get("chain"), "held for review, not queued to play"
    assert not os.path.exists(server._held_path("dev"))
    [row] = _rows("dev", "held_file_restored_stale")
    assert row["limit_s"] == cli.RESTART_MARK_S and row["age_s"] >= cli.RESTART_MARK_S
    assert row["lane_held_ids"] == {"atlas": ["h1"], "magnus": ["h2"]} and row["undelivered_ids"] == {"vela": ["u1"]}
    woken = {ln: [a for a in q if a.get("kind") == "clips_waiting"] for ln, q in fresh.lane_alerts.items()}
    for ln, cid in (("atlas", "h1"), ("magnus", "h2"), ("vela", "u1")):
        [a] = woken[ln]
        assert a["state"] == "restored" and [c["id"] for c in a["clips"]] == [cid]
        assert a["kind"] in server.alerts_mod.WAKE_KINDS and f"release --lane {ln}" in a["next"]
