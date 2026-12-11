"""A card shows when JJ has not given that agent his attention in a while.

JJ (dev.jsonl turns 6353-6356): *"within the agent cards there should be some indicator ...
that shows when I haven't given attention to an agent in quite a while ... Attention starvation, we need to
find a way to represent that in the agent card."* It is about HIS attention, not the agent being idle.

Attention to a lane is the later of his last ADDRESSED turn to it (the turn log) and the last clip from it
that PLAYED to him (the timing log): hearing it is attention too. Time merely live on a lane is not (vela,
2026-11-13). Only lanes he can address: in liaison mode the liaisons, else every lane; a worker never starves
on his card. warn at COMMAND_BRIDGE_ATTENTION_WARN_MIN (30), starved at _STARVED_MIN (90).
"""
import datetime as dt
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import attention, config, server

INDEX = (pathlib.Path(server.WEB_DIR) / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
NOW = dt.datetime(2026, 11, 13, 13, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5))).timestamp()


def _wall(minutes_ago):
    t = dt.datetime.fromtimestamp(NOW - minutes_ago * 60, dt.timezone(dt.timedelta(hours=-5)))
    return t.isoformat(timespec="milliseconds")


def _turn(lane, minutes_ago, addressed=True):
    return json.dumps({"id": 1, "lane": lane, "addressed": addressed, "final": True, "text": "x",
                       "wall": _wall(minutes_ago), "session": "main"})


def _played(lane, minutes_ago):
    return json.dumps({"stage": "played", "lane": lane, "clip": "c", "wall": _wall(minutes_ago)})


# ------------------------------------------------------------------------- what counts

def test_the_latest_of_his_turn_and_a_played_clip_counts():
    last = attention.last_from_lines(
        [_turn("vela", 120), _turn("vela", 50, addressed=False), _played("vela", 40),
         _turn("magnus", 10), json.dumps({"stage": "lane", "lane": "vela", "wall": _wall(1)}), "junk"])
    assert round((NOW - last["vela"]) / 60) == 40          # the clip; his unaddressed speech is not attention
    assert round((NOW - last["magnus"]) / 60) == 10
    assert "lane" not in last


def test_his_unaddressed_speech_is_not_attention():
    # mizar on 2ac2ced: pin it. The latest event is speech the gate did not address to this lane.
    last = attention.last_from_lines([_turn("vela", 120), _turn("vela", 5, addressed=False)])
    assert round((NOW - last["vela"]) / 60) == 120


def test_a_tail_read_drops_its_cut_first_line(tmp_path):
    # The tail can start mid-line. A cut line whose remainder happens to parse must not count.
    turns, timing = tmp_path / "t.jsonl", tmp_path / "x.timing.jsonl"
    turns.write_text("", encoding="utf-8")
    tail_line = _played("rigel", 20)
    junk = "JUNKPREFIX" + _played("ghost", 1)            # invalid whole, valid from the "{" on
    body = "x" * 300 + "\n" + junk + "\n" + tail_line + "\n"
    timing.write_bytes(body.encode("utf-8"))            # bytes: text mode on Windows would add \r
    cut_at = len(body.encode("utf-8")) - body.index(junk) - len("JUNKPREFIX")
    last = attention.Reader(str(turns), str(timing), timing_tail=cut_at).read()
    assert "rigel" in last and "ghost" not in last


def test_a_rewritten_log_is_read_again(tmp_path):
    turns, timing = tmp_path / "t.jsonl", tmp_path / "x.timing.jsonl"
    turns.write_text("\n".join([_turn("vela", 100)] * 20) + "\n", encoding="utf-8")
    timing.write_text("", encoding="utf-8")
    r = attention.Reader(str(turns), str(timing))
    assert "vela" in r.read()
    turns.write_text(_turn("orion", 3) + "\n", encoding="utf-8")   # shorter: rewritten, not appended
    assert "orion" in r.read()


def test_a_rewritten_timing_log_restarts_at_its_tail_not_byte_zero(tmp_path):
    # vela 12:55: a rewritten 59 MB timing log must not be re-read whole.
    turns, timing = tmp_path / "t.jsonl", tmp_path / "x.timing.jsonl"
    turns.write_text("", encoding="utf-8")
    timing.write_text("y" * 5000 + "\n" + _played("rigel", 20) + "\n", encoding="utf-8")
    r = attention.Reader(str(turns), str(timing), timing_tail=400)
    assert "rigel" in r.read()
    timing.write_text(_played("old", 900) + "\n" + "z" * 1000 + "\n" + _played("new", 2) + "\n",
                      encoding="utf-8")                              # shorter than before: rewritten
    last = r.read()
    assert "new" in last and "old" not in last                       # only its tail was read


def test_levels_from_the_two_thresholds(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_ATTENTION_WARN_MIN", raising=False)
    monkeypatch.delenv("COMMAND_BRIDGE_ATTENTION_STARVED_MIN", raising=False)
    last = {"a": NOW - 10 * 60, "b": NOW - 45 * 60, "c": NOW - 120 * 60}
    got = attention.for_lanes(["a", "b", "c", "never"], {}, last, NOW)
    assert {k: v["level"] for k, v in got.items()} == {"a": "ok", "b": "warn", "c": "starved"}
    assert got["b"]["idle_s"] == 45 * 60 and got["b"]["last_at"] == last["b"]
    assert "never" not in got                              # no data is not a claim


def test_in_liaison_mode_only_liaisons_can_starve():
    last = {"magnus": NOW - 200 * 60, "atlas": NOW - 200 * 60}
    got = attention.for_lanes(["magnus", "atlas"], {"magnus": []}, last, NOW)
    assert list(got) == ["magnus"]


def test_the_thresholds_are_settings_he_can_move(monkeypatch):
    keys = {s["key"] for s in config.SETTINGS}
    assert {"COMMAND_BRIDGE_ATTENTION_WARN_MIN", "COMMAND_BRIDGE_ATTENTION_STARVED_MIN"} <= keys
    monkeypatch.setenv("COMMAND_BRIDGE_ATTENTION_WARN_MIN", "5")
    assert attention.for_lanes(["a"], {}, {"a": NOW - 10 * 60}, NOW)["a"]["level"] == "warn"


def test_the_logs_are_read_incrementally_and_the_timing_log_from_its_tail(tmp_path):
    turns, timing = tmp_path / "main.jsonl", tmp_path / "main.timing.jsonl"
    turns.write_text(_turn("vela", 100) + "\n", encoding="utf-8")
    timing.write_text("x" * 5000 + "\n" + _played("vela", 300) + "\n" + _played("rigel", 20) + "\n",
                      encoding="utf-8")
    r = attention.Reader(str(turns), str(timing), timing_tail=200)
    last = r.read()
    assert round((NOW - last["vela"]) / 60) == 100 and round((NOW - last["rigel"]) / 60) == 20
    with open(turns, "a", encoding="utf-8") as f:
        f.write(_turn("vela", 2) + "\n")
    assert round((NOW - r.read()["vela"]) / 60) == 2


def test_the_activity_push_carries_it(monkeypatch):
    from command_bridge import fleet
    monkeypatch.setattr(fleet, "cached_board", lambda wait=False: {
        "server_epoch": 1.0, "lanes": [{"lane": "vela", "activity": {"last_activity_epoch": 1}}]})
    monkeypatch.setattr(fleet, "retain_since", lambda *a, **k: 0.0)
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: set())
    monkeypatch.setattr(server, "_lane_attention", lambda session, names: {
        "vela": {"last_at": 1.0, "idle_s": 3000, "level": "warn"}})
    out = server._fleet_activity("main")
    assert out["lanes"]["vela"]["attention"]["level"] == "warn"


# ------------------------------------------------------------------------- the card

def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


@needs_node
def test_the_card_shows_nothing_until_warn_and_says_how_long():
    js = _block(INDEX, "function attentionView(") + "\nconsole.log(JSON.stringify(["
    js += "attentionView({level: 'ok', idle_s: 600}, 'vela'),"
    js += "attentionView({level: 'warn', idle_s: 2700}, 'vela'),"
    js += "attentionView({level: 'starved', idle_s: 4320}, 'vela'), attentionView(null, 'vela')]));"
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert out[0] is None and out[3] is None
    assert out[1] == {"level": "warn", "title": "your last word with vela: 45m ago"}
    assert out[2] == {"level": "starved", "title": "your last word with vela: 1h12m ago"}


def test_the_card_paints_it_on_the_top_edge():
    assert "attnbar" in INDEX and ".laneorb .attnbar" in INDEX
    painter = INDEX[INDEX.index('nm.className = "nm";'):]
    assert "attentionView(" in painter[:4000]
