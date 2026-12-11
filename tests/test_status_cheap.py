"""The /status snapshot reads nothing again that hasn't changed: the turn log and the page's signature.

py-spy on the live server, 120 s idle on 81f8413: a third of the main thread's work was the status snapshot, asked
several times a second by the colony's voice reader. Inside it the turn log was opened and read twice per call to learn
nothing was appended, the whole day's turn list was copied for `lane_unanswered`, and the whole page was hashed for
`pages`. Now an unchanged log isn't opened, `lane_unanswered` reads the cache's own list, and the page is hashed again
only when it changed. Light: tmp files, no server.
"""
import builtins
import os

import pytest

from command_bridge import server, store
from command_bridge.canvas import aio


@pytest.fixture
def log(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    store._READ_CACHE.clear()
    opened = []
    real = builtins.open

    def counting(path, *a, **k):
        if str(path).endswith("cheap.jsonl"):
            opened.append(str(path))
        return real(path, *a, **k)
    monkeypatch.setattr(builtins, "open", counting)
    yield opened
    store._READ_CACHE.clear()


def _say(text, t=1000.0):
    return store.append_turn("cheap", text, t, t + 1, True)


def test_an_unchanged_log_is_not_opened_again(log):
    _say("one")
    _say("two")
    assert store.last_turn_id("cheap") >= 1
    n = len(log)
    for _ in range(5):
        store.last_turn_id("cheap")
        store.read_turns_shared("cheap")
    assert len(log) == n, f"opened {len(log) - n} more times while nothing was appended"


def test_an_appended_turn_is_read(log):
    _say("one")
    first = store.last_turn_id("cheap")
    _say("two")
    assert store.last_turn_id("cheap") == first + 1
    assert [t["text"] for t in store.read_turns_shared("cheap")][-1] == "two"


def test_the_shared_read_is_the_caches_own_list_and_read_turns_still_copies(log):
    _say("one")
    a, b = store.read_turns_shared("cheap"), store.read_turns_shared("cheap")
    assert a is b, "no copy per call"
    assert store.read_turns("cheap") is not a, "read_turns still hands out its own list"


def test_an_unfinished_last_line_rides_the_shared_read_until_it_completes(log, tmp_path):
    _say("one")
    path = store.log_path("cheap")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"id": 99, "text": "half", "addressed": true}')         # no newline yet
    got = store.read_turns_shared("cheap")
    assert got[-1]["id"] == 99 and got is not store._READ_CACHE[path]["turns"], "the tail never enters the cache"
    assert store.last_turn_id("cheap") == 99


def test_lane_unanswered_never_copies_the_log(monkeypatch, tmp_path, log):
    st = server.TunnelState("cheap", token=None)
    _say("one")
    monkeypatch.setattr(store, "read_turns", lambda *a, **k: pytest.fail("a copy of the whole log per status"))
    st.lane_unanswered()


def test_the_page_is_hashed_again_only_when_it_changed(monkeypatch, tmp_path):
    page = tmp_path / "index.html"
    page.write_bytes(b"<html>one</html>")
    monkeypatch.setattr(aio, "_web_path", lambda name: str(page))
    aio._SIG_BY_STAT.clear()
    hashed = []
    real = aio._sig
    monkeypatch.setattr(aio, "_sig", lambda raw: hashed.append(1) or real(raw))
    first = aio.page_signature("index.html")
    for _ in range(5):
        assert aio.page_signature("index.html") == first
    assert len(hashed) == 1
    page.write_bytes(b"<html>two!</html>")
    st = os.stat(page)
    os.utime(page, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    second = aio.page_signature("index.html")
    assert second != first and len(hashed) == 2
    assert second == real(b"<html>two!</html>")
