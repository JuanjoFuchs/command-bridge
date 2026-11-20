"""The page says the server is restarting, and says it once more if he missed it.

JJ, 2026-11-13 11:43:58 (turn 22213, via magnus): *"I did see that you killed Command Bridge. You didn't use
the grace for restart, because there was no restart in the server thing. Or maybe it was because I turned
off the orb."* It WAS a graceful `stop --restart` (11:40:15). The server broadcast `server_restarting` to
the open page, but no code under web/ handled that message, so the shell only saw its socket drop and
showed the generic "disconnected"; the spoken "Restarting the server." plays only with the channel open,
and his orb was off.

(a) vela 11:48: on `server_restarting` the shell says "restarting — back in a few seconds", whatever the
orb, until the page is back. (b) magnus 11:49:27: "show restarted at HH:MM once on the page when he turns
the orb on after a restart he missed; don't say it."

Run in node against the shell's own functions, extracted from shell.html.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import server

SHELL = pathlib.Path(server.WEB_DIR, "shell.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src: str, start_marker: str) -> str:
    """The balanced `{...}` block that starts at `start_marker` (included)."""
    start = src.index(start_marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def _node(js: str):
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def _restart_kit() -> str:
    consts = next(ln for ln in SHELL.splitlines() if "const RESTART_SLOW_MS" in ln)
    return "\n".join([
        consts,
        _block(SHELL, "function restartText("),
        _block(SHELL, "function restartedNotice("),
        _block(SHELL, "function noteServerRestarting("),
        _block(SHELL, "function showMissedRestart("),
    ])


PRELUDE = ("const errs = []; let lastError = ''; let running = false;"
           " let restartingSince = 0, missedRestartAt = 0;"
           " function setError(t) { lastError = t || ''; errs.push(lastError); }"
           " const timers = []; function setTimeout(f, ms) { timers.push([f, ms]); }\n")


@needs_node
def test_the_restarting_text_says_back_soon_then_admits_a_slow_one():
    got = _node(PRELUDE + _restart_kit() + "\nconsole.log(JSON.stringify(["
                "restartText(1000, 1000 + 5000), restartText(1000, 1000 + 120000)]));")
    assert got[0] == "restarting — back in a few seconds"
    assert "restart" in got[1] and "still retrying" in got[1] and got[1] != got[0]


@needs_node
def test_the_notice_names_the_local_time_as_hh_mm():
    got = _node(PRELUDE + _restart_kit() + "\nconsole.log(JSON.stringify(["
                "restartedNotice(new Date(2026, 10, 13, 11, 40, 15).getTime()),"
                "restartedNotice(new Date(2026, 10, 13, 9, 5, 0).getTime())]));")
    assert got == ["restarted at 11:40", "restarted at 09:05"]


@needs_node
def test_a_restart_shows_on_the_page_with_the_orb_off_and_is_kept_for_later():
    got = _node(PRELUDE + _restart_kit() + "\nrunning = false; noteServerRestarting(5000);"
                "console.log(JSON.stringify({lastError, restartingSince, missedRestartAt}));")
    assert got["lastError"] == "restarting — back in a few seconds"
    assert got["restartingSince"] == 5000 and got["missedRestartAt"] == 5000


@needs_node
def test_a_restart_with_the_orb_on_is_not_a_missed_one():
    got = _node(PRELUDE + _restart_kit() + "\nrunning = true; noteServerRestarting(5000);"
                "console.log(JSON.stringify({lastError, missedRestartAt}));")
    assert got["lastError"] == "restarting — back in a few seconds" and got["missedRestartAt"] == 0


@needs_node
def test_turning_the_orb_on_after_a_missed_restart_shows_it_once_then_clears_it():
    js = (PRELUDE + _restart_kit() +
          "\nmissedRestartAt = new Date(2026, 10, 13, 11, 40, 15).getTime();"
          "showMissedRestart(); const first = lastError, left = missedRestartAt;"
          "showMissedRestart(); const errsAfterSecond = errs.length;"
          "timers[0][0](); const cleared = lastError;"
          "console.log(JSON.stringify({first, left, errsAfterSecond, cleared, ms: timers[0][1],"
          " n: timers.length}));")
    got = _node(js)
    assert got["first"] == "restarted at 11:40" and got["left"] == 0
    assert got["errsAfterSecond"] == 1 and got["n"] == 1        # once
    assert got["cleared"] == "" and got["ms"] > 0                 # and it goes away by itself


@needs_node
def test_the_notice_never_clears_an_error_raised_after_it():
    js = (PRELUDE + _restart_kit() +
          "\nmissedRestartAt = 1; showMissedRestart(); setError('microphone blocked');"
          "timers[0][0](); console.log(JSON.stringify({lastError}));")
    assert _node(js)["lastError"] == "microphone blocked"


@needs_node
def test_taking_longer_is_painted_by_a_timer_at_60_s_not_by_the_next_retry():
    # mizar's browser slot, 2026-11-13: "taking longer" only repainted on a reconnect retry, and the backoff
    # could push that well past 60 s. A timer armed with the restart paints it on time.
    js = (PRELUDE + _restart_kit() +
          "\nrunning = true; noteServerRestarting(5000);"
          "const armed = timers.map(t => t[1]);"
          "timers[timers.length - 1][0](); const slow = lastError;"
          "console.log(JSON.stringify({armed, slow}));")
    got = _node(js)
    assert 60000 in got["armed"]
    assert got["slow"] == "the restart is taking longer — still retrying"


@needs_node
def test_the_timer_says_nothing_once_the_page_is_back_or_a_newer_restart_began():
    js = (PRELUDE + _restart_kit() +
          "\nrunning = true; noteServerRestarting(5000); const first = timers[timers.length - 1][0];"
          "restartingSince = 0; setError(''); first(); const afterBack = lastError;"
          "noteServerRestarting(9000); first(); const newer = lastError;"
          "setError('microphone blocked'); timers[timers.length - 1][0](); const other = lastError;"
          "console.log(JSON.stringify({afterBack, newer, other}));")
    got = _node(js)
    assert got["afterBack"] == "", "a restart that is over says nothing"
    assert got["newer"] == "restarting — back in a few seconds", "an older restart's timer leaves a newer one alone"
    assert got["other"] == "microphone blocked", "and it never paints over another error"


def test_the_shell_wires_it_in():
    msg = SHELL[SHELL.index("function onServerMessage("):]
    assert 'msg.type === "server_restarting"' in msg[:4000], "the message is handled"
    reconnect_text = _block(SHELL, "function scheduleReconnect(")
    assert "restartingSince ? restartText(" in reconnect_text, "the retry loop keeps saying restarting"
    reconnect = _block(SHELL, "async function reconnect(")
    assert "restartingSince = 0" in reconnect, "cleared once the page is back"
    start = SHELL[SHELL.index("running = true;"):]
    assert "showMissedRestart();" in start[:600], "the orb coming on shows a missed restart"
