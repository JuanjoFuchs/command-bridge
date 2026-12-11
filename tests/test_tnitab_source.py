"""tnitab shows a SCRATCH TNI by default, his live one only when asked by name (vela, on glass shots
showing his real repos and files: "Rigs read generated data only ... point tnitab at a scratch TNI with a generated world
by default, refusing 8790 unless asked, with a test"). No browser, no server: the source and the relay's answers.
"""
import importlib.util
import json
import os
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("tnitab", os.path.join(ROOT, "scripts", "tnitab.py"))
assert _spec is not None and _spec.loader is not None
tnitab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tnitab)

WORLD = {"t": 1764190000.5, "floors": [{"key": "shop", "label": "shop", "stations": []}], "agents": []}


@pytest.fixture
def web(tmp_path):
    """A built TNI web/ with one generated world fixture."""
    w = tmp_path / "web"
    (w / "fixtures" / "world").mkdir(parents=True)
    (w / "app.js").write_text("// built")
    (w / "index.html").write_text("<html>tni</html>")
    (w / "fixtures" / "world" / "gen.json").write_text(json.dumps([WORLD]))
    (tmp_path / "secret.txt").write_text("outside web/")
    return str(w)


def test_no_source_named_is_refused_never_a_silent_fall_back_to_the_live_tni():
    with pytest.raises(SystemExit, match="--tni-web"):
        tnitab.tni_source(None, "gen", None)


def test_the_live_tni_only_by_name(web):
    assert tnitab.tni_source(None, "gen", "http://127.0.0.1:8790/") == {"live": "http://127.0.0.1:8790"}
    src = tnitab.tni_source(web, "gen", None)
    assert "live" not in src and src["world"] == WORLD
    assert not hasattr(tnitab, "TNI")                    # no address of his TNI to reach by default, anywhere


def test_an_unbuilt_web_is_refused(tmp_path):
    (tmp_path / "fixtures" / "world").mkdir(parents=True)
    with pytest.raises(SystemExit, match="npm run build"):
        tnitab.tni_source(str(tmp_path), "gen", None)


def test_the_scratch_relay_serves_the_generated_world_the_page_and_nothing_else(web):
    relay = tnitab.Relay(tnitab.tni_source(web, "gen", None))
    relay.start()
    base = f"http://127.0.0.1:{relay.port}"
    try:
        with urllib.request.urlopen(base + "/world") as r:
            assert json.loads(r.read()) == WORLD and r.headers["X-TNI-Now"] == str(WORLD["t"])
        assert urllib.request.urlopen(base + "/build").read() == tnitab.SCRATCH_BUILD
        assert urllib.request.urlopen(base + "/").read() == b"<html>tni</html>"
        assert urllib.request.urlopen(base + "/app.js").read() == b"// built"
        for escape in ("/../secret.txt", "/%2e%2e/secret.txt", "/no-such.js"):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + escape)
            assert e.value.code == 404, escape
        assert relay.build_now() == tnitab.SCRATCH_BUILD
    finally:
        relay.stop()


def test_a_world_event_is_written_as_tnis_server_writes_it():
    """TNI's src/server/push.ts worldEvent: `data: {"now":<now>,"world":<body>}` and a blank line."""
    assert tnitab.world_event(1764190000.5, {"t": 1}) == b'data: {"now":1764190000.5,"world":{"t": 1}}\n\n'


def test_the_scratch_relay_pushes_the_world_on_its_stream_and_ends_it_when_stopped(web):
    """TNI's page reads its world only from /world/stream now: without it the scratch page never got a world."""
    import threading
    relay = tnitab.Relay(tnitab.tni_source(web, "gen", None))
    relay.start()
    got: dict = {}

    def read():
        req = urllib.request.Request(f"http://127.0.0.1:{relay.port}/world/stream", headers={"Accept": "text/event-stream"})
        with urllib.request.urlopen(req, timeout=10) as r:
            got["type"] = r.headers["Content-Type"]
            got["first"] = r.readline()
            got["blank"] = r.readline()
            got["rest"] = r.read()            # returns only once the relay ends the stream
    t = threading.Thread(target=read, daemon=True)
    try:
        t.start()
        deadline = __import__("time").monotonic() + 5
        while "first" not in got and __import__("time").monotonic() < deadline:
            __import__("time").sleep(0.05)
        assert got["type"] == "text/event-stream"
        line = got["first"].decode()
        assert line.startswith("data: ") and json.loads(line[6:]) == {"now": WORLD["t"], "world": WORLD}
        assert got["blank"] == b"\n"
        assert [p for p, _ in relay.gets] == ["/world/stream"]
    finally:
        relay.stop()
    t.join(5)
    assert not t.is_alive(), "stopping the relay ended the open stream"


def test_a_shown_page_that_opened_its_stream_before_the_window_still_counts_as_reading_its_world():
    """Pushed, a shown page opens /world/stream once and holds it: a window opened after it drew sees nothing new, so the
    "shown, it reads its world" checks count from the showing, and only the "stops asking" checks keep a window."""
    class _Relay:
        gets = [("/world/stream", 100.0), ("/build", 101.0)]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tnitab.time, "monotonic", lambda: 105.0)
        mp.setattr(tnitab.time, "sleep", lambda s: None)
        assert tnitab.polls(_Relay(), 3.0)["/world"] == 0, "the window alone misses the stream held open"
    assert tnitab.asked_since(_Relay(), 99.0) == {"/world": 1, "/build": 1}
    assert tnitab.asked_since(_Relay(), 100.5)["/world"] == 0, "a read before the showing is not counted"


def test_both_shown_checks_count_from_the_showing():
    """A wiring pin (the browser run is the proof): each "shown, it reads its world" check is fed by asked_since."""
    src = open(os.path.join(ROOT, "scripts", "tnitab.py"), encoding="utf-8").read().split("\n")
    for label in ("colony tab: shown, TNI polls /world through the relay", "back while hidden: showing the tab wakes it"):
        i = next(n for n, line in enumerate(src) if label in line)
        assert "asked_since(" in src[i - 1], f"{label!r} is fed by a window opened after the page drew"
