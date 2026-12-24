"""A clip in Spanish (`say --lang es`): his Spanish voice, read the Spanish way, and an English clip exactly as before.

No model and no server: the say, edit and record handlers run with synthesis stubbed, the CLI with its HTTP boundary
stubbed, and the normaliser is pure.
"""
import asyncio
import json
import types

import pytest

from command_bridge import cli, config, server, speech, tts
from tests.test_replaces import _Req, _Sock

# ------------------------------------------------------------------ the language follows the voice


@pytest.mark.parametrize("voice,lang", [("ef_dora", "es"), ("em_alex", "es"), ("em_santa", "es"),
                                        ("bm_daniel", "en-gb"), ("af_heart", "en-us"), ("zf_xiaobei", "cmn"),
                                        ("xx_unknown", "en-us")])
def test_each_voice_is_phonemized_in_its_own_language(voice, lang):
    assert config.kokoro_lang_for(voice) == lang


def test_the_spanish_voice_is_his_pick_and_english_is_his_voice_as_configured(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_KOKORO_VOICE_ES", raising=False)
    assert config.voice_for_lang("es") == "em_alex"
    monkeypatch.setenv("COMMAND_BRIDGE_KOKORO_VOICE_ES", "ef_dora")
    assert config.voice_for_lang("es") == "ef_dora"
    assert config.voice_for_lang("en") is None and config.voice_for_lang(None) is None
    with pytest.raises(ValueError):
        config.voice_for_lang("fr")


def test_the_spanish_voice_is_a_registered_setting():
    assert "COMMAND_BRIDGE_KOKORO_VOICE_ES" in {s["key"] for s in config.SETTINGS}


@pytest.mark.parametrize("voice,lang", [("ef_dora", "es"), ("bm_daniel", "en"), ("zf_xiaobei", "zh")])
def test_the_normaliser_reads_in_the_voices_language(voice, lang):
    assert config.speech_lang(voice) == lang


# ------------------------------------------------------------------ the Spanish reading

@pytest.mark.parametrize("text,spoken", [
    ("Llegamos el 2026-12-14.", "Llegamos el 14 de diciembre de 2026."),
    ("A las 10:20 hablamos.", "A las 10 y 20 hablamos."),
    ("Las 9:05 está bien", "Las 9 y 5 está bien"),
    ("A la 1:15 salimos", "A la una y 15 salimos"),
    ("Empieza 9:05", "Empieza las 9 y 5"),
    ("Son 1:00", "Son la una en punto"),
    ("Cuesta $40", "Cuesta 40 dólares"),
    ("Cuestan unos $40.", "Cuestan unos 40 dólares."),
    ("Son $3.50, no $3.505", "Son 3 dólares con 50, no $3.505"),
    ("Cuesta $1", "Cuesta 1 dólar"),
    ("Son €20.50", "Son 20 euros con 50"),
    ("Tarda ~5 minutos", "Tarda unos 5 minutos"),
    ("La versión 0.4.0 salió", "La versión 0 punto 4 punto 0 salió"),
    ("Nano vs el 2B", "Nano contra el 2B"),
    ("Frutas, e.g. peras", "Frutas, por ejemplo peras"),
])
def test_a_spanish_clip_reads_dates_times_money_and_versions_the_spanish_way(text, spoken):
    assert speech.normalize_for_speech(text, "es") == spoken


@pytest.mark.parametrize("text", ["El 2026-12-14 a las 3 PM", "Unos ~5 vs 6", "El 12/14", "Hace 21°C", "1/3 de AWS"])
def test_no_english_word_is_written_into_a_spanish_clip(text):
    out = speech.normalize_for_speech(text, "es").lower()
    for english in ("december", "fourteenth", "about", "versus", "twelve", "degrees", "one third", "p-m", "a-w-s"):
        assert english not in out


CORPUS = ["We are on 0.2.6.", "Meet at 3:15 PM on 2026-12-14.", "It is ~$3.50 vs $4, e.g. 21.5°C.",
          "Open .env and read command_bridge.config.speech_speed.", "R1-R5 by 12/14, 1/3 done, 40 ms."]


@pytest.mark.parametrize("text", CORPUS)
def test_an_english_clip_is_read_exactly_as_before(text):
    assert speech.normalize_for_speech(text) == speech.normalize_for_speech(text, "en")
    assert speech.normalize_for_speech(text, "en") != text           # the English rules did run


def test_another_language_is_handed_over_as_written():
    assert speech.normalize_for_speech("会议在 2026-12-14 3:15 PM", "zh") == "会议在 2026-12-14 3:15 PM"


# ------------------------------------------------------------------ synthesis reads in the clip's language

@pytest.fixture
def kokoro_handed(monkeypatch):
    handed = []
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    monkeypatch.setattr(tts, "_resolve_kokoro_voice", lambda v: v or "bm_daniel")
    monkeypatch.setattr(tts._KOKORO, "synthesize",
                        lambda text, voice, speed=None, pause=None, timings=False: (handed.append((text, voice))
                                                                                   or (b"\0\0", 24000, None)))
    return handed


def test_a_spanish_reply_is_spoken_by_alex_and_an_english_one_by_daniel(monkeypatch):
    """His pick ("I like Alex"): through the real voice resolution, with his English voice as this machine sets it,
    a Spanish clip reaches Kokoro as em_alex and an English one as bm_daniel."""
    handed = []
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    monkeypatch.setenv("COMMAND_BRIDGE_KOKORO_VOICE", "bm_daniel")
    monkeypatch.delenv("COMMAND_BRIDGE_KOKORO_VOICE_ES", raising=False)
    monkeypatch.setattr(tts._KOKORO, "voices", lambda: {"bm_daniel", "em_alex", "ef_dora", "em_santa"})
    monkeypatch.setattr(tts._KOKORO, "synthesize",
                        lambda text, voice, speed=None, pause=None, timings=False: (handed.append(voice)
                                                                                   or (b"\0\0", 24000, None)))
    tts.synthesize("Hola, soy tu agente.", voice=config.voice_for_lang("es"))
    tts.synthesize("Hello, I am your agent.", voice=config.voice_for_lang("en"))
    tts.synthesize("Hello again.", voice=config.voice_for_lang(None))
    assert handed == ["em_alex", "bm_daniel", "bm_daniel"]


def test_synthesis_hands_kokoro_the_spanish_reading_for_a_spanish_voice(kokoro_handed):
    tts.synthesize("Son 1:00", voice="em_alex")
    tts.synthesize("Son 1:00")
    assert kokoro_handed[0] == ("Son la una en punto", "em_alex")
    assert kokoro_handed[1][0] != "Son la una en punto" and "one" in kokoro_handed[1][0]


def test_a_streamed_clip_too(kokoro_handed):
    list(tts.synthesize_stream("Son 1:00", voice="ef_dora"))
    assert kokoro_handed[0] == ("Son la una en punto", "ef_dora")


def test_the_record_of_what_was_spoken_is_the_spanish_reading(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    assert server.record_spoken("t", "clip-1", "Son 1:00", 0.0, "em_alex") == "Son la una en punto"
    assert "one" in server.record_spoken("t", "clip-2", "Son 1:00", 0.0)


# ------------------------------------------------------------------ the server's /say and edit

@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_KOKORO_VOICE_ES", raising=False)
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.channel_open = False                  # orb off: every clip waits, header and all, in `undelivered`
    st.cues_enabled = False
    st.clients.add(_Sock())
    return st


@pytest.fixture
def voices(monkeypatch):
    got = []

    def fake(text, voice=None, speed=None, pause=None):
        got.append(voice)
        return text.encode() * 8, 22050
    monkeypatch.setattr(server.tts, "synthesize", fake)
    monkeypatch.setattr(server.tts, "synthesize_stream", lambda *a, **k: iter([fake(*a, **k)]))   # held and edited clips
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    return got


def _call(handler, state, body):
    resp = asyncio.run(handler(_Req(state, body)))
    return resp.status, json.loads(resp.body.decode("utf-8"))


def test_a_spanish_say_is_spoken_in_his_spanish_voice_and_keeps_it(state, voices, monkeypatch):
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    code, r = _call(server.handle_say, state, {"text": "Hola.", "lane": "magnus", "lang": "es"})
    assert code == 200, r
    assert voices == ["em_alex"] and state.undelivered[-1]["header"]["voice"] == "em_alex"
    _call(server.handle_say, state, {"text": "Hello.", "lane": "magnus", "lang": "en"})
    _call(server.handle_say, state, {"text": "Hello.", "lane": "magnus"})
    assert voices[1:] == [None, None] and "voice" not in state.undelivered[-1]["header"]


def test_his_pick_and_a_named_voice_win(state, voices, monkeypatch):
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    monkeypatch.setenv("COMMAND_BRIDGE_KOKORO_VOICE_ES", "ef_dora")
    _call(server.handle_say, state, {"text": "Hola.", "lane": "magnus", "lang": "es"})
    _call(server.handle_say, state, {"text": "Hola.", "lane": "magnus", "lang": "es", "voice": "em_santa"})
    assert voices == ["ef_dora", "em_santa"]


def test_spanish_is_refused_before_anything_is_synthesized_where_it_cannot_be_spoken(state, voices, monkeypatch):
    monkeypatch.setattr(config, "tts_backend", lambda: "piper")
    code, r = _call(server.handle_say, state, {"text": "Hola.", "lane": "magnus", "lang": "es"})
    assert code == 400 and r["code"] == "no_voice_for_lang" and r["remedy"]
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    code, r = _call(server.handle_say, state, {"text": "Bonjour.", "lane": "magnus", "lang": "fr"})
    assert code == 400 and r["code"] == "bad_lang"
    assert voices == [] and not state.undelivered


def test_a_spanish_clip_that_goes_out_is_recorded_as_the_spanish_reading(state, voices, monkeypatch):
    from command_bridge import timing
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    state.channel_open = True                # he is there: it goes out, and what was spoken is recorded
    code, r = _call(server.handle_say, state, {"text": "Son 1:00", "lane": "magnus", "lang": "es"})
    assert code == 200, r
    spoken = [e["normalized"] for e in timing.read("t") if e.get("stage") == "spoken"]
    assert spoken == ["Son la una en punto"]


def test_an_edit_of_a_spanish_clip_is_spoken_in_spanish(state, voices, monkeypatch):
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    _call(server.handle_say, state, {"text": "Hola.", "lane": "magnus", "lang": "es"})
    cid = state.undelivered[-1]["header"]["id"]
    code, r = _call(server.handle_edit, state, {"lane": "magnus", "clip": cid, "text": "Hola otra vez."})
    assert code == 200, r
    assert voices == ["em_alex", "em_alex"]


def test_an_english_clip_given_a_voice_keeps_it_on_its_header_and_its_edit(state, voices, monkeypatch):
    """A named voice is the clip's whether or not it has a language: its edit is spoken in it too."""
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    code, r = _call(server.handle_say, state, {"text": "Hello.", "lane": "magnus", "voice": "bm_george"})
    assert code == 200, r
    header = state.undelivered[-1]["header"]
    assert header["voice"] == "bm_george"
    code, r = _call(server.handle_edit, state, {"lane": "magnus", "clip": header["id"], "text": "Hello again."})
    assert code == 200, r
    assert voices == ["bm_george", "bm_george"]


# ------------------------------------------------------------------ the CLI

def test_say_lang_reaches_the_server_and_any_other_language_is_refused_at_the_command_line(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda session, path, payload: sent.append(payload) or {"running": True})
    args = types.SimpleNamespace(session="t", text="Hola.", voice=None, now=False, lane="magnus", timings=False,
                                 show=None, lang="es")
    cli.cmd_say(args)
    assert sent and sent[-1]["lang"] == "es"
    assert cli.build_parser().parse_args(["say", "--lang", "es", "Hola"]).lang == "es"
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["say", "--lang", "fr", "Bonjour"])


def test_pronounce_shows_the_spanish_reading():
    out = cli.cmd_pronounce(types.SimpleNamespace(text="Son 1:00", lang="es"))
    assert out == {"text": "Son 1:00", "lang": "es", "spoken": "Son la una en punto"}
    assert cli.cmd_pronounce(types.SimpleNamespace(text="Son 1:00", lang="en"))["spoken"] != "Son la una en punto"
