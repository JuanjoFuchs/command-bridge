"""The board built from an unchanged gatherer document is kept, not rebuilt (fleet._reused_board).

With no page open the alert tick builds the board every 16 s, past cached_board's 1 s TTL, and every build mapped the
whole document onto the registry and ran git for every repo root while the document itself had come back unchanged.
Light: the document, the registry, the ended ring and the clock are made up; build_board is the real one, counted.
"""
import types

import pytest

from command_bridge import config, fleet, gatherer_board
from tests import gatherer_path


@pytest.fixture
def world(monkeypatch):
    """The board's inputs, each one a test can move, and a count of real builds."""
    doc = gatherer_path.recorded()
    state = {"doc": doc, "registry": [{"lane": "kepler", "harness": "claude-code", "session_id": "s1", "pane": "w:p1"}],
             "now": float(doc.get("t") or 1000.0), "builds": 0}
    # (an isolated run reads no gatherer it did not name: the URL is only a name here, the document is faked below)
    monkeypatch.delenv("COMMAND_BRIDGE_FLEET_SOURCE", raising=False)
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(fleet, "_gatherer_doc", lambda wait, period_s=0.0: (state["doc"], None))
    monkeypatch.setattr(fleet, "_load_registry", lambda include_past=False: state["registry"])
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many: list(many))        # no git in a light test
    monkeypatch.setattr(gatherer_board, "STREAM", gatherer_board.MessageRing())
    real = gatherer_board.build_board

    def counted(*a, **k):
        state["builds"] += 1
        return real(*a, **k)
    monkeypatch.setattr(gatherer_board, "build_board", counted)
    monkeypatch.setattr(fleet, "time", types.SimpleNamespace(time=lambda: state["now"]))
    return state


def test_an_unchanged_document_is_built_once_and_its_clock_still_advances(world):
    first = fleet.board_from_source(24, wait=False)
    world["now"] += 16
    second = fleet.board_from_source(24, wait=False)
    assert world["builds"] == 1, "the alert tick 16 s later reuses the board"
    assert second["server_epoch"] == first["server_epoch"] + 16, "the board stands for now, so ages keep advancing"
    assert second["since_utc"] > first["since_utc"] and second["generated"]
    assert second["lanes"] == first["lanes"] and second["source"] == "gatherer"


def test_a_new_document_is_built_anew(world):
    fleet.board_from_source(24, wait=False)
    world["doc"] = {**world["doc"], "seq": (world["doc"].get("seq") or 0) + 1}
    fleet.board_from_source(24, wait=False)
    assert world["builds"] == 2


def test_a_changed_registry_is_built_anew(world):
    fleet.board_from_source(24, wait=False)
    world["registry"] = world["registry"] + [{"lane": "deneb", "harness": "claude-code", "session_id": "s2"}]
    board = fleet.board_from_source(24, wait=False)
    assert world["builds"] == 2 and {r["lane"] for r in board["lanes"]} == {"kepler", "deneb"}


def test_a_run_that_ended_is_built_anew(world):
    fleet.board_from_source(24, wait=False)
    gatherer_board.STREAM.ended.append({"t": world["now"], "id": "run-1"})
    fleet.board_from_source(24, wait=False)
    assert world["builds"] == 2, "the ended runs are drawn from the stream, not the document"


def test_a_kept_board_is_rebuilt_once_it_is_board_reuse_max_s_old(world):
    fleet.board_from_source(24, wait=False)
    world["now"] += config.BOARD_REUSE_MAX_S - 1
    fleet.board_from_source(24, wait=False)
    assert world["builds"] == 1
    world["now"] += 1
    fleet.board_from_source(24, wait=False)
    assert world["builds"] == 2, "git and the window's cutoff move with no change to the document"


def test_each_caller_gets_its_own_board_and_lanes_list(world):
    """The clock's fields are written on the board a caller gets, and a reader may filter its lanes list: both are the
    caller's own. The lane rows are shared read-only, as cached_board shares one board among its readers."""
    first = fleet.board_from_source(24, wait=False)
    first["lanes"].append({"lane": "intruder"})
    first["server_epoch"] = -1
    world["now"] += 1
    second = fleet.board_from_source(24, wait=False)
    assert world["builds"] == 1
    assert all(r.get("lane") != "intruder" for r in second["lanes"]) and second["server_epoch"] == world["now"]
    # ...and a REUSED board is a copy too: what a reader does to it never reaches the next reader
    second["lanes"].append({"lane": "intruder"})
    world["now"] += 1
    third = fleet.board_from_source(24, wait=False)
    assert world["builds"] == 1 and all(r.get("lane") != "intruder" for r in third["lanes"])


def test_what_a_reuse_costs_at_a_realistic_board_size(capsys):
    """A TIMING, not a bound: one reuse (_reused_board) on a board of the live size (35 registered lanes, as the
    registry holds; 200 files each with the board's per-file fields), and beside it a deep copy of the same board,
    the copy this reuse does not make (54 ms when measured). Printed so the live parts read can be set beside it."""
    import copy
    import time
    def files():          # each lane its own dicts: deepcopy copies a shared one once, which would read low
        return {f"D:/repo{r}/src/mod{i}.py": {"edit": i % 7, "write": i % 3, "read": i % 11, "t": 1.7e9 + i,
                                              "repo": f"D:/repo{r}", "in_repo": True, "dirty": bool(i % 2),
                                              "committed_at": None, "lines": [i, i + 3]}
                for r in range(4) for i in range(50)}
    board = {"window_hours": 24, "server_epoch": 1.7e9, "source": "gatherer",
             "lanes": [{"lane": f"lane{n}", "pane": f"w:p{n}", "harness": "claude-code", "registered": True,
                        "activity": {"counts": {"edit": 40, "write": 9}, "files": files(),
                                     "subagents": [{"id": f"s{n}-{k}", "files": 12} for k in range(5)],
                                     "running": [], "ended": [{"cmd": "git", "duration_s": 1.0} for _ in range(10)],
                                     "last_activity_epoch": 1.7e9}} for n in range(35)]}
    fleet._BUILT.update(key=("k",), at=1.7e9, board=board)
    t0 = time.perf_counter()
    for i in range(200):
        assert fleet._reused_board(("k",), 1.7e9 + 1 + i * 0.01) is not None
    reuse_ms = (time.perf_counter() - t0) / 200 * 1000
    t0 = time.perf_counter()
    for _ in range(5):
        copy.deepcopy(board)
    deep_ms = (time.perf_counter() - t0) / 5 * 1000
    with capsys.disabled():
        print(f"\nboard reuse: {reuse_ms:.3f} ms a call; a deep copy of the same board {deep_ms:.1f} ms "
              "(35 lanes x 200 files)")
    assert reuse_ms < deep_ms


def test_the_setting_is_a_minute():
    assert config.BOARD_REUSE_MAX_S == 60.0
