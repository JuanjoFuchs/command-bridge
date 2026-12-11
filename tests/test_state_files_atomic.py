"""The server's restart-surviving state files are never left half-written.

`<session>.consumed.json` holds every lane's read position. It was written with `open(path, "w")`, which
empties the file before the new contents land, and `read_consumed_cursor` / `read_lane_consumed` read an
empty or garbled file as "nothing consumed". So a server killed inside that write came back with every lane
showing its whole history unread, the restart symptom (lyra's code reading; JJ:
"Yeah, perfect, do it."). The lane set, the live lane, the mute and the lane colours beside it
were written the same way. Each now goes to a temp file that is swapped in, so a crash keeps the last
whole file.

The fault is the server dying inside the write: the first file the writer opens for writing in the session
folder is really opened (so the old writer's truncation happens), then the write dies there. Whatever the
writer opened, the file a restart reads must still hold the last whole value.
"""
import builtins
import os

import pytest

from command_bridge import store

SESSION = "atomic"


def _crash_inside_the_write(folder: str, monkeypatch) -> list[str]:
    """Die at the first write-mode open in `folder`; returns the paths it died on, so the test can show it
    really crashed a write rather than passing because nothing was opened."""
    real_open, died = builtins.open, []

    def open_then_crash(file, mode="r", *a, **kw):
        fh = real_open(file, mode, *a, **kw)
        if any(m in mode for m in "wa") and os.path.dirname(os.path.abspath(str(file))) == os.path.abspath(folder):
            fh.close()
            died.append(str(file))
            raise OSError("the server died inside this write")
        return fh

    monkeypatch.setattr(builtins, "open", open_then_crash)
    return died


CASES = {
    "cursor": (lambda b: store.write_consumed_cursor(SESSION, 5, b, lanes={"vela": 5}),
               lambda b: store.write_consumed_cursor(SESSION, 9, b, lanes={"vela": 9}),
               lambda b: (store.read_consumed_cursor(SESSION, b), store.read_lane_consumed(SESSION, b)),
               (5, {"vela": 5}), "consumed"),
    "lanes": (lambda b: store.write_lanes(SESSION, ["vela", "electra"], b),
              lambda b: store.write_lanes(SESSION, ["vela"], b),
              lambda b: store.read_lanes(SESSION, b), ["vela", "electra"], "lanes"),
    "live lane": (lambda b: store.write_live_lane(SESSION, "vela", b),
                  lambda b: store.write_live_lane(SESSION, "electra", b),
                  lambda b: store.read_live_lane(SESSION, b), "vela", "live"),
    "mute": (lambda b: store.write_muted(SESSION, False, b),
             lambda b: store.write_muted(SESSION, True, b),
             lambda b: store.read_muted(SESSION, b), False, "muted"),
    "lane colours": (lambda b: store.write_lane_colors(SESSION, {"vela": "#123456"}, b),
                     lambda b: store.write_lane_colors(SESSION, {"vela": "#654321"}, b),
                     lambda b: store.read_lane_colors(SESSION, b), {"vela": "#123456"}, "lane_colors"),
}


@pytest.mark.parametrize("name", list(CASES))
def test_a_crash_inside_the_write_keeps_the_last_whole_file(name, tmp_path, monkeypatch):
    first, second, read, before, suffix = CASES[name]
    base = str(tmp_path)
    first(base)
    assert read(base) == before, "the precondition: the first value is on disk"
    died = _crash_inside_the_write(base, monkeypatch)
    second(base)                                   # best-effort: it must not raise either
    monkeypatch.undo()
    assert died, "the write must really have died, or this proves nothing"
    assert read(base) == before


@pytest.mark.parametrize("name", list(CASES))
def test_a_write_lands_whole_and_leaves_no_temp_file(name, tmp_path):
    first, second, read, before, suffix = CASES[name]
    base = str(tmp_path)
    first(base)
    second(base)
    assert read(base) != before, "the second write landed"
    assert sorted(os.listdir(base)) == [f"{SESSION}.{suffix}.json"]
