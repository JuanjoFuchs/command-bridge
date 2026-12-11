"""__NAME__'s protocol, proven without CB or a browser: its action answers the live protocol, refuses plainly, carries no
clock, and its page script parses. Copy beside the frame's source and add the tests of your own `view`.

    python -m pytest <frame source dir>/test_frame.py -q
"""
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import action  # noqa: E402


def _run(monkeypatch, req, src=None):
    monkeypatch.setattr(action, "sources", lambda: src if src is not None else {})
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(req)))
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", type("O", (), {"buffer": out})())
    assert action.main() == 0
    return json.loads(out.getvalue())


REQ = {"action": "refresh", "args": {}, "data": {}, "lane": "lane-a", "context": {"running_lanes": ["lane-a", "lane-b"]}}


def test_refresh_answers_the_whole_state(monkeypatch):
    got = _run(monkeypatch, REQ)
    assert "state" in got["data"] and "error" not in got


def test_the_same_inputs_give_the_same_data_so_nothing_is_rewritten(monkeypatch):
    import time
    first = _run(monkeypatch, REQ)["data"]
    time.sleep(0.05)                     # past the clock's tick (15.6 ms on Windows), so a clock in the data shows
    assert _run(monkeypatch, REQ)["data"] == first, "no clock in the data: an unchanged answer writes nothing"


def test_show_keeps_its_pick_and_refresh_keeps_the_last_one(monkeypatch):
    shown = _run(monkeypatch, {**REQ, "action": "show", "args": {"pick": "x"}})["data"]
    again = _run(monkeypatch, {**REQ, "data": shown})["data"]
    assert shown["state"].get("pick") == "x" and again["state"].get("pick") == "x"


def test_an_unknown_action_is_refused_plainly(monkeypatch):
    got = _run(monkeypatch, {**REQ, "action": "nope"})
    assert got["error"]["code"] == "unknown_action" and got["error"]["message"]


def test_the_live_manifest_follows_the_rules():
    m = json.loads((HERE / "live.json").read_text(encoding="utf-8"))
    for name, a in m["actions"].items():
        assert a["argv"][0] in ("{python}", "{node}"), name
        assert (HERE / a["argv"][1]).is_file(), f"{name} runs a script in the frame's own folder"
        if "every_s" in a:
            assert a["every_s"] >= 60 and a["args"] == [], f"{name}: a scheduled action takes no args, 60 s at least"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_page_script_parses_and_writes_text_only_with_textContent(tmp_path):
    import re
    src = (HERE / "index.html").read_text(encoding="utf-8")
    (script,) = re.findall(r"<script>(.*?)</script>", src, re.S)
    js = tmp_path / "page.js"
    js.write_text(script, encoding="utf-8")
    subprocess.run(["node", "--check", str(js)], check=True)
    assert ".innerHTML" not in script and ".outerHTML" not in script and "insertAdjacentHTML" not in script, \
        "data.json is not pinned: its text goes in with textContent only"
