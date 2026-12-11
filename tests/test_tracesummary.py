"""tracesummary.py prints event names, times and the numeric memory counters of a Chrome trace, never its arguments."""
import gzip
import json
import pathlib
import subprocess
import sys

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "tracesummary.py"


def test_names_times_and_counters_only(tmp_path):
    ev = [{"name": "FunctionCall", "ph": "X", "ts": 1_000_000, "dur": 5000,
           "args": {"data": {"url": "http://127.0.0.1:8765/?token=abc123secret", "functionName": "his words"}}},
          {"name": "Paint", "ph": "X", "ts": 1_100_000, "dur": 2000, "args": {"data": {"frame": "F1"}}},
          {"name": "UpdateCounters", "ph": "I", "ts": 1_200_000,
           "args": {"data": {"jsHeapSizeUsed": 50 * 2**20, "nodes": 3000, "documents": 4, "jsEventListeners": 90,
                             "url": "http://x/?token=abc123secret"}}},
          {"name": "http://127.0.0.1:8765/?token=abc123secret", "ph": "X", "ts": 1_300_000, "dur": 10}]
    p = tmp_path / "Trace-made-up.json.gz"
    with gzip.open(p, "wt", encoding="utf-8") as fh:
        json.dump({"traceEvents": ev}, fh)
    out = subprocess.run([sys.executable, str(SCRIPT), str(p)], capture_output=True, text=True, check=True).stdout
    r = json.loads(out)
    assert r["top_by_time_ms"][0] == {"name": "FunctionCall", "ms": 5.0, "count": 1}
    assert r["counters"]["last"] == {"t_s": 0.2, "jsHeapSizeUsed": 50 * 2**20, "documents": 4, "nodes": 3000,
                                     "jsEventListeners": 90}
    assert r["last_events"][-1]["name"] == "[other]"
    for bad in ("abc123secret", "his words", "token", "8765", "http", "F1"):
        assert bad not in out, bad


def test_a_token_shaped_event_or_thread_name_never_prints(tmp_path):
    tok = "q7Xk2PmZ9vR4tL8wN3bY6cH1"
    ev = [{"name": tok, "cat": "blink.user_timing", "ph": "R", "ts": 1_000_000},           # a performance.mark
          {"name": tok, "cat": "disabled-by-default-devtools.timeline", "ph": "X", "ts": 1_000_100, "dur": 900},
          {"name": "V8.GC_SCAVENGER", "ph": "X", "ts": 1_000_200, "dur": 50},
          {"name": "thread_name", "ph": "M", "pid": 1, "tid": 2, "args": {"name": tok}},
          {"name": "RunTask", "ph": "X", "pid": 1, "tid": 2, "ts": 1_000_300, "dur": 700}]
    p = tmp_path / "Trace-tok.json"
    p.write_text(json.dumps(ev), encoding="utf-8")
    out = subprocess.run([sys.executable, str(SCRIPT), str(p)], capture_output=True, text=True, check=True).stdout
    assert tok not in out
    r = json.loads(out)
    names = {x["name"] for x in r["top_by_time_ms"]}
    assert {"[other]", "V8.GC_SCAVENGER", "RunTask"} <= names
    assert r["busy_ms_by_thread"][0]["thread"] == "[other]"


def test_animation_frames_are_counted_per_frame_by_label_never_by_url(tmp_path):
    ev = [{"name": "TracingStartedInBrowser", "ph": "I", "ts": 1, "args": {"data": {"frames": [
              {"frame": "A1", "url": "http://127.0.0.1:8765/tni/?token=abc123secret"},
              {"frame": "B2", "url": "http://127.0.0.1:8765/ui?token=abc123secret"}]}}},
          {"name": "thread_name", "ph": "M", "pid": 7, "tid": 1, "args": {"name": "CrRendererMain"}},
          {"name": "RunTask", "ph": "X", "pid": 7, "tid": 1, "ts": 10, "dur": 3000}]
    ev += [{"name": "FireAnimationFrame", "ph": "X", "ts": 20 + i, "dur": 1, "args": {"data": {"frame": "A1"}}}
           for i in range(3)]
    ev += [{"name": "FireAnimationFrame", "ph": "X", "ts": 40, "dur": 1, "args": {"data": {"frame": "B2"}}}]
    p = tmp_path / "Trace-frames.json"
    p.write_text(json.dumps(ev), encoding="utf-8")
    out = subprocess.run([sys.executable, str(SCRIPT), str(p)], capture_output=True, text=True, check=True).stdout
    r = json.loads(out)
    assert r["animation_frames_by_frame"] == {"colony": 3, "ui": 1}
    assert r["busy_ms_by_thread"][0] == {"thread": "CrRendererMain", "pid": 7, "ms": 3.0}
    assert "abc123secret" not in out and "A1" not in out
