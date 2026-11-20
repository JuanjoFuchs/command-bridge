"""Spec 055: one registry entry per lane, so dead panes stop costing a read every 2 s.

On 2026-10-15 the fleet registry held 160 files for 8 live lanes: every relaunch into a new herdr
pane wrote a new per-pane file and nothing ever removed the old one. A lane runs in one pane at a
time, so the newest registration for a lane supersedes every older one.

Superseded entries are ARCHIVED to `<registry>/../past`, not deleted (magnus, 2026-11-17 15:39): `history` finds a
lane's past sessions through them, and the board never reads them.
"""
import json

from command_bridge import fleet, lane_history


def _reg(d, pane, lane, at, session=None):
    (d / f"{pane.replace(':', '_')}.json").write_text(json.dumps(
        {"pane": pane, "lane": lane, "harness": "claude-code", "log_path": f"/logs/{lane}.jsonl",
         "session_id": session or f"s-{pane.replace(':', '')}", "registered_at": at}), encoding="utf-8")


def _dirs(tmp_path, monkeypatch):
    panes = tmp_path / "panes"
    panes.mkdir()
    monkeypatch.setattr(fleet.config, "fleet_registry_dir", lambda: str(panes))
    return panes, tmp_path / "past"


def test_prune_keeps_the_newest_entry_per_lane_and_archives_the_rest(tmp_path, monkeypatch):
    panes, past = _dirs(tmp_path, monkeypatch)
    _reg(panes, "w6:p1", "vega", "2026-10-10T09:00:00")
    _reg(panes, "w8:p3", "vega", "2026-10-13T09:00:00")
    _reg(panes, "wA:p4", "vega", "2026-10-15T09:00:00")
    _reg(panes, "wA:p5", "kepler", "2026-10-15T09:00:00")
    (panes / "shot.png").write_bytes(b"\x89PNG")                    # not a registry file: untouched
    out = fleet.prune_registry()
    assert sorted(p.name for p in panes.iterdir()) == ["shot.png", "wA_p4.json", "wA_p5.json"]
    assert out["kept"] == 2 and sorted(out["removed"]) == ["w6_p1.json", "w8_p3.json"]
    assert sorted(p.name for p in past.iterdir()) == ["vega-s-w6p1.json", "vega-s-w8p3.json"]


def test_registering_a_lane_supersedes_its_older_panes(tmp_path, monkeypatch):
    panes, past = _dirs(tmp_path, monkeypatch)
    _reg(panes, "w8:p3", "vega", "2026-10-13T09:00:00")
    _reg(panes, "w8:p4", "kepler", "2026-10-13T09:00:00")
    monkeypatch.setattr(fleet, "_resolve_claude_log", lambda c, s: "/logs/vega.jsonl")
    fleet.register_lane(pane="wA:p4", lane="vega", session="s1", harness="claude-code")
    assert sorted(p.name for p in panes.iterdir()) == ["w8_p4.json", "wA_p4.json"]
    assert [p.name for p in past.iterdir()] == ["vega-s-w8p3.json"]


def test_the_board_never_reads_the_archive_and_history_does(tmp_path, monkeypatch):
    panes, _past = _dirs(tmp_path, monkeypatch)
    _reg(panes, "w8:p3", "vega", "2026-10-13T09:00:00", session="old")
    _reg(panes, "wA:p4", "vega", "2026-10-15T09:00:00", session="new")
    fleet.prune_registry()
    assert [r["session_id"] for r in fleet._load_registry()] == ["new"]
    logs = {"old": tmp_path / "old.jsonl", "new": tmp_path / "new.jsonl"}
    for p in logs.values():
        p.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(fleet, "_resolve_claude_log", lambda c, s: str(logs[s]) if s in logs else None)
    for f in list(panes.glob("*.json")) + list((tmp_path / "past").glob("*.json")):
        rec = json.loads(f.read_text(encoding="utf-8"))
        rec["log_path"] = None
        f.write_text(json.dumps(rec), encoding="utf-8")
    found = {s["session_id"] for s in lane_history.lane_sessions("vega", config_dirs=[])}
    assert found == {"old", "new"}
