"""Spec 051: repo-canvas dots are kept by his last 50 turns or the last hour; one spelling per file.

JJ, voice: "maybe instead of being fixed time, it should be amount of turns from me. How
many turns ago." Then: "why would it be different for the tree view than the sunflower? I would
expect that rule to apply to either." The server computes `retain_since` from the turn log; the page
drops a repo file touched before it, in both views.
"""
import datetime as dt
import json

from command_bridge import config, fleet, server
from tests.gatherer_path import use_board


# (these helpers lived in test_fleet_work.py until spec 002 stage 5 moved lane state to the gatherer)
def _use(tid, name, inp, ts):
    return json.dumps({"timestamp": ts, "message": {"content": [
        {"type": "tool_use", "id": tid, "name": name, "input": inp}]}})


def _read(tmp_path, lines):
    log = tmp_path / "s.jsonl"
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    fleet._LOG_STATE.pop(str(log), None)
    return fleet._read_claude_log(str(log), dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1))


# ---- AC1: the cutoff is the EARLIER of his N-th turn and the hour floor -------------------------

def test_the_nth_turn_wins_when_it_reaches_further_back_than_the_hour():
    now = 100_000.0
    walls = [now - 7200 + i for i in range(60)]          # 60 turns, all ~2h ago
    assert fleet.retain_cutoff(walls, now, 50, 3600) == sorted(walls)[-50]


def test_the_hour_floor_wins_when_his_turns_are_recent():
    now = 100_000.0
    walls = [now - 600 + i for i in range(80)]           # a busy burst: 80 turns in 10 minutes
    assert fleet.retain_cutoff(walls, now, 50, 3600) == now - 3600


def test_fewer_than_n_turns_reach_back_to_the_first():
    now = 100_000.0
    walls = [now - 20_000, now - 100, now - 50]
    assert fleet.retain_cutoff(walls, now, 50, 3600) == now - 20_000


def test_no_turns_is_the_floor_alone():
    assert fleet.retain_cutoff([], 100_000.0, 50, 3600) == 100_000.0 - 3600


def test_the_numbers_are_named_config():
    assert config.FLEET_RETAIN_TURNS == 50 and config.FLEET_RETAIN_MIN_S == 3600


# ---- AC2: the turn log is TAILED, and only addressed turns count --------------------------------

def _turn(i, wall, addressed=True):
    return json.dumps({"id": i, "session": "s", "text": "x", "addressed": addressed, "final": True,
                       "wall": wall, "lane": "magnus"}) + "\n"


def test_the_tail_reads_appended_bytes_and_keeps_the_last_n(tmp_path):
    log = tmp_path / "s.jsonl"
    base = dt.datetime(2026, 10, 14, 17, 0, tzinfo=dt.timezone.utc)
    def w(m):
        return (base + dt.timedelta(minutes=m)).isoformat()
    log.write_text(_turn(1, w(0)) + _turn(2, w(1), addressed=False) + _turn(3, w(2)), encoding="utf-8")
    tw = fleet.TurnWalls(str(log), keep=3)
    assert tw.read() == [(base + dt.timedelta(minutes=m)).timestamp() for m in (0, 2)]
    first_offset = tw.offset
    with open(log, "a", encoding="utf-8") as f:
        f.write(_turn(4, w(3)) + _turn(5, w(4)))
    assert tw.read() == [(base + dt.timedelta(minutes=m)).timestamp() for m in (2, 3, 4)]
    assert tw.offset > first_offset                       # it moved on; it did not start over


def test_a_half_written_line_waits_for_the_rest(tmp_path):
    log = tmp_path / "s.jsonl"
    line = _turn(1, "2026-10-14T17:00:00+00:00")
    log.write_bytes(line[:20].encode())
    tw = fleet.TurnWalls(str(log), keep=5)
    assert tw.read() == []
    with open(log, "ab") as f:
        f.write(line[20:].encode())
    assert len(tw.read()) == 1


def test_the_payload_carries_retain_since(monkeypatch, board_source):
    use_board(monkeypatch, {"server_epoch": 5000.0, "lanes": []}, board_source)   # TNI spec 005 AC7
    monkeypatch.setattr(fleet, "retain_since", lambda session, now=0.0: now - 3600)
    out = server._fleet_activity("dev")
    assert out["retain_since"] == 5000.0 - 3600


# ---- AC3: one spelling per file ------------------------------------------------------------------

def test_canon_path_merges_separators_and_drive_case():
    assert fleet.canon_path("d:/dev/cb/web/index.html") == fleet.canon_path(r"D:\dev\cb\web\index.html")
    assert fleet.canon_path(r"D:\dev\.\cb\x.py") == r"D:\dev\cb\x.py"


def test_canon_path_leaves_posix_paths_alone():
    assert fleet.canon_path("/home/jj/repo/a.py") == "/home/jj/repo/a.py"


def test_canon_path_keeps_the_rest_of_the_case():
    assert fleet.canon_path("d:/Dev/README.md").endswith(r"Dev\README.md")


def test_one_file_under_two_spellings_is_one_entry(tmp_path):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    act = _read(tmp_path, [_use("a", "Read", {"file_path": "D:/dev/cb/x.py"}, now),
                           _use("b", "Edit", {"file_path": r"D:\dev\cb\x.py", "new_string": "y"}, now)])
    files = act["files"]
    assert len(files) == 1, files
    rec = next(iter(files.values()))
    assert rec["read"] == 1 and rec["edit"] == 1
