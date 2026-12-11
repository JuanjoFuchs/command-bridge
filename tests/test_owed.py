"""Spec 069: what a lead lane owes him. The pure count, the ledger on disk, and the frames that can be owed."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from command_bridge import owed

L = "lead"
T0 = 1000.0


def base(frames=(), at=T0):
    return {"k": "baseline", "lane": L, "frames": frames if isinstance(frames, dict) else list(frames), "at": at}


def kinds(items):
    return [(i["kind"], i["id"], i["state"]) for i in items]


# ---- frames ---------------------------------------------------------------------------------------------------------

def test_frame_on_the_lane_at_baseline_is_not_owed():
    assert owed.count([base(["old"])], L, {"old": T0 - 50}, T0 + 10) == []


def test_frame_written_after_baseline_is_owed_until_a_point_look():
    recs = [base()]
    assert kinds(owed.count(recs, L, {"new": T0 + 5}, T0 + 10)) == [("frame", "new", "open")]
    recs.append({"k": "shown", "lane": L, "frame": "new", "at": T0 + 6})
    assert owed.count(recs, L, {"new": T0 + 5}, T0 + 10) == []


def test_edit_after_show_counts_as_changed():
    recs = [base(), {"k": "shown", "lane": L, "frame": "f", "at": T0 + 6}]
    assert kinds(owed.count(recs, L, {"f": T0 + 7}, T0 + 10)) == [("changed", "f", "open")]


def test_a_baseline_frame_counts_as_shown_at_its_own_mtime_not_the_records_clock():
    """A file clock a hair ahead of the record's would otherwise read every frame on the lane as edited."""
    assert owed.count([base({"old": T0 + 0.4}, at=T0)], L, {"old": T0 + 0.4}, T0 + 10) == []


def test_changed_is_judged_by_content_not_mtime():
    recs = [base(), {"k": "shown", "lane": L, "frame": "f", "sha": "aa", "at": T0 + 2}]
    assert owed.count(recs, L, {"f": T0 + 5}, T0 + 10, sha_of=lambda _f: "aa") == [], "a re-copy of the same bytes"
    assert kinds(owed.count(recs, L, {"f": T0 + 5}, T0 + 10, sha_of=lambda _f: "bb")) == [("changed", "f", "open")]


def test_a_heard_say_show_keeps_the_content_he_saw():
    recs = [base(), {"k": "said", "clip": "c1", "lane": L, "answers": [], "show": "f", "sha": "aa", "at": T0 + 2},
            {"k": "played", "clip": "c1", "at": T0 + 3}]
    assert owed.count(recs, L, {"f": T0 + 5}, T0 + 10, sha_of=lambda _f: "aa") == []


def test_a_baseline_frame_touched_with_the_same_content_is_not_changed():
    assert owed.count([base({"f": [T0 - 5, "aa"]})], L, {"f": T0 + 5}, T0 + 10, sha_of=lambda _f: "aa") == []


def test_a_brief_from_before_the_baseline_still_counts():
    assert kinds(owed.count([brief(3, T0 - 50), base()], L, {}, T0 + 10)) == [("brief", "b3", "open")]


def test_baseline_frame_edited_later_counts_as_changed():
    assert kinds(owed.count([base(["f"])], L, {"f": T0 + 1}, T0 + 10)) == [("changed", "f", "open")]


def test_say_show_closes_a_frame_only_once_he_heard_it():
    recs = [base(), {"k": "said", "clip": "c1", "lane": L, "answers": [], "show": "f", "at": T0 + 6}]
    assert kinds(owed.count(recs, L, {"f": T0 + 5}, T0 + 10)) == [("frame", "f", "pending")]
    assert owed.count(recs, L, {"f": T0 + 5}, T0 + 10)[0]["clip"] == "c1"
    heard = recs + [{"k": "played", "clip": "c1", "at": T0 + 8}]
    assert owed.count(heard, L, {"f": T0 + 5}, T0 + 10) == []
    cut = recs + [{"k": "unheard", "clip": "c1", "at": T0 + 8}]
    assert kinds(owed.count(cut, L, {"f": T0 + 5}, T0 + 10)) == [("frame", "f", "open")]


def test_a_show_on_another_lane_does_not_count():
    recs = [base(), {"k": "shown", "lane": "other", "frame": "f", "at": T0 + 6}]
    assert kinds(owed.count(recs, L, {"f": T0 + 5}, T0 + 10)) == [("frame", "f", "open")]


# ---- briefs ---------------------------------------------------------------------------------------------------------

def brief(n, at, sender="worker"):
    return {"k": "brief", "id": n, "lane": L, "from": sender, "at": at}


def test_brief_is_owed_until_a_heard_answers():
    recs = [base(), brief(41, T0 + 1)]
    assert kinds(owed.count(recs, L, {}, T0 + 10)) == [("brief", "b41", "open")]
    recs.append({"k": "said", "clip": "c1", "lane": L, "answers": ["b41"], "at": T0 + 2})
    assert kinds(owed.count(recs, L, {}, T0 + 10)) == [("brief", "b41", "pending")]
    recs.append({"k": "played", "clip": "c1", "at": T0 + 3})
    assert owed.count(recs, L, {}, T0 + 10) == []


def test_a_cut_answer_leaves_the_brief_open():
    recs = [base(), brief(41, T0 + 1), {"k": "said", "clip": "c1", "lane": L, "answers": ["b41"], "at": T0 + 2},
            {"k": "unheard", "clip": "c1", "at": T0 + 3}]
    assert kinds(owed.count(recs, L, {}, T0 + 10)) == [("brief", "b41", "open")]


def shown_brief(copy_from="worker", copy_at=T0 + 2, brief_at=T0 + 1, heard=True):
    """A brief, a copy of a frame, and a say --show of that frame."""
    return [base(), brief(41, brief_at),
            {"k": "copied", "lane": L, "frame": "f", "from": copy_from, "at": copy_at},
            {"k": "said", "clip": "c1", "lane": L, "answers": [], "show": "f", "at": T0 + 3},
            *([{"k": "played", "clip": "c1", "at": T0 + 4}] if heard else [])]


def test_heard_show_of_a_frame_copied_from_the_sender_marks_the_brief_shown_and_keeps_it():
    items = owed.count(shown_brief(), L, {"f": T0 + 2}, T0 + 10)
    assert items == [{"kind": "brief", "id": "b41", "since": T0 + 1, "from": "worker", "shown": "f", "state": "open"}]


@pytest.mark.parametrize("kw", [{"copy_at": T0 + 0.5}, {"copy_from": "someone-else"}, {"heard": False}])
def test_no_shown_mark_for_an_earlier_copy_another_sender_or_an_unheard_show(kw):
    items = [i for i in owed.count(shown_brief(**kw), L, {"f": T0 + 2}, T0 + 10) if i["kind"] == "brief"]
    assert kinds(items) == [("brief", "b41", "open")] and "shown" not in items[0]


def test_a_brief_with_no_sender_is_never_marked_shown():
    recs = [base(), {"k": "brief", "id": 7, "lane": L, "at": T0 + 1},
            {"k": "copied", "lane": L, "frame": "f", "from": "worker", "at": T0 + 2},
            {"k": "said", "clip": "c1", "lane": L, "answers": [], "show": "f", "at": T0 + 3},
            {"k": "played", "clip": "c1", "at": T0 + 4}]
    items = owed.count(recs, L, {"f": T0 + 2}, T0 + 10)
    assert kinds(items) == [("brief", "b7", "open")] and "shown" not in items[0]


def _shown_by_definition(recs, brief_rec):
    """The rule for a brief's `shown`, written out the slow way: the first heard say --show, in ledger order, of a
    frame the brief's sender copied between the brief and that say."""
    fate = {}
    for r in recs:
        if r.get("k") in ("played", "unheard"):
            fate.setdefault(r["clip"], r["k"])
    sender, at = brief_rec.get("from"), brief_rec["at"]
    for s in recs:
        if s.get("k") != "said" or s.get("lane") != L or not s.get("show") or fate.get(s["clip"]) != "played":
            continue
        if sender and any(c.get("k") == "copied" and c.get("lane") == L and c["frame"] == s["show"]
                          and c["from"] == sender and at <= c["at"] <= s["at"] for c in recs):
            return s["show"]
    return None


def test_shown_matches_its_definition_on_random_ledgers():
    import random
    rng = random.Random(7)
    for _ in range(200):
        recs = [base()]
        for _ in range(rng.randint(0, 40)):
            at = T0 + rng.randint(0, 50)
            kind = rng.choice(["brief", "copied", "said", "played", "unheard"])
            frame, who = rng.choice("fgh"), rng.choice(["w1", "w2", None])
            n = len(recs)
            if kind == "brief":
                recs.append({"k": "brief", "id": n, "lane": L, "at": at, **({"from": who} if who else {})})
            elif kind == "copied":
                recs.append({"k": "copied", "lane": L, "frame": frame, "from": who or "w1", "at": at})
            elif kind == "said":
                recs.append({"k": "said", "clip": f"c{n}", "lane": L, "answers": [], "show": frame, "at": at})
            else:
                clips = [r["clip"] for r in recs if r.get("k") == "said"]
                if clips:
                    recs.append({"k": kind, "clip": rng.choice(clips), "at": at})
        got = {i["id"]: i.get("shown") for i in owed.count(recs, L, {}, T0 + 99) if i["kind"] == "brief"}
        want = {f"b{r['id']}": _shown_by_definition(recs, r) for r in recs if r.get("k") == "brief"}
        assert got == want, recs


def test_a_long_ledger_counts_in_a_fraction_of_a_second():
    """Tonight's live ledger: 1,042 open briefs, 207 heard shows, 155 copies. Matched shows against copies once per
    brief, the count took 2.6 s of CPU, and a lead's --answers or --show clip waited on it before it was spoken."""
    recs = [base()]
    for n in range(1042):
        recs.append(brief(n, T0 + n, sender=f"w{n % 9}"))
    for n in range(155):
        recs.append({"k": "copied", "lane": L, "frame": f"f{n}", "from": f"w{n % 9}", "at": T0 + 2000 + n})
    for n in range(207):
        recs += [{"k": "said", "clip": f"c{n}", "lane": L, "answers": [], "show": f"g{n}", "at": T0 + 3000 + n},
                 {"k": "played", "clip": f"c{n}", "at": T0 + 3000 + n}]
    t = time.process_time()
    items = owed.count(recs, L, {}, T0 + 9999)
    took = time.process_time() - t
    assert len(items) == 1042 and not any("shown" in i for i in items)
    assert took < 0.3, f"{took:.2f} s of CPU for one count"


def test_answers_on_another_lane_do_not_close():
    recs = [base(), brief(41, T0 + 1), {"k": "said", "clip": "c1", "lane": "other", "answers": ["b41"], "at": T0 + 2},
            {"k": "played", "clip": "c1", "at": T0 + 3}]
    assert kinds(owed.count(recs, L, {}, T0 + 10)) == [("brief", "b41", "open")]


# ---- questions ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,asks", [
    ("Is it done?", True), ("Wait, what? Go on.", True), ("Done.", False), ("", False), (None, False),
    ("what about x?)", True), ("a?b", False), ("You did what?!", True), ("Really??", True), ("(is it?) yes", True),
])
def test_is_question(text, asks):
    assert owed.is_question(text) is asks


def test_question_closes_only_on_a_heard_answers():
    recs = [base(), {"k": "question", "turn": 28512, "lane": L, "at": T0 + 1},
            {"k": "said", "clip": "c0", "lane": L, "answers": [], "at": T0 + 2},       # a plain say
            {"k": "played", "clip": "c0", "at": T0 + 3}]
    assert kinds(owed.count(recs, L, {}, T0 + 10)) == [("question", "t28512", "open")]
    recs += [{"k": "said", "clip": "c1", "lane": L, "answers": ["t28512"], "at": T0 + 4},
             {"k": "played", "clip": "c1", "at": T0 + 5}]
    assert owed.count(recs, L, {}, T0 + 10) == []


def test_heard_answer_wins_over_a_later_pending_one():
    recs = [base(), {"k": "question", "turn": 5, "lane": L, "at": T0 + 1},
            {"k": "said", "clip": "c1", "lane": L, "answers": ["t5"], "at": T0 + 2},
            {"k": "played", "clip": "c1", "at": T0 + 3},
            {"k": "said", "clip": "c2", "lane": L, "answers": ["t5"], "at": T0 + 4}]
    assert owed.count(recs, L, {}, T0 + 10) == []


# ---- the say block and status ---------------------------------------------------------------------------------------

def test_block_is_absent_when_nothing_is_owed():
    assert owed.block([]) is None


def test_block_counts_and_names_the_oldest_three():
    recs = [base(), brief(1, T0 + 1), {"k": "question", "turn": 9, "lane": L, "at": T0 + 2},
            {"k": "said", "clip": "c1", "lane": L, "answers": ["t9"], "at": T0 + 3}]
    items = owed.count(recs, L, {"a": T0 + 0.5, "b": T0 + 4}, T0 + 600)
    b = owed.block(items, T0 + 600)
    assert b == {"frames": 2, "changed": 0, "briefs": 1, "questions": 1,
                 "oldest": ["a 9m", "b1 9m", "t9 9m"], "answer_pending": 1}


def test_full_carries_age_and_state():
    items = owed.count([base(), brief(1, T0 + 1)], L, {}, T0 + 7201)
    assert owed.full(items, T0 + 7201) == [{"kind": "brief", "id": "b1", "from": "worker", "state": "open",
                                            "age": "2h"}]


def test_parse_and_bad_answers():
    ids = owed.parse_answers(" B41, t28512 ,,x9")
    assert ids == ["b41", "t28512", "x9"]
    assert owed.bad_answers(ids) == ["x9"]


# ---- the ledger and the folder --------------------------------------------------------------------------------------

@pytest.fixture
def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    owed._cache.clear()
    return tmp_path


def test_ledger_round_trip_and_brief_numbering(sessions):
    assert owed.record_brief("s", L, "worker") == "b1"
    assert owed.record_brief("s", L, None) == "b2"
    recs = owed.load("s")
    assert [(r["k"], r["id"]) for r in recs] == [("brief", 1), ("brief", 2)]
    assert "from" not in recs[1]


def test_a_line_still_being_written_is_read_once_it_is_whole(sessions):
    owed.record("s", "question", turn=1, lane=L)
    with open(owed.path("s"), "ab") as fh:
        fh.write(b'{"k": "brief", "id"')          # another writer mid-line: no newline yet
    assert len(owed.load("s")) == 1
    with open(owed.path("s"), "ab") as fh:
        fh.write(b': 5, "lane": "lead"}\n')
    assert [(r["k"], r.get("id") or r.get("turn")) for r in owed.load("s")] == [("question", 1), ("brief", 5)]


def test_a_torn_line_from_a_crash_is_skipped_and_reading_goes_on(sessions):
    with open(owed.path("s"), "ab") as fh:
        fh.write(b'{"k": "brief", "id"\n')
    owed.record("s", "question", turn=2, lane=L)
    assert [r.get("turn") for r in owed.load("s")] == [2]


def test_a_fresh_reader_sees_the_same_records(sessions):
    owed.record("s", "question", turn=1, lane=L)
    owed.record("s", "said", clip="c1", lane=L, answers=["t1"])
    owed._cache.clear()                            # a restart
    assert owed.pending_clips("s") == {"c1"}
    owed.record("s", "played", clip="c1")
    assert owed.pending_clips("s") == set()


def test_frames_on_disk_leaves_out_underscore_live_archive_and_non_frames(tmp_path):
    d = tmp_path / "lead"
    (d / "_archive").mkdir(parents=True)
    (d / "_archive" / "gone.md").write_text("x")
    (d / "_status.md").write_text("x")
    (d / "plan.md").write_text("x")
    (d / "chart.vl.json").write_text("{}")
    (d / "notes.xyz").write_text("x")
    (d / "index.json").write_text("{}")
    live = d / "tasks.live"
    live.mkdir()
    from command_bridge import live as live_mod
    (live / live_mod.MANIFEST).write_text("{}")     # the real manifest name, or it is no frame and proves nothing
    assert sorted(owed.frames_on_disk(d)) == ["chart", "plan"]


def test_owed_writes_the_baseline_once_so_rollout_starts_at_zero(sessions):
    d = sessions / "c" / L
    d.mkdir(parents=True)
    (d / "old.md").write_text("x")
    assert owed.owed("s", L, d) == []
    old = time.time() - 5
    os.utime(d / "old.md", (old, old))
    (d / "new.md").write_text("x")
    assert [i["id"] for i in owed.owed("s", L, d)] == ["new"]
    assert sum(1 for r in owed.load("s") if r["k"] == "baseline") == 1


def test_no_turn_text_in_the_ledger(sessions):
    owed.record("s", "question", turn=3, lane=L)
    assert "text" not in Path(owed.path("s")).read_text()
