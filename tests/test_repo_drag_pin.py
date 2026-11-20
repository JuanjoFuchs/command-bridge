"""He can drag a repo box on the fleet canvas, and it stays where he put it.

JJ, 2026-09-22 (dev.jsonl turns 6199-6201): *"I think you should allow me to move the repos in the canvas
so that I can position them accordingly because there's something wrong with the forces and the collision
math ... only Vega agent is touching the files in that repo. So it doesn't make sense that the repo is so
far away from that agent."* Part (b), owner-aware slots, shipped then; this is part (a).

A drag that starts on a repo box moves that box (its dots carried); anywhere else still pans. On the drop a
box is nudged to the nearest free spot: never over the agent cards (JJ, 2026-09-21: no repo inside the
grid) nor over another repo. The pin is kept server-side, beside the hidden repos (spec 045), so it
survives a reload, a restart and another device. A double-click / double-tap ON A PINNED BOX unpins it;
double-tap on empty canvas still re-fits (vela, 2026-11-13). `fleet unpin` does it from the CLI.
"""
import json
import pathlib
import shutil
import subprocess
import types

import pytest

from command_bridge import cli, fleet, server

INDEX = (pathlib.Path(server.WEB_DIR) / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return tmp_path


# ------------------------------------------------------------------------- where a pin lives

def test_a_pin_persists_beside_the_hidden_repos(home):
    assert fleet.load_pins() == {}
    fleet.save_pin("command-bridge", 120.5, -40)
    fleet.save_pin("notes", -300, 80)
    assert fleet.load_pins() == {"command-bridge": [120.5, -40.0], "notes": [-300.0, 80.0]}
    assert pathlib.Path(fleet.pins_path()).parent == pathlib.Path(fleet.hidden_path()).parent
    fleet.save_pin("command-bridge", 10, 10)                      # a second drag moves it
    assert fleet.load_pins()["command-bridge"] == [10.0, 10.0]


def test_unpin_by_name_or_all(home):
    fleet.save_pin("command-bridge", 1, 2)
    fleet.save_pin("notes", 3, 4)
    out = fleet.unpin_repos(["COMMAND-BRIDGE", "nope"])
    assert out["removed"] == ["command-bridge"] and out["not_pinned"] == ["nope"]
    assert list(fleet.load_pins()) == ["notes"]
    assert fleet.unpin_repos([], everything=True)["removed"] == ["notes"]
    assert fleet.load_pins() == {}


def test_a_bad_pin_file_pins_nothing(home):
    p = pathlib.Path(fleet.pins_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{not json", encoding="utf-8")
    assert fleet.load_pins() == {}
    p.write_text(json.dumps({"pins": {"a": [1, "x"], "b": [1, 2], "": [0, 0]}}), encoding="utf-8")
    assert fleet.load_pins() == {"b": [1.0, 2.0]}


def test_the_cli_unpins(home):
    fleet.save_pin("command-bridge", 1, 2)
    out = cli.cmd_fleet(types.SimpleNamespace(fleet_action="unpin", repos=["command-bridge"], all=False))
    assert out["removed"] == ["command-bridge"]
    refused = cli.cmd_fleet(types.SimpleNamespace(fleet_action="unpin", repos=[], all=False))
    assert refused["code"] == "invalid_input"
    assert "unpin" in json.dumps(cli.DESCRIBE["commands"]["fleet"])


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


def _post(state, body):
    import asyncio
    resp = asyncio.run(server.handle_fleet_pin(_Req(state, body)))
    return resp.status, json.loads(resp.body)


def test_the_page_pins_and_unpins_through_the_server(home):
    st = server.TunnelState("t", token=None, gate_enabled=False)
    assert _post(st, {"repo": "command-bridge", "x": 12, "y": -7})[0] == 200
    assert fleet.load_pins() == {"command-bridge": [12.0, -7.0]}
    assert _post(st, {"repo": "command-bridge", "x": "nan", "y": 0})[0] == 400
    assert _post(st, {"repo": "", "x": 1, "y": 1})[0] == 400
    status, body = _post(st, {"repo": "command-bridge", "unpin": True})
    assert status == 200 and body["pins"] == {}


def test_the_fleet_payload_carries_the_pins(home, monkeypatch):
    monkeypatch.setattr(fleet, "cached_board", lambda wait=False: {"server_epoch": 1.0, "lanes": []})
    monkeypatch.setattr(fleet, "retain_since", lambda *a, **k: 0.0)
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: set())
    fleet.save_pin("command-bridge", 5, 6)
    assert server._fleet_activity("main")["pins"] == {"command-bridge": [5.0, 6.0]}
    assert "pins: msg.pins" in INDEX, "the lane_activity push keeps the pins too, not only the ready frame"


# ------------------------------------------------------------------------- the page's pure pieces

def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _node(js):
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@needs_node
def test_the_box_under_the_pointer_is_the_one_drawn_last():
    js = _block(INDEX, "function repoAt(") + "\nconst R = [" \
        "{repo: 'a', box: {x0: 0, y0: 0, x1: 100, y1: 100}}," \
        "{repo: 'b', box: {x0: 50, y0: 50, x1: 150, y1: 150}}, {repo: 'c'}];\n" \
        "console.log(JSON.stringify([repoAt(10, 10, R), repoAt(60, 60, R), repoAt(140, 140, R), repoAt(300, 5, R)]));"
    assert _node(js) == ["a", "b", "b", None]


@needs_node
def test_a_drop_is_nudged_to_the_nearest_free_spot():
    js = _block(INDEX, "function nudgeFree(") + "\nconsole.log(JSON.stringify([" \
        "nudgeFree({x0: 0, y0: 0, x1: 100, y1: 50}, [{x0: 500, y0: 500, x1: 600, y1: 600}])," \
        "nudgeFree({x0: 0, y0: 0, x1: 100, y1: 50}, [{x0: 80, y0: 0, x1: 300, y1: 50}])," \
        "nudgeFree({x0: 0, y0: 0, x1: 100, y1: 50}, [{x0: -400, y0: -10, x1: 400, y1: 30}])]));"
    free, side, below = _node(js)
    assert free == {"dx": 0, "dy": 0}
    assert side["dx"] < 0 and abs(side["dx"]) <= 32 and side["dy"] == 0          # out the near side
    assert below["dx"] == 0 and 30 <= below["dy"] <= 48                          # out below the card row


@needs_node
def test_the_nudge_clears_every_obstacle_at_once():
    js = _block(INDEX, "function nudgeFree(") + "\nconst r = {x0: 0, y0: 0, x1: 100, y1: 50};\n" \
        "const obs = [{x0: -20, y0: -20, x1: 120, y1: 20}, {x0: -20, y0: 30, x1: 120, y1: 90}];\n" \
        "const m = nudgeFree(r, obs);\n" \
        "const hit = obs.some(o => r.x0 + m.dx < o.x1 && r.x1 + m.dx > o.x0 && r.y0 + m.dy < o.y1 && r.y1 + m.dy > o.y0);\n" \
        "console.log(JSON.stringify({hit}));"
    assert _node(js) == {"hit": False}


@needs_node
def test_a_box_walled_in_on_every_side_still_gets_out():
    # Dropped on a box whose four exits each land on another box: one hop is never enough.
    js = _block(INDEX, "function nudgeFree(") + "\nconst r = {x0: 0, y0: 0, x1: 100, y1: 50};\n" \
        "const obs = [{x0: -10, y0: -10, x1: 110, y1: 60}, {x0: -200, y0: -10, x1: -15, y1: 60}," \
        "{x0: 115, y0: -10, x1: 300, y1: 60}, {x0: -10, y0: -200, x1: 110, y1: -5}, {x0: -10, y0: 65, x1: 110, y1: 200}];\n" \
        "const m = nudgeFree(r, obs);\n" \
        "const hit = obs.some(o => r.x0 + m.dx < o.x1 && r.x1 + m.dx > o.x0 && r.y0 + m.dy < o.y1 && r.y1 + m.dy > o.y0);\n" \
        "console.log(JSON.stringify({hit}));"
    assert _node(js) == {"hit": False}


def test_a_pin_far_off_the_canvas_is_clamped(home):
    # mizar on b81e79e: nothing bounded a pin, so a bad drop or a hand-edited file could put a box anywhere.
    st = server.TunnelState("t", token=None, gate_enabled=False)
    assert _post(st, {"repo": "a", "x": 1e12, "y": -1e12})[0] == 200
    lim = fleet.PIN_LIMIT
    assert fleet.load_pins()["a"] == [lim, -lim] and 1000 <= lim <= 100000
    p = pathlib.Path(fleet.pins_path())
    p.write_text(json.dumps({"pins": {"b": [5e9, 3]}}), encoding="utf-8")   # a file edited by hand
    assert fleet.load_pins() == {"b": [float(lim), 3.0]}


@needs_node
def test_a_pin_from_another_device_is_shown_clear_of_this_layouts_cards():
    # mizar on b81e79e: a pin made on the laptop can land under the phone's card band. Shown clear of it here;
    # the stored pin is untouched, and once the band is gone the box is shown back at its pin.
    js = _block(INDEX, "function nudgeFree(") + "\n" + _block(INDEX, "function pinShown(") + "\n" \
        "const pin = [100, 100], band = [{x0: -1e6, y0: -1e6, x1: 1e6, y1: 120}];\n" \
        "const box = {x0: 50, y0: 80, x1: 250, y1: 180};\n" \
        "const a = pinShown(pin, box, [100, 100], band, 2);\n" \
        "const shown = {x0: box.x0 + a.off[0] * 2, y0: box.y0 + a.off[1] * 2, x1: box.x1 + a.off[0] * 2, y1: box.y1 + a.off[1] * 2};\n" \
        "const clear = !band.some(o => shown.x0 < o.x1 && shown.x1 > o.x0 && shown.y0 < o.y1 && shown.y1 > o.y0);\n" \
        "const b = pinShown(pin, shown, [a.x, a.y], [], 2);\n" \
        "const far = pinShown([100, 300], box, [100, 100], band, 2);\n" \
        "console.log(JSON.stringify({a, clear, b, far, pin}));"
    out = _node(js)
    assert out["clear"] and out["a"]["y"] > 100 and out["a"]["x"] == 100
    assert out["pin"] == [100, 100]
    assert out["b"] == {"x": 100, "y": 100, "off": [0, 0]}, "the band gone: shown back at its pin"
    assert out["far"] == {"x": 100, "y": 300, "off": [0, 0]}, "a pin moved (another device) is measured where it is now"


@needs_node
def test_only_the_title_row_starts_a_box_drag():
    # mizar's browser slot, 2026-11-13 (a REGRESSION): on a landscape phone the boxes cover most of the canvas,
    # so a one-finger drag anywhere on one moved the box instead of panning, and every stray drag pinned a box
    # that followed him to every device (repotree C2 went red). vela: a box drags only from its title row.
    js = _block(INDEX, "function repoAt(") + "\n" + _block(INDEX, "function titleRow(") + "\n" \
        "const box = {x0: 0, y0: 0, x1: 200, y1: 150};\n" \
        "const R = [{repo: 'a', box: titleRow(box, 24)}];\n" \
        "console.log(JSON.stringify([repoAt(100, 10, R), repoAt(100, 23, R), repoAt(100, 60, R), repoAt(100, 140, R)]));"
    assert _node(js) == ["a", "a", None, None]


def test_the_press_hit_tests_title_rows_not_whole_boxes():
    press = INDEX[INDEX.index("// ON A REPO BOX"):][:600]
    assert "titleBox" in press and ".box" not in press.replace("titleBox", "")


def test_the_canvas_wires_drag_pin_and_unpin():
    assert "repoAt(" in INDEX and "nudgeFree(" in INDEX
    assert '"/fleet/pin"' in INDEX
    pack = INDEX[INDEX.index("const cells = repoNames"):][:400]
    assert "pinned" in pack, "the packer leaves pinned boxes out and packs the rest"
