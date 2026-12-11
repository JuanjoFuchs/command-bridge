"""`say` refuses two separately quoted texts (magnus, item 5).

`--intent` is a switch, but `say --intent "On it, restarting." "Restarted."` reads as if it took a value, and the two
strings were joined into one clip: the clip JJ heard began with its own intent line. The signature:
a quoted argument (it holds whitespace) that ends a sentence, with another argument after it. A PowerShell split of one
quoted message falls mid-sentence, so it still speaks.

Drives the real parser, `_resolve_message` and `_say`; a request to the server fails the test.
"""
import pytest

from command_bridge import cli


@pytest.fixture(autouse=True)
def _no_server(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("nothing may reach the server")
    monkeypatch.setattr(cli, "_request", boom)
    monkeypatch.setattr(cli, "_brief_failed_refusal", lambda args: None)


def _say(argv):
    args = cli.build_parser().parse_args(["say", "--lane", "procyon", *argv])
    cli._resolve_message(args)
    return args, cli._say(args)


def test_intent_with_two_quoted_texts_is_refused_and_nothing_is_sent():
    """Mutation: drop the `_two_messages` check in `_say` and the server is called (boom)."""
    args, r = _say(["--now", "--intent", "On it, restarting now.", "Restarted, all green."])
    assert r["code"] == "two_messages" and r["spoke"] is False and r["parts"] == 2
    assert "--intent is a switch" in r["remedy"]
    assert '"On it, restarting now."' in r["remedy"] and '"Restarted, all green."' in r["remedy"]


def test_two_quoted_texts_without_intent_are_refused_too():
    _, r = _say(["First thought here.", "Second thought."])
    assert r["code"] == "two_messages" and "--intent" not in r["remedy"]


def _capture(monkeypatch):
    sent = []

    def req(session, path, payload=None, **k):
        if path == "/say":
            sent.append(payload)
        return {"spoke": True}
    monkeypatch.setattr(cli, "_request", req)
    return sent


def test_one_quoted_message_is_not_refused(monkeypatch):
    sent = _capture(monkeypatch)
    _say(["--now", "One quoted message, with spaces."])
    assert [p["text"] for p in sent] == ["One quoted message, with spaces."]


def test_words_the_shell_split_are_one_message(monkeypatch):
    """The help's promise: "a quote the shell split is not an error". Mutation: refuse any 2+ parts and this goes red."""
    sent = _capture(monkeypatch)
    _say(["--now", "Unquoted", "words", "are", "one", "message."])
    assert [p["text"] for p in sent] == ["Unquoted words are one message."]


def test_a_powershell_split_intent_with_an_apostrophe_is_one_clip(monkeypatch):
    """PowerShell splits ONE quoted message at an apostrophe; the split falls mid-sentence, so it is not two messages.
    Mutation: refuse on whitespace alone (no sentence end) and this goes red."""
    sent = _capture(monkeypatch)
    _say(["--now", "--intent", "On it, I've told", "Vega", "to stop the run."])
    assert [p["text"] for p in sent] == ["On it, I've told Vega to stop the run."]


def test_unquoted_sentences_are_one_message(monkeypatch):
    sent = _capture(monkeypatch)
    _say(["--now", "Done.", "Restarted."])
    assert [p["text"] for p in sent] == ["Done. Restarted."]


def test_describe_names_the_code():
    assert "two_messages" in cli.DESCRIBE["error_codes"]
