"""A stale file fades, then stops being drawn on the fleet canvas: by age, not by commit status.

JJ, 2026-09-22 (dev.jsonl turns 6350-6352): "start fading out files that haven't been seen on our log ... for
over X hours ... let's say 24 hours ... so that we don't draw them anymore, whether or not they have been
committed or not." The backlog line was left "PARTLY DONE: whether they then stop drawing is unconfirmed".
This pins both halves.

THE WINDOW IS NOT 24 H ANY MORE, by his own later call: spec 051 (JJ, 2026-10-14 17:20-17:32, "maybe instead
of being fixed time, it should be amount of turns from me ... I would expect that rule to apply to either").
A repo file lives while it was touched within his last FLEET_RETAIN_TURNS (50) addressed turns or the last
hour, whichever reaches further back (`retain_since`, sent on the push as F.repoWin), and never past the
board's own 24 h. A file outside any repo lives 1 h (F.STALE_NOREPO_S). Measured 2026-11-13 14:35: 2.15 h.
The fade runs over the SAME window, so a dot is faint (the 0.15 floor) before it goes.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import server

INDEX = (pathlib.Path(server.WEB_DIR) / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _node(js):
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)


@needs_node
def test_a_file_past_its_window_is_not_drawn_at_all():
    js = _block(INDEX, "function fileLive(") + "\nconst E = 100000, REPO = 7740, NOREPO = 3600;\n" \
        "console.log(JSON.stringify([" \
        "fileLive({in_repo: true, t: E - 60}, E, REPO, NOREPO)," \
        "fileLive({in_repo: true, t: E - REPO}, E, REPO, NOREPO)," \
        "fileLive({in_repo: true, t: E - REPO - 1}, E, REPO, NOREPO)," \
        "fileLive({in_repo: false, t: E - 3000}, E, REPO, NOREPO)," \
        "fileLive({in_repo: false, t: E - 3601}, E, REPO, NOREPO)," \
        "fileLive({in_repo: true}, E, REPO, NOREPO)]));"
    fresh, edge, past, norepo_in, norepo_past, never = _node(js)
    assert fresh and edge, "inside the window, to its edge, it is drawn"
    assert not past, "a repo file unseen past his window is not drawn, committed or not"
    assert norepo_in and not norepo_past, "a no-repo file has its own 1 h window"
    assert not never, "a file with no last-touch time is not live"


def test_fleet_build_skips_a_file_that_is_not_live():
    loop = INDEX[INDEX.index("// STALE DROP"):][:900]
    assert "if (!fileLive(fm, epoch, F.repoWin, F.STALE_NOREPO_S)) continue;" in loop


@needs_node
def test_the_fade_runs_over_the_same_window_and_is_faint_before_the_drop():
    js = ("const F = {ACTIVE_S: 15, STALE_NOREPO_S: 3600, repoWin: 7740};\n" + _block(INDEX, "function fleetAgeFade(")
          + "\nconst f = (age, in_repo = true) => fleetAgeFade({type: 'file', age, cnt: {in_repo}});\n"
          "console.log(JSON.stringify({active: f(5), start: f(16), mid: f(3000), late: f(7000), edge: f(7740),"
          " noRepoEdge: f(3600, false), notFile: fleetAgeFade({type: 'repo', age: 99999})}));")
    got = _node(js)
    assert got["active"] == 1 and got["notFile"] == 1
    assert got["start"] > got["mid"] > got["late"], "it dims as its age grows"
    assert got["edge"] == 0.15 and got["noRepoEdge"] == 0.15, "faint at its window's edge, where the drop is"
