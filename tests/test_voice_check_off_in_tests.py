"""Tests run with the voice check off unless they ask for it, so no light test warms its ONNX model.

procyon, 2026-11-14 (vela 14:02): `cmd_doctor`'s voice check calls `VoiceModel().warm()`, an ONNX model load on
the CPU, and test_download.py and test_serve_url_handoff.py call the whole doctor unguarded, so any "light" run
that included them was a model load (a heavy run on his working machine). conftest now sets
COMMAND_BRIDGE_VOICE_CHECK=0 for every test; a test that needs the real setting carries `@pytest.mark.voice_check`.
"""
import pytest

from command_bridge import config


def test_a_plain_test_runs_with_the_voice_check_off():
    assert config.voice_check_enabled() is False


@pytest.mark.voice_check
def test_the_marker_gives_back_the_real_default():
    assert config.voice_check_enabled() is config.VOICE_CHECK


def test_a_corpus_server_always_starts_with_the_voice_check_on(tmp_path):
    """mizar, 2026-11-14 on 88585a2: the his-corpus tests start a real `serve` from os.environ, so under this
    conftest default they would run with the check OFF and their "keeps his words" asserts go vacuous. Their
    Server sets the check on itself, whatever the test's own setting; this runs as a plain test (check off)."""
    from tests import test_voicecheck_keeps_his_words as corpus
    assert config.voice_check_enabled() is False                 # the plain-test default
    assert corpus.server_env(str(tmp_path))["COMMAND_BRIDGE_VOICE_CHECK"] == "1"


def test_every_corpus_file_is_marked_heavy():
    """Each file that starts the corpus Server (a real serve, which warms the model) carries the marker, so a
    light run deselects it with -m "not voice_check"."""
    import importlib
    for name in ("test_voicecheck_keeps_his_words", "test_restart_flushes_his_words", "test_mute_keeps_his_words",
                 "test_switch_keeps_his_words", "test_voice_close_on_his_audio", "test_finished_means_logged"):
        mod = importlib.import_module(f"tests.{name}")
        marks = getattr(mod, "pytestmark", [])
        marks = marks if isinstance(marks, list) else [marks]
        assert any(m.name == "voice_check" for m in marks), name


def test_a_full_doctor_in_a_plain_test_never_warms_the_model(monkeypatch):
    from command_bridge import cli, voicecheck
    monkeypatch.setattr(voicecheck.VoiceModel, "warm", lambda self: pytest.fail("a plain test warmed the model"))
    monkeypatch.setattr(cli, "_running_voice_check", lambda _s: cli._check("running_voice", True, "", ""))
    checks = {c["name"]: c for c in cli.cmd_doctor(type("A", (), {"session": None})())["checks"]}
    assert "disabled" in checks["voice_check"]["detail"]
