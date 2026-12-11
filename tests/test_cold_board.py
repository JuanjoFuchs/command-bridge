"""A freshly started server's board waits for the gatherer's first document instead of parsing every log cold.

JJ, after a restart: "The agent cards took a while to load ... I had to restart the UI." The cold
parse measured 43.6 s over 427 registrations while the gatherer answered in 0.07 s, and the page's ready frame awaits
the board. The conftest gives every test a fresh server's state (no document, first fetch not done).
"""
import threading
import time
from pathlib import Path

import pytest

from command_bridge import config, fleet, gatherer_board

BOARD = {"lanes": [{"lane": "magnus", "activity": {}}], "server_epoch": 1.0}


@pytest.fixture
def parser_calls(monkeypatch):
    calls = []

    def parser(hours=24):
        calls.append(hours)
        return {"lanes": [], "server_epoch": 1.0}
    monkeypatch.setattr(fleet, "build_board", parser)
    monkeypatch.setattr(gatherer_board, "build_board", lambda doc, reg, now, hours: dict(BOARD))
    monkeypatch.setattr(fleet, "_load_registry", lambda: [])
    monkeypatch.setattr(config, "fleet_source", lambda: "gatherer")
    return calls


def _slow_doc(seconds):
    def fetch(timeout=None, held=None):
        time.sleep(seconds)
        return {"window_s": 24 * 3600, "entities": []}
    return fetch


def test_a_fresh_server_waits_for_the_first_gatherer_fetch_and_never_parses_cold(monkeypatch, parser_calls):
    monkeypatch.setattr(gatherer_board, "fetch_entities", _slow_doc(0.4))
    board = fleet.board_from_source(24, wait=False)
    assert board.get("source") != "fleet", board
    assert board["lanes"] and parser_calls == []


def test_the_warm_up_at_serve_start_leaves_a_document_for_the_first_page(monkeypatch, parser_calls):
    monkeypatch.setattr(gatherer_board, "fetch_entities", _slow_doc(0.2))
    threading.Thread(target=fleet.warm_gatherer_doc, daemon=True).start()
    time.sleep(0.05)                       # the page connects while the warm-up fetch is still in flight
    board = fleet.board_from_source(24, wait=False)
    assert board["lanes"] and parser_calls == []


def test_a_gatherer_that_fails_first_falls_back_to_the_parser(monkeypatch, parser_calls):
    def down(timeout=None, held=None):
        raise ConnectionRefusedError("refused")
    monkeypatch.setattr(gatherer_board, "fetch_entities", down)
    board = fleet.board_from_source(24, wait=False)
    assert board["source"] == "fleet" and parser_calls == [24]


def test_a_known_down_gatherer_is_not_waited_on(monkeypatch, parser_calls):
    monkeypatch.setattr(fleet, "_SOURCE", {"last": None, "down_until": time.time() + 60, "error": "refused"})
    monkeypatch.setattr(gatherer_board, "fetch_entities", _slow_doc(5))
    t = time.time()
    board = fleet.board_from_source(24, wait=False)
    assert time.time() - t < 0.5 and board["source"] == "fleet"


def test_after_the_first_document_a_slow_gatherer_never_holds_the_push(monkeypatch, parser_calls):
    fleet._GDOC_FIRST.set()
    monkeypatch.setattr(fleet, "_GDOC", {"doc": {"window_s": 86400}, "at": time.time() - 60, "inflight": False})
    monkeypatch.setattr(gatherer_board, "fetch_entities", _slow_doc(5))
    t = time.time()
    board = fleet.board_from_source(24, wait=False)
    assert time.time() - t < 0.5 and board["source"] == "fleet"


def test_a_fetch_reports_only_into_the_state_it_was_started_for(monkeypatch, parser_calls):
    """A fetch still running when the server's state is replaced (each test here gets a fresh server's state) ends into
    the state it started for, never into the new one: the one fetch thread outlives a test, and a hung fetch from one
    test that ended inside the next one's wait handed that test a document it never fetched."""
    gate, started = threading.Event(), threading.Event()

    def held_fetch(timeout=None, held=None):
        started.set()
        gate.wait(5)
        return {"window_s": 24 * 3600, "entities": []}
    monkeypatch.setattr(gatherer_board, "fetch_entities", held_fetch)
    fetch = threading.Thread(target=fleet._fetch_gatherer_doc, daemon=True)
    fetch.start()
    assert started.wait(2)
    fresh_doc, fresh_first = {"doc": None, "at": 0.0, "inflight": False}, threading.Event()
    fresh_counts = {"whole": 0, "unchanged": 0, "failed": 0}
    monkeypatch.setattr(fleet, "_GDOC", fresh_doc)
    monkeypatch.setattr(fleet, "_GDOC_FIRST", fresh_first)
    monkeypatch.setattr(fleet, "_GDOC_COUNTS", fresh_counts)
    gate.set()
    fetch.join(2)
    assert fresh_doc["doc"] is None and not fresh_first.is_set()
    # (nor is it counted in the new state's fetches)
    assert fresh_counts == {"whole": 0, "unchanged": 0, "failed": 0}


def test_each_test_gets_a_fetch_thread_of_its_own():
    """A wake handed to the last test's fetch thread, still asleep in its last fetch or not yet scheduled, never starts a
    fetch under this test's stand-ins: the conftest gives every test a fresh worker slot and wake, so the old thread,
    on waking, finds it is no longer the server's and leaves (`_gatherer_worker`)."""
    conftest = (Path(__file__).parent / "conftest.py").read_text(encoding="utf-8")
    assert 'monkeypatch.setattr(fleet, "_GDOC_WORKER", {"thread": None})' in conftest
    assert 'monkeypatch.setattr(fleet, "_GDOC_WAKE", _threading.Event())' in conftest
    # (and its thread leaves at the test's end, on its own wake)
    assert 'thread, worker["thread"] = worker["thread"], None\n    wake.set()' in conftest


def test_a_hung_first_fetch_is_waited_on_only_up_to_its_deadline(monkeypatch, parser_calls):
    monkeypatch.setattr(config, "GATHERER_TIMEOUT_S", 0.3)
    monkeypatch.setattr(gatherer_board, "fetch_entities", _slow_doc(5))
    t = time.time()
    board = fleet.board_from_source(24, wait=False)
    assert time.time() - t < 1.5 and board["source"] == "fleet"
