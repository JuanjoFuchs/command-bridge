"""`doctor` checks the roster's colours against the spec-029 floor, so a clashing new agent is seen at once.

procyon, 2026-11-14 (vela 13:56 go): the four re-colours shipped (vault dbefd9d), but nothing stopped the next
agent added to the roster with a hue under the ΔE 15 floor: test_lane_order_colors never reads the real roster,
and only the /lane reply reports clashes, to whoever looks. `doctor` is the first thing an agent runs.
Cheap by design (vela): it reads the roster file and does colour arithmetic, never loading a voice engine.
"""
import json
import subprocess
import sys

import pytest

from command_bridge import cli, config


@pytest.fixture
def roster(tmp_path, monkeypatch):
    path = tmp_path / "roster.json"
    monkeypatch.setenv("COMMAND_BRIDGE_ROSTER", str(path))

    def write(hues):
        path.write_text(json.dumps({"agents": {n: {"hue": h} for n, h in hues.items()}}), encoding="utf-8")
    return write


def test_a_roster_clear_of_the_floor_passes(roster):
    roster({"magnus": "#3a6df0", "lyra": "#d04545", "castor": "#45d345"})
    c = cli._roster_colours_check()
    assert c["name"] == "roster_colours" and c["ok"] and c["status"] == "ok"


def test_a_pair_under_the_floor_is_named_with_its_delta_and_a_hue_to_use(roster):
    roster({"magnus": "#3a6df0", "hubble": "#a0785a", "procyon": "#b08968"})    # 6.5 apart (11-13)
    c = cli._roster_colours_check()
    assert c["ok"] and c["status"] == "degraded"                  # cosmetic: never fails doctor
    assert "hubble" in c["detail"] and "procyon" in c["detail"] and "6.5" in c["detail"]
    assert f"{config.LANE_COLOR_MIN_DE:g}" in c["detail"]
    assert "#" in c["remedy"] and "agent-roster" not in c["remedy"] or "hue" in c["remedy"]


def test_a_bad_hue_beside_a_clash_is_named_never_a_crash(roster):
    """mizar's probe roster, 2026-11-14 on 24b7083: the remedy's palette search ran delta_e on non-hex hues."""
    roster({"a": "#ff0000", "b": "#fe0101", "c": "red", "d": "#zzzzzz", "e": "#abc"})
    c = cli._roster_colours_check()
    assert c["ok"] and c["status"] == "degraded"
    assert "a" in c["detail"] and "b" in c["detail"]                      # the real clash
    # The same rule `clashes` uses (colors._is_hex): "red" and "#zzzzzz" are skipped and named; "#abc" is the
    # CSS shorthand that rule accepts, so it is compared like any other hue.
    assert "not a hex colour: c 'red', d '#zzzzzz'" in c["detail"]


def test_a_roster_that_cannot_be_read_is_said_never_all_clear(tmp_path, monkeypatch):
    """mizar: a missing or unreadable COMMAND_BRIDGE_ROSTER read as '0 hues, all clear'."""
    monkeypatch.setenv("COMMAND_BRIDGE_ROSTER", str(tmp_path / "missing.json"))
    c = cli._roster_colours_check()
    assert c["ok"] and c["status"] == "degraded" and "can't be read" in c["detail"]
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("COMMAND_BRIDGE_ROSTER", str(bad))
    c = cli._roster_colours_check()
    assert c["status"] == "degraded" and "can't be read" in c["detail"]


def test_no_roster_is_said_not_failed(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_ROSTER", "")
    c = cli._roster_colours_check()
    assert c["ok"] and c["status"] == "info"
    # Every check that is not plainly ok carries a remedy, info included (test_cli_surface's doctor contract):
    # the empty one broke it on every machine with no roster.
    assert c["remedy"] and "COMMAND_BRIDGE_ROSTER" in c["remedy"]


def test_doctor_carries_the_check(roster, monkeypatch):
    """The whole doctor, with its one model load (the voice check's warm) switched off and made to fail loudly,
    so this test can never be a model load (a heavy run)."""
    from command_bridge import voicecheck
    roster({"hubble": "#a0785a", "procyon": "#b08968"})
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CHECK", "0")
    monkeypatch.setattr(voicecheck.VoiceModel, "warm", lambda self: pytest.fail("doctor loaded the voice-check model"))
    monkeypatch.setattr(cli, "_running_voice_check", lambda _s: cli._check("running_voice", True, "", ""))
    names = [c["name"] for c in cli.cmd_doctor(type("A", (), {"session": None})())["checks"]]
    assert "roster_colours" in names


def test_the_check_loads_no_voice_engine(tmp_path):
    """Run alone in a fresh interpreter: neither sherpa_onnx nor kokoro_onnx nor onnxruntime gets imported."""
    path = tmp_path / "roster.json"
    path.write_text(json.dumps({"agents": {"a": {"hue": "#a0785a"}, "b": {"hue": "#b08968"}}}), encoding="utf-8")
    code = ("import os, sys; os.environ['COMMAND_BRIDGE_ROSTER'] = sys.argv[1];"
            "from command_bridge import cli; cli._roster_colours_check();"
            "print([m for m in ('sherpa_onnx', 'kokoro_onnx', 'onnxruntime') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"
