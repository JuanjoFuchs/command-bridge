"""A histogram of HIS attention: which lanes he gave it to, and how that shifted through the day.

JJ, 2026-09-22 (dev.jsonl turns 6151-6159), sharpened by vela 2026-11-13: "the histogram, which is not about
the agents but about ME. About how I provide my attention throughout and who I give more attention and who I
give less, and how it shifts ... a histogram of stat columns, each representing time or turns or attention given
to each lane through time."

Attention is what the card's starvation cue reads: his ADDRESSED turns to a lane, and the clips from a lane that
PLAYED to him. `command-bridge attention` buckets both per lane (15 min by default); `--show` writes a
Vega-Lite frame (real data is a chart, per the canvas guide), stacked by lane in each lane's card colour.

The honest caveat (vela): in liaison mode he addresses only the liaison, so attention he gives a worker through
its lead is not in this data. The frame's title and describe say so, so a one-colour chart is not misread.
"""
import json
import pathlib
import types

import pytest

from command_bridge import attention_history as ah
from command_bridge import cli, store

T0 = 1_800_000_000.0          # a bucket edge (divisible by 900)


def _wall(t):
    import datetime as dt
    return dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def _turn(t, lane, addressed=True, dur=2.0, **kw):
    o = {"id": int(t), "t_start": 100.0, "t_end": 100.0 + dur, "text": "x", "addressed": addressed,
         "wall": _wall(t), **kw}
    if lane is not ...:
        o["lane"] = lane
    return o


def _played(t, lane):
    return {"stage": "played", "lane": lane, "wall": _wall(t)}


def test_turns_and_heard_clips_are_bucketed_per_lane():
    turns = [_turn(T0 + 10, "magnus"), _turn(T0 + 899, "magnus", dur=3.5), _turn(T0 + 900, "orion"),
             _turn(T0 + 950, "magnus", addressed=False),           # not to an agent: not his attention to one
             _turn(T0 + 960, None)]                                 # refused: reached no lane
    played = [_played(T0 + 20, "magnus"), _played(T0 + 1000, "orion"), _played(T0 + 1001, "orion")]
    out = ah.bucket(turns, played, start=T0, end=T0 + 1800, bucket_s=900, default_lane="magnus")
    assert out["bucket_s"] == 900 and [b["start"] for b in out["buckets"]] == [T0, T0 + 900]
    first, second = out["buckets"]
    assert first["lanes"] == {"magnus": {"turns": 2, "spoken_s": 5.5, "heard": 1}}
    assert second["lanes"] == {"orion": {"turns": 1, "spoken_s": 2.0, "heard": 2}}


def test_a_turn_from_before_lanes_belongs_to_the_default_lane_and_the_window_bounds_it():
    turns = [_turn(T0 + 5, ...), _turn(T0 - 5, "magnus"), _turn(T0 + 1800, "magnus")]
    out = ah.bucket(turns, [], start=T0, end=T0 + 1800, bucket_s=900, default_lane="claude")
    assert out["buckets"][0]["lanes"] == {"claude": {"turns": 1, "spoken_s": 2.0, "heard": 0}}
    assert out["buckets"][1]["lanes"] == {}


def test_the_frame_is_a_stacked_vega_lite_chart_in_the_card_colours():
    out = ah.bucket([_turn(T0 + 10, "magnus"), _turn(T0 + 950, "orion")], [_played(T0 + 20, "magnus")],
                    start=T0, end=T0 + 1800, bucket_s=900, default_lane="magnus")
    spec = ah.vega_spec(out, {"magnus": "#3b6fe0"}, liaison_mode=False)
    assert spec["$schema"].startswith("https://vega.github.io/schema/vega-lite/")
    assert spec["mark"]["type"] == "bar"
    enc = spec["encoding"]
    assert enc["y"]["aggregate"] == "sum" and enc["color"]["field"] == "lane"
    assert enc["color"]["scale"]["domain"] == ["magnus", "orion"]
    assert enc["color"]["scale"]["range"][0] == "#3b6fe0" and enc["color"]["scale"]["range"][1].startswith("#")
    rows = spec["data"]["values"]
    assert {(r["lane"], r["kind"], r["n"]) for r in rows} == {("magnus", "turns", 1), ("magnus", "heard", 1),
                                                                  ("orion", "turns", 1)}
    assert "liaison" not in json.dumps(spec["title"])
    assert len(enc["x"]["scale"]["domain"]) == 2, "every bucket is on the axis"


def test_only_a_played_stamp_counts_as_heard():
    # mizar on e52876c: a plant dropping the stage filter stayed green. A clip synthesized or spoken is not
    # one he HEARD; only the page's `played` receipt is.
    others = [{"stage": s, "lane": "magnus", "wall": _wall(T0 + 30)} for s in ("synthesized", "spoken", "say_requested")]
    out = ah.bucket([], others + [_played(T0 + 40, "magnus")], start=T0, end=T0 + 900, bucket_s=900,
                    default_lane="magnus")
    assert out["buckets"][0]["lanes"] == {"magnus": {"turns": 0, "spoken_s": 0.0, "heard": 1}}


def _timing_log(path, walls_played, filler_lines=0, filler_bytes=200):
    rows = [json.dumps({"stage": "watch_open", "wall": _wall(T0), "pad": "x" * filler_bytes})] * filler_lines
    rows += [json.dumps(_played(t, "magnus")) for t in walls_played]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def test_heard_is_read_back_as_far_as_the_window_reaches(tmp_path):
    # mizar on e52876c: reading only the last 8 MB silently undercounted heard on a long window's early days.
    log = tmp_path / "t.jsonl"
    old, new = T0 - 6 * 86400, T0
    rows = [json.dumps({"stage": "watch_open", "wall": _wall(old - 3600)})]      # the log reaches past the window
    rows += [json.dumps(_played(old, "magnus"))]
    rows += [json.dumps({"stage": "watch_open", "wall": _wall(T0 - 3 * 86400), "pad": "x" * 500})] * 400
    rows += [json.dumps(_played(new, "magnus"))]
    log.write_text("\n".join(rows) + "\n", encoding="utf-8")
    got, heard_from = ah.read_played(str(log), since=old - 60, chunk=4096)
    assert [ah._epoch(o["wall"]) for o in got] == [old, new], "the old clip, far behind the tail, is read"
    assert heard_from is None, "the window is fully covered"


def test_a_log_that_starts_after_the_window_says_where_heard_begins(tmp_path):
    log = tmp_path / "t.jsonl"
    _timing_log(log, [T0, T0 + 60])
    got, heard_from = ah.read_played(str(log), since=T0 - 7 * 86400, chunk=4096)
    assert len(got) == 2 and heard_from == T0, "heard data only goes back to the log's first record"


def test_the_cli_reports_where_heard_data_starts(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    from command_bridge import timing
    _timing_log(pathlib.Path(timing.path("main")), [T0])
    out = cli.cmd_attention(types.SimpleNamespace(session="main", hours=24 * 365 * 3, bucket=60 * 24,
                                                   show=False, lane=None))
    assert out["heard_from"] == T0


def test_a_window_across_midnight_dates_its_labels_so_none_repeat():
    # vela 13:57: he'll want "this week", and HH:MM alone repeats every day.
    import datetime as dt
    midnight = dt.datetime(2026, 11, 12, 22, 0).astimezone().timestamp()
    out = ah.bucket([], [], start=midnight, end=midnight + 3 * 86400, bucket_s=3600, default_lane="magnus")
    labels = ah.vega_spec(out, {}, liaison_mode=False)["encoding"]["x"]["scale"]["domain"]
    assert len(labels) == len(set(labels)) == 72
    assert labels[0] == "Thu 12 22:00" and labels[2] == "Fri 13 00:00"
    one_day = ah.bucket([], [], start=T0, end=T0 + 1800, bucket_s=900, default_lane="magnus")
    assert all(len(x) == 5 for x in ah.vega_spec(one_day, {}, liaison_mode=False)["encoding"]["x"]["scale"]["domain"]), \
        "a window inside one day keeps the short HH:MM"


def test_an_empty_bucket_still_has_its_column_on_the_axis():
    out = ah.bucket([_turn(T0 + 1810, "magnus")], [], start=T0, end=T0 + 2700, bucket_s=900, default_lane="magnus")
    spec = ah.vega_spec(out, {}, liaison_mode=False)
    assert len(spec["encoding"]["x"]["scale"]["domain"]) == 3 and len(spec["data"]["values"]) == 1


def test_in_liaison_mode_the_title_says_what_the_chart_cannot_show():
    out = ah.bucket([_turn(T0 + 10, "magnus")], [], start=T0, end=T0 + 900, bucket_s=900, default_lane="magnus")
    title = json.dumps(ah.vega_spec(out, {}, liaison_mode=True)["title"])
    assert "liaison" in title and "lead" in title


def test_an_empty_window_says_so():
    out = ah.bucket([], [], start=T0, end=T0 + 900, bucket_s=900, default_lane="magnus")
    assert out["empty"] is True
    assert "no attention" in json.dumps(ah.vega_spec(out, {}, liaison_mode=False)["title"]).lower()


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_ROSTER", raising=False)
    return tmp_path


def _args(**kw):
    base = {"session": "main", "hours": 8.0, "bucket": 15, "show": False, "lane": None}
    return types.SimpleNamespace(**{**base, **kw})


def test_the_cli_reads_the_session_logs_and_writes_the_frame(home):
    store.append_turn("main", "hey orion", 0.0, 2.0, True, lane="orion", stamp_lane=True)
    out = cli.cmd_attention(_args())
    assert out["bucket_s"] == 900 and any(b["lanes"].get("orion") for b in out["buckets"])
    shown = cli.cmd_attention(_args(show=True, lane="procyon"))
    spec = json.loads(open(shown["frame"], encoding="utf-8").read())
    assert shown["frame"].replace("\\", "/").endswith("main.canvas/procyon/attention-histogram.vl.json")
    assert spec["mark"]["type"] == "bar"
    refused = cli.cmd_attention(_args(show=True, lane=None))
    assert refused["code"] == "invalid_input"


def test_describe_names_the_verb_and_the_caveat():
    d = json.dumps(cli.DESCRIBE["commands"]["attention"])
    assert "--show" in d and "liaison" in d
