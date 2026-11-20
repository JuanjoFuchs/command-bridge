"""Verbose is the only mode (JJ, 2026-09-02, turn 121): *"we should retire the Verbose toggle because I
have always used Voice Tunnel and now Command Bridge in Verbose mode. So I don't think it makes sense to
keep two modes. This mode should be the only mode."*

The page's button went that day; the CLI kept `command-bridge verbose on|off` and the watch kept a
second, quiet wording for the turns hint, picked by a flag that defaulted OFF on a fresh install — so a
new install ran the mode he retired. Slice 1 (CLI only): one wording, and the verb answers as retired.
The server still stores and sends the flag until slice 2; nothing here reads it.
"""
import types

from command_bridge import cli

LIVE = {"clients": 1, "channel_open": True, "capturing": True, "muted": False}
TURN = [{"id": 1, "text": "do the thing"}]


def test_the_turns_hint_narrates_whatever_the_server_says_about_verbose():
    seen = set()
    for flag in (False, True, None):
        live = {**LIVE, **({} if flag is None else {"verbose": flag})}
        branch, _cmd, hint = cli._next_branch(TURN, live, 4)
        assert branch == "turns"
        assert "before acting" in hint and "--intent" in hint
        assert "stay quiet" not in hint and "without narrating" not in hint
        seen.add(hint)
    assert len(seen) == 1, "one mode, one wording"


def test_the_verbose_verb_is_retired_with_its_reason():
    got = cli._unknown_command(["verbose", "on"], cli.build_parser())
    assert got is not None and got["code"] == "unknown_command"
    assert "only mode" in got["why"] and "2026-09-02" in got["why"]
    assert got["remedy"]
    # mizar's nit on 3dbe5bb: nothing replaced it, so no "use … instead" frame.
    assert "instead" not in got["error"] and "nothing replaces it" in got["error"]
    assert got["replaced_by"] is None
    # the other retirements keep theirs
    assert "use point --look instead" in cli._unknown_command(["look"], cli.build_parser())["error"]


def test_describe_has_no_second_mode_left():
    cmds = cli.DESCRIBE["commands"]
    assert "verbose" not in cmds
    assert "verbose" not in cmds["watch"]["returns"]
    assert "verbose" not in cli.CONTROL_FACTS
    text = str(cli.DESCRIBE).lower()
    assert "verbose on" not in text and "verbose off" not in text and "if `verbose` is true" not in text


def test_a_watch_no_longer_reports_the_flag():
    args = types.SimpleNamespace(lane=None, session="main")
    for flag in (False, True):
        result = {"finished": False, "reason": "quiet", "verbose": flag, "active": "main"}
        assert "verbose" not in cli._slim_watch(dict(result), args)
