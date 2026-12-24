"""A refused `say` leaves no ID number in the audit log: the words it would have spoken are written masked.

The audit log (sessions/<session>.commands.jsonl) records every invocation as typed, before the command runs, so a
say refused for speaking an ID number used to keep that number on disk in full. The say path refuses it so the number
reaches only a frame; a log that exists to be read and shared must not keep it either. Masked exactly as the refusal
masks it, all but the last two digits, and only for the clips that are refused: ordinary numbers stay verbatim.
"""
import pytest

from command_bridge import audit, cli, config, spoken_ids


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(audit.config, "session_dir", lambda: str(tmp_path))


def _raw(session="dev"):
    with open(audit.path(session), encoding="utf-8") as fh:
        return fh.read()


MASKED = [
    ("Sam's EIN is 84-1234567.", "1234567", "84-1234567"),
    ("SSN 123-45-6789 on file", "123-45-67", "123-45-6789"),
    ("call (201) 555-0123 tomorrow", "555-01", "(201) 555-0123"),
    ("card 4111 1111 1111 1111 ends there", "4111 1111", "4111 1111 1111 1111"),
]


@pytest.mark.parametrize("text,fragment,number", MASKED)
def test_mask_hides_all_but_the_last_two_digits(text, fragment, number):
    got = spoken_ids.mask(text)
    assert fragment not in got, got
    assert len(got) == len(text), "the mask keeps every position, so split words map back"
    assert got.replace("•", "") != text and number[-2:] in got, got


def test_mask_hides_every_number_not_only_the_first():
    got = spoken_ids.mask("EIN 84-1234567, phone 201-555-0123")
    assert "1234567" not in got and "555-01" not in got, got


def test_mask_hides_spelled_digits():
    got = spoken_ids.mask("it is eight four dash one two three four five six seven")
    for word in ("eight", "three", "seven"):
        assert word not in got, got
    assert got.startswith("it is ") and len(got) == len("it is eight four dash one two three four five six seven")


@pytest.mark.parametrize("text", [
    "It is 2026-12-07 at 13:47:05.",
    "Set Primary DNS to 192.0.2.151 on the Switch.",
    "The gatherer read 5,502 logs and 1,209,434 bytes.",
    "one two three, testing",
])
def test_mask_leaves_what_may_be_spoken(text):
    assert spoken_ids.mask(text) == text


def test_mask_follows_the_phone_switch(monkeypatch):
    monkeypatch.setattr(config, "SAY_REFUSE_PHONE_NUMBERS", False)
    assert spoken_ids.mask("call 201-555-0123") == "call 201-555-0123"


def test_a_refused_say_leaves_no_number_in_the_audit_log(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    audit.record(["say", "--lane", "magnus", "Sam's EIN is 84-1234567."], session="dev", verb="say",
                 lane="magnus", message=["Sam's EIN is 84-1234567."])
    assert "1234567" not in _raw(), _raw()
    argv = audit.read("dev")[0]["argv"]
    assert argv[:3] == ["say", "--lane", "magnus"] and argv[3].endswith("67.")


def test_a_number_the_shell_split_across_words_is_masked_too(monkeypatch, tmp_path):
    """PowerShell splits one quoted message at an apostrophe, and unquoted words arrive one per argument."""
    _isolate(monkeypatch, tmp_path)
    parts = ["the", "EIN", "is", "84", "1234567"]
    audit.record(["say", "--lane", "magnus", *parts], session="dev", verb="say", lane="magnus", message=parts)
    argv = audit.read("dev")[0]["argv"]
    assert argv[:6] == ["say", "--lane", "magnus", "the", "EIN", "is"]
    assert "84" not in argv and "1234567" not in argv and argv[-1].endswith("67"), argv


def test_a_spoken_say_stays_verbatim(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    text = "Merged 17fe0df at 13:25, 380 tests pass."
    audit.record(["say", "--lane", "magnus", text], session="dev", verb="say", lane="magnus", message=[text])
    assert audit.read("dev")[0]["argv"] == ["say", "--lane", "magnus", text]


def test_the_cli_records_a_refused_say_masked(monkeypatch, tmp_path):
    """End to end through main(): the say is refused and the log line it wrote first holds no number."""
    _isolate(monkeypatch, tmp_path)
    (tmp_path / "probe.canvas").mkdir()        # a session that exists: the CLI records nothing for one that does not

    def no(*a, **k):
        raise AssertionError("reached the server: nothing may be synthesized")
    monkeypatch.setattr(cli, "_request", no)
    try:
        cli.main(["say", "--lane", "magnus", "--session", "probe", "Sam's EIN is 84-1234567."])
    except SystemExit:
        pass
    assert audit.read("probe")[0]["verb"] == "say", "the line was written where the test reads it"
    assert "1234567" not in _raw("probe"), _raw("probe")
