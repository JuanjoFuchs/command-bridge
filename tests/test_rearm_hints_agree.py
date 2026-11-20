"""Every hint that tells an agent how to re-arm says it the way `next` does: `watch --lane <you>`, no --since.

2026-11-13: a watch with no --since now resumes from the lane's delivered cursor (watch-rearm-cursor), and
`next` says so. The describe loop, the `held_for` doc and the restart hint still said `--since <cursor>`; two
spellings of one step is how agents drift (the backlog's `next`-hint pass). The say-refusal remedies keep their
explicit --since on purpose: the refusal knows exactly which turns are unread.
"""
import types

from command_bridge import cli


def test_a_restart_hint_with_a_lane_re_arms_without_since():
    s = cli._rearm_cmd("procyon", 22498)
    assert "watch --lane procyon" in s and "--since" not in s.split("`")[1]


def test_a_restart_hint_with_no_lane_keeps_its_cursor():
    assert cli._rearm_cmd(None, 22498) == "`command-bridge watch --since 22498`"


def test_the_loop_watches_by_lane_and_never_teaches_a_replay():
    """vela 20:34: '--since -1' as the first watch replays every turn on a reused lane (magnus has 11,582). The
    bare line is the first watch too; a lane with nothing recorded is refused no_cursor, whose remedy says how."""
    the_loop = cli.cmd_describe(types.SimpleNamespace())["the_loop"]
    loop = [ln for ln in the_loop if ln.startswith("command-bridge watch")]
    first, rearm = loop[0], loop[-1]
    assert "--lane <you>" in first and "--since" not in first.split("#")[0]
    assert "--lane <you>" in rearm and "--since" not in rearm.split("#")[0]
    assert "no_cursor" in " ".join(the_loop)


def test_held_for_tells_the_agent_the_same_re_arm():
    doc = str(cli.DESCRIBE)
    assert "watch --since <cursor>` hands back" not in doc
    assert "`command-bridge watch --lane <you>` (no --since" in doc
