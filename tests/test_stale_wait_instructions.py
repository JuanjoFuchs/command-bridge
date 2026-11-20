"""What an agent is told about waiting has to match what the tool does.

`describe` wins over every guide, so a stale line in it is followed. Spec 028 retired the pre-say
watch, and ccf51ae made a held shell update land by itself; three instructions kept the old story.
"""
import pathlib
import re
import types

from command_bridge import cli

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _notes(command):
    return cli.cmd_describe(types.SimpleNamespace(session="dev"))["commands"][command]["notes"]


def test_narrating_is_not_sent_to_a_watch_first():
    # The `verbose` command and its notes are retired (one mode, JJ 2026-09-02); the turns hint that
    # carries the narrate-first rule must still name the refusals rather than a pre-say watch.
    _b, _c, hint = cli._next_branch([{"id": 1}], {"clients": 1, "channel_open": True,
                                                  "capturing": True, "muted": False}, 1)
    assert "before any narration" not in hint
    assert "unread_turns" in hint and "user_speaking" in hint, "name the refusals that replaced the wait"


def test_reload_says_a_held_shell_update_lands_in_a_quiet_moment():
    notes = _notes("reload")
    assert "held until the orb is off" not in notes
    shell = (ROOT / "command_bridge" / "web" / "shell.html").read_text(encoding="utf-8")
    quiet = re.search(r"QUIET_RELOAD_MS = (\d+)", shell)
    assert quiet, "the shell no longer defines its quiet window"
    assert f"{int(quiet.group(1)) / 1000:g} s of quiet" in notes, "the note's number has to be the shell's"


def test_agents_md_does_not_ask_for_a_second_watch_before_replying():
    assert "again before you reply" not in (ROOT / "AGENTS.md").read_text(encoding="utf-8")
