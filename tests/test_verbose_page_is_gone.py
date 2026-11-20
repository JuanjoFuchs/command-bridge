"""Verbose is the only mode, page half (slice 3). JJ, 2026-09-02: *"This mode should be the only mode."*

The page's button went that day; its plumbing stayed "so `command-bridge verbose …` and the server's
ready frame still drive behaviour". Slices 1 and 2 removed both of those, so nothing on the page can
receive, hold, paint or send the flag any more. The value never drove anything visible: `paintVerbose`
only set `aria-checked` on a button that no longer exists.
"""
import pathlib
import re

from command_bridge import server

WEB = pathlib.Path(server.WEB_DIR)
INDEX = (WEB / "index.html").read_text(encoding="utf-8")
SHELL = (WEB / "shell.html").read_text(encoding="utf-8")


def test_the_ui_holds_no_verbose_state_and_handles_no_verbose_message():
    for gone in ("paintVerbose", "setVerbose", "$verbose", "let verbose", 'msg.type === "verbose"',
                 "msg.verbose", 'tellServer("verbose"'):
        assert gone not in INDEX, gone


def test_no_verbose_control_or_style_is_left():
    assert not re.search(r'id="verbose"', INDEX)
    assert "#verbose" not in INDEX


def test_the_mock_ready_frame_does_not_send_it():
    assert not re.search(r'type: "ready", verbose:', INDEX)


def test_the_shell_never_sends_it():
    assert 'type:"verbose"' not in SHELL.replace(" ", "") and 'tellServer("verbose"' not in SHELL
