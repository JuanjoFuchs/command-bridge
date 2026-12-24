"""scripts/orb_on_check.py against made-up timing logs: no server, no model."""
import importlib.util
import json
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("orb_on_check", Path(__file__).resolve().parents[1] / "scripts" / "orb_on_check.py")
assert SPEC and SPEC.loader
occ = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(occ)


def at(s: int) -> str:
    return f"2026-01-05T10:00:{s:02d}.000-05:00"


def log(*rows):
    return [{"wall": at(t), "stage": stage, **f} for t, stage, f in rows]


HELD = [(1, "lane_held", {"clip": "c1", "lane": "magnus"}), (2, "undelivered_queued", {"clip": "c2", "lane": "magnus"}),
        (3, "clip_edited", {"clip": "c1"}), (4, "lane_held", {"clip": "gone"}), (5, "clip_retracted", {"clips": ["gone"]}),
        (10, "channel", {"open": False, "was_open": True}), (20, "channel", {"open": True, "was_open": False})]
GOOD = [(21, "clip_sent", {"id": "c1"}), (22, "clip_sent", {"id": "c2"}), (25, "played", {"clip": "c1"}),
        (28, "played", {"clip": "c2"}), (30, "utterance_end", {})]


def test_held_clips_sent_at_once_prepared_and_heard_pass():
    out = occ.check(log(*HELD, *GOOD))
    assert out["ok"], out
    assert out["held"] == ["c1", "c2"], "a retracted clip was never held at the orb"
    assert out["edited_while_held"] == ["c1"] and out["gaps_s"] == {"c1": 1.0, "c2": 2.0}
    assert out["he_spoke_after_s"] == 10.0


def test_a_clip_sent_only_after_he_spoke_fails():
    rows = [r for r in GOOD if r[2].get("id") != "c2"] + [(31, "clip_sent", {"id": "c2"}), (32, "played", {"clip": "c2"})]
    out = occ.check(log(*HELD, *sorted(rows)))
    assert not out["ok"] and any("after he spoke" in f for f in out["fails"]), out


def test_a_synthesis_after_the_orb_fails():
    out = occ.check(log(*HELD, (21, "synthesized", {}), *GOOD))       # in the log's order: after the orb, before the sends
    assert not out["ok"] and any("prepared ahead" in f for f in out["fails"]), out


def test_a_held_clip_never_sent_or_unheard_fails():
    out = occ.check(log(*HELD, (21, "clip_sent", {"id": "c1"}), (25, "played", {"clip": "c1"})))
    assert any("never sent" in f for f in out["fails"]), out
    out = occ.check(log(*HELD, (21, "clip_sent", {"id": "c1"}), (22, "clip_sent", {"id": "c2"}), (25, "played", {"clip": "c1"})))
    assert any("no played receipt" in f for f in out["fails"]), out


def test_sent_newest_first_fails():
    out = occ.check(log(*HELD, (21, "clip_sent", {"id": "c2"}), (22, "clip_sent", {"id": "c1"}),
                        (25, "played", {"clip": "c1"}), (26, "played", {"clip": "c2"})))
    assert any("oldest first" in f for f in out["fails"]), out


def test_nothing_held_is_not_a_pass_and_no_orb_is_its_own_code():
    out = occ.check(log((20, "channel", {"open": True, "was_open": False})))
    assert not out["ok"] and out["fails"] == ["nothing was held when the orb came on"]
    assert occ.check(log((1, "lane_held", {"clip": "c1"})))["code"] == "no_orb_on"


def test_at_picks_the_first_orb_on_after_it_and_a_clip_sent_before_it_is_not_held():
    rows = log(*HELD, *GOOD, (40, "channel", {"open": False, "was_open": True}), (50, "channel", {"open": True, "was_open": False}))
    assert occ.check(rows)["fails"] == ["nothing was held when the orb came on"], "the last orb-on found c1 and c2 already sent"
    assert occ.check(rows, at=occ.wall({"wall": at(15)}))["ok"]


def test_the_log_is_read_from_disk_keeping_only_its_stages(tmp_path):
    p = tmp_path / "s.timing.jsonl"
    lines = [json.dumps(r) for r in log(*HELD, *GOOD)] + ['{"stage": "usage", "wall": "x"}', "not json"]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rows = occ.rows_of(str(p))
    assert all(r["stage"] in occ.STAGES for r in rows) and occ.check(rows)["ok"]


def test_held_is_this_server_runs_restore_map_and_later_holds_not_older_runs():
    """As a long log reads: lane_held from earlier runs that no boot ever cleared, a restart in the
    window, and a restore that names its clips as a map {lane: [clips]}. Only this run's restore and what was held
    after it count; a lane name is never a clip."""
    rows = log(*[(t, "lane_held", {"clip": f"old-{t}", "lane": "rigel"}) for t in range(0, 5)],   # older runs
               (6, "undelivered_restored", {"ids": {"magnus": ["stale"]}, "server_boot": "b1"}),
               (7, "startup_done", {"server_boot": "b1"}),
               (8, "lane_held", {"clip": "lost-in-restart", "lane": "vela"}),
               (11, "undelivered_restored", {"ids": {"magnus": ["c1"], "vela": ["c2"]}, "server_boot": "b2"}),
               (12, "startup_done", {"server_boot": "b2"}),
               (13, "lane_held", {"clip": "c3", "lane": "magnus"}),
               (20, "channel", {"open": True, "was_open": False}),
               (21, "clip_sent", {"id": "c1"}), (22, "clip_sent", {"id": "c2"}), (23, "clip_sent", {"id": "c3"}),
               (25, "played", {"clip": "c1"}), (26, "played", {"clip": "c2"}), (27, "played", {"clip": "c3"}),
               (30, "utterance_end", {}))
    out = occ.check(rows)
    assert out["held"] == ["c1", "c2", "c3"], out
    assert out["ok"], out
    assert occ.restored_ids({"ids": ["x", "y"]}) == ["x", "y"], "a plain list still reads"
