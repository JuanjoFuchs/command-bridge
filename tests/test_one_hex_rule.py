"""One colour rule, `colors.is_hex`: a lane colour is `#rgb` or `#rrggbb` (spec 029 NFR1: colour is arithmetic on hex
values), and every reader of the roster's hues uses it, so what the page paints is what clashes and doctor checked.

procyon, 2026-11-14 (vela 14:18 go). Before, the rule was "whatever `_lab` happens to parse": `abc` with no `#`,
`#fffff`, `#fffffff` and `#+f+f+f` all passed `_is_hex` and were compared, while the page (CSS) can't paint them;
and `red`, which CSS paints, was skipped by `clashes` but still painted, so a lane could sit on screen in a colour
no check ever compared. Now a roster hue the rule rejects is not used: that lane takes an assigned palette hue like
any unrostered lane (painted, compared, kept), and doctor names the bad hue so it gets fixed in the roster.
"""
import json

import pytest

from command_bridge import cli, colors, config

GOOD = ["#abc", "#ABC", "#a0785a", "#A0785A"]
BAD = ["abc", "a0785a", "#ab", "#abcd", "#fffff", "#fffffff", "#+f+f+f", "red", "", "   ", "#zzzzzz", "#0x1234",
       "# a b c", "#a bc", "# abc"]
PADDED = [" #abc", "#abc ", "#abc\n", "\t#a0785a  "]
"""mizar on e782037 (vela 14:24): CSS paints ' #abc ' fine, so a stray space in the roster must not recolour a
lane. Surrounding whitespace is stripped; whitespace inside is still refused."""


@pytest.mark.parametrize("value", GOOD)
def test_hash_rgb_and_hash_rrggbb_pass(value):
    assert colors.is_hex(value)


@pytest.mark.parametrize("value", BAD)
def test_anything_else_fails(value):
    assert not colors.is_hex(value)


@pytest.mark.parametrize("value", PADDED)
def test_surrounding_whitespace_is_stripped_not_refused(value):
    assert colors.is_hex(value)
    assert colors.delta_e(value, value.strip()) == 0


def test_a_padded_roster_hue_keeps_its_lane_colour_and_goes_out_trimmed(roster):
    roster({"magnus": " #3a6df0 ", "lyra": "#d04545\n"})
    assert config.lane_colors() == {"magnus": "#3a6df0", "lyra": "#d04545"}
    got, assigned = colors.resolve(["magnus"], {"magnus": " #3a6df0 "}, {})
    assert got == {"magnus": "#3a6df0"} and assigned == {}
    c = cli._roster_colours_check()
    assert c["status"] == "ok" and "not a hex colour" not in c["detail"], c


@pytest.mark.parametrize("value", [None, 123, ["#abc"]])
def test_a_non_string_fails_never_raises(value):
    assert not colors.is_hex(value)


@pytest.mark.parametrize("value", BAD)
def test_delta_e_refuses_what_the_rule_refuses(value):
    with pytest.raises(ValueError):
        colors.delta_e(value, "#000000")


def test_a_roster_agent_with_a_bad_hue_takes_an_assigned_one():
    got, assigned = colors.resolve(["magnus", "lyra"], {"magnus": "#3a6df0", "lyra": "abc"}, {})
    assert got["magnus"] == "#3a6df0"
    assert colors.is_hex(got["lyra"]) and got["lyra"] in colors.PALETTE
    assert assigned == {"lyra": got["lyra"]}                 # kept by name, like any unrostered lane
    assert colors.delta_e(got["lyra"], "#3a6df0") >= config.LANE_COLOR_MIN_DE


@pytest.fixture
def roster(tmp_path, monkeypatch):
    path = tmp_path / "roster.json"
    monkeypatch.setenv("COMMAND_BRIDGE_ROSTER", str(path))

    def write(hues):
        path.write_text(json.dumps({"agents": {n: {"hue": h} for n, h in hues.items()}}), encoding="utf-8")
    return write


def test_the_roster_hands_out_only_hues_the_rule_passes(roster):
    """config.lane_colors() is what the server sends the page (and the attention history paints): a bad hue never
    leaves it."""
    roster({"magnus": "#3a6df0", "a": "abc", "b": "#fffff", "c": "red", "d": "#abc", "e": 123})
    assert config.lane_colors() == {"magnus": "#3a6df0", "d": "#abc"}


def test_doctor_names_every_bad_hue_the_page_will_not_use(roster):
    roster({"magnus": "#3a6df0", "a": "abc", "b": "#fffff", "c": "red", "e": 123})
    c = cli._roster_colours_check()
    assert c["ok"] and c["status"] == "degraded"
    assert "not a hex colour: a 'abc', b '#fffff', c 'red', e 123" in c["detail"]
    assert "#rgb" in c["remedy"] and "#rrggbb" in c["remedy"]
