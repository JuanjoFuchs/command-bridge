"""`brief` and `say` take the message without shell-quoting traps, and a failed brief cannot be missed.

JJ, 2026-11-03 12:02: *"Send this feedback to Magnus. What's happened and why you ignored it, and all
of that, because we need to improve. A brief command and command bridge in general."*

What happened, at least five times: an agent relayed his words in quotes, inline, from PowerShell —
`command-bridge brief --lane magnus "[from lead] JJ said "stop the run" now"`. PowerShell split that
one argument into several argv entries, argparse answered `unrecognized arguments` and exited 2, and
the agent's next `say` ("I've told Vega to stop the run") went out in the same batch before anybody
read the failure. Every relay quotes him, so nearly every brief carries quotes or apostrophes.

So: every remaining positional is ONE message, `-` or no message reads it from stdin, and a `say` on
the lane whose last brief failed in the past minute is refused with `brief_failed`.

No server is started: `_request` is stubbed and records what would have been sent.
"""
import io
import json
import time

import pytest

from command_bridge import cli, config


@pytest.fixture
def sent(monkeypatch):
    """Every `(path, payload)` the CLI would have sent, and a server that accepts all of it."""
    calls = []

    def fake(session, path, payload=None):
        calls.append((path, payload))
        if path == "/brief":
            return {"queued": True, "lane": (payload or {}).get("lane", "main"), "pending": 1}
        if path == "/say":
            return {"spoke": "queued", "id": "c1", "queued": True}
        return {}

    monkeypatch.setattr(cli, "_request", fake)
    return calls


def _run(argv, capsys):
    """Exit code and parsed stdout ({} when none) — argparse's SystemExit counts as the exit code."""
    try:
        code = cli.main(argv)
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr().out.strip()
    payload: dict = json.loads(out) if out else {}
    return code, payload


def _texts(sent, path):
    return [p["text"] for (q, p) in sent if q == path]


def _stdin(monkeypatch, data: bytes):
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))


# ---------------------------------------------------------------- the message is every positional


def test_a_powershell_split_quote_is_still_one_brief(sent, capsys):
    """`"[from lead] JJ said "stop the run" now"` reaches Python as three argv entries."""
    code, _ = _run(["brief", "--lane", "magnus", "[from lead] JJ said stop", "the", "run now"], capsys)
    assert code == 0
    assert _texts(sent, "/brief") == ["[from lead] JJ said stop the run now"]


def test_a_split_say_with_an_apostrophe_is_one_clip(sent, capsys):
    code, _ = _run(["say", "--lane", "lead", "--now", "I've told", "Vega", "to stop the run"], capsys)
    assert code == 0
    assert _texts(sent, "/say") == ["I've told Vega to stop the run"]


def test_a_flag_after_the_message_is_still_a_flag(sent, capsys):
    """`--now` written after the words must not be spoken, and must still make the call async."""
    code, _ = _run(["say", "--lane", "lead", "it's", "done", "--now"], capsys)
    assert code == 0
    (payload,) = [p for (q, p) in sent if q == "/say"]
    assert payload["text"] == "it's done"
    assert payload.get("async") is True


def test_a_mistyped_flag_is_still_refused_not_spoken(sent, capsys):
    """Folding everything into the message must not turn `--lnae` into words he hears."""
    code, _ = _run(["say", "--lnae", "lead", "hello"], capsys)
    assert code == 2
    assert _texts(sent, "/say") == []


# ---------------------------------------------------------------- stdin


def test_brief_reads_stdin_with_a_dash(sent, capsys, monkeypatch):
    _stdin(monkeypatch, b'He said "stop the run" and it\'s urgent\n')
    code, _ = _run(["brief", "--lane", "magnus", "-"], capsys)
    assert code == 0
    assert _texts(sent, "/brief") == ['He said "stop the run" and it\'s urgent']


def test_say_reads_stdin_with_a_dash(sent, capsys, monkeypatch):
    _stdin(monkeypatch, b"it's done")
    code, _ = _run(["say", "--lane", "lead", "--now", "-"], capsys)
    assert code == 0
    assert _texts(sent, "/say") == ["it's done"]


def test_say_reads_stdin_with_no_message(sent, capsys, monkeypatch):
    _stdin(monkeypatch, b'JJ: "stop it"')
    code, _ = _run(["say", "--lane", "lead", "--now"], capsys)
    assert code == 0
    assert _texts(sent, "/say") == ['JJ: "stop it"']


def test_brief_reads_stdin_with_no_message(sent, capsys, monkeypatch):
    _stdin(monkeypatch, b"[from lead] ship it")
    code, _ = _run(["brief", "--lane", "magnus"], capsys)
    assert code == 0
    assert _texts(sent, "/brief") == ["[from lead] ship it"]


def test_no_message_and_empty_stdin_is_refused_with_a_remedy(sent, capsys, monkeypatch):
    _stdin(monkeypatch, b"")
    code, payload = _run(["say", "--lane", "lead"], capsys)
    assert code != 0
    assert payload["code"] == "empty" and payload["remedy"]
    assert _texts(sent, "/say") == []


# ---------------------------------------------------------------- a failed brief cannot be missed


def test_a_say_after_a_failed_brief_is_refused_naming_it(sent, capsys):
    code, _ = _run(["brief", "--lane", "magnus", "--bogus", "[from lead] JJ said stop the run"], capsys)
    assert code == 2

    code, payload = _run(["say", "--lane", "lead", "--now", "I've told Vega to stop the run"], capsys)
    assert code == 1
    assert payload["code"] == "brief_failed"
    assert payload["spoke"] is False
    assert time.strftime("%H:") in payload["remedy"], "the remedy names WHEN the brief failed"
    assert "JJ said stop the run" in payload["remedy"], "...and the start of its message"
    assert _texts(sent, "/say") == [], "nothing was spoken"


def test_a_brief_with_no_server_counts_as_failed(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_request", lambda *a, **k: {
        "running": False, "error": "no server", "code": "no_server", "remedy": "serve"})
    _run(["brief", "--lane", "magnus", "[from lead] stop the run"], capsys)
    _, payload = _run(["say", "--lane", "lead", "--now", "done"], capsys)
    assert payload["code"] == "brief_failed"


def test_a_later_successful_brief_clears_it(sent, capsys):
    _run(["brief", "--lane", "magnus", "--bogus", "[from lead] stop"], capsys)
    code, _ = _run(["brief", "--lane", "magnus", "[from lead] stop the run"], capsys)
    assert code == 0
    code, payload = _run(["say", "--lane", "lead", "--now", "told him"], capsys)
    assert code == 0 and payload.get("code") != "brief_failed"
    assert _texts(sent, "/say") == ["told him"]


def test_only_the_sending_lane_is_refused(sent, capsys):
    _run(["brief", "--lane", "magnus", "--bogus", "[from lead] stop"], capsys)
    code, _ = _run(["say", "--lane", "vega", "--now", "unrelated"], capsys)
    assert code == 0
    assert _texts(sent, "/say") == ["unrelated"]


def test_a_brief_without_a_sender_holds_the_laneless_say(sent, capsys):
    _run(["brief", "--lane", "magnus", "--bogus", "stop"], capsys)
    _, payload = _run(["say", "--now", "done"], capsys)
    assert payload["code"] == "brief_failed"


def test_the_refusal_lapses_after_the_window(sent, capsys, monkeypatch):
    _run(["brief", "--lane", "magnus", "--bogus", "[from lead] stop"], capsys)
    later = time.time() + config.BRIEF_FAILED_WINDOW_S + 1
    monkeypatch.setattr(cli.time, "time", lambda: later)
    code, _ = _run(["say", "--lane", "lead", "--now", "done"], capsys)
    assert code == 0
    assert _texts(sent, "/say") == ["done"]


def test_describe_documents_the_message_and_the_refusal():
    for name in ("brief", "say"):
        assert "stdin" in cli.DESCRIBE["commands"][name]["args"]["text"]
    assert "brief_failed" in cli.DESCRIBE["error_codes"]
    assert "brief_failed" in cli.DESCRIBE["commands"]["say"]["notes"]
