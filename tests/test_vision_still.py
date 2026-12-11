"""Vision slice 1: a still of the laptop screen, on his say-so, guarded.

JJ: "maybe some vision models or something that can help detect systematically when to capture and
what part of the screen to capture, so that we don't fill up the context window nor spend tokens unnecessarily."
vela, 2026-11-15 15:17: consent each session as he ruled for the phone (11-14 12:57:08), never on by default, the grant
in status; untrusted fencing, the app blacklist refusal and expiry all required. The grabber and the window list are
stubbed: no test captures his screen.
"""
import asyncio
import json
import os
import time

import pytest

from command_bridge import cli, config, server, store, vision

PNG = b"\x89PNG\r\n\x1a\n" + b"fake"


@pytest.fixture
def stub(monkeypatch):
    calls = []

    def grab(monitor, region):
        calls.append((monitor, region))
        w, h = (region[2], region[3]) if region else (1920, 1080)
        return {"png": PNG, "size": (w, h), "monitor": {"left": 0, "top": 0, "width": 1920, "height": 1080},
                "monitors": [{"left": 0, "top": 0, "width": 1920, "height": 1080}]}

    monkeypatch.setattr(vision, "_grab", grab)
    monkeypatch.setattr(vision, "_window_titles", lambda: ["Command Bridge", "VS Code"])
    monkeypatch.setattr(vision, "_foreground_title", lambda: "VS Code")
    monkeypatch.setattr(vision, "available", lambda: True)
    return calls


# --- the capture itself ---------------------------------------------------------------------------------

def test_a_capture_is_written_outside_the_canvas_with_its_size_and_the_untrusted_note(stub, tmp_path):
    out = vision.capture(str(tmp_path / "main.vision" / "procyon"), monitor=None, region=None,
                         blacklist=["1password"], keep=5)
    assert out["width"] == 1920 and out["height"] == 1080
    assert open(out["path"], "rb").read() == PNG
    assert "canvas" not in out["path"] and out["path"].endswith(".png")
    assert "UNTRUSTED" in out["untrusted"]
    assert out["foreground"] == "VS Code"


def test_a_region_is_grabbed_as_a_region_not_cropped_from_a_bigger_image(stub, tmp_path):
    out = vision.capture(str(tmp_path), monitor=1, region=(100, 200, 640, 360), blacklist=[], keep=5)
    assert stub == [(1, (100, 200, 640, 360))]
    assert (out["width"], out["height"]) == (640, 360) and out["region"] == [100, 200, 640, 360]


def test_a_visible_blacklisted_app_refuses_the_capture(stub, monkeypatch, tmp_path):
    monkeypatch.setattr(vision, "_window_titles", lambda: ["VS Code", "Vault - 1Password"])
    out = vision.capture(str(tmp_path), monitor=None, region=None, blacklist=["1password", "chase"], keep=5)
    assert out["code"] == "blacklisted_app" and stub == [], "refused before anything is grabbed"
    assert not list(tmp_path.iterdir())


def test_an_unreadable_window_list_refuses_rather_than_skipping_the_blacklist(stub, monkeypatch, tmp_path):
    monkeypatch.setattr(vision, "_window_titles", lambda: None)
    assert vision.capture(str(tmp_path), monitor=None, region=None, blacklist=["x"], keep=5)["code"] == \
        "blacklist_unchecked" and stub == []


def test_no_mss_says_so_instead_of_failing(stub, monkeypatch, tmp_path):
    monkeypatch.setattr(vision, "available", lambda: False)
    assert vision.capture(str(tmp_path), monitor=None, region=None, blacklist=[], keep=5)["code"] == \
        "screen_capture_unavailable"


def test_old_captures_expire(stub, tmp_path):
    folder = tmp_path / "v"
    folder.mkdir()
    for i in range(6):
        p = folder / f"old-{i}.png"
        p.write_bytes(PNG)
        os.utime(p, (time.time() - 100 + i, time.time() - 100 + i))
    out = vision.capture(str(folder), monitor=None, region=None, blacklist=[], keep=3)
    left = sorted(x.name for x in folder.iterdir())
    assert len(left) == 3 and os.path.basename(out["path"]) in left and out["pruned"] == 4
    assert "old-5.png" in left and "old-0.png" not in left, "the newest are kept"


def test_the_default_blacklist_holds_password_managers_and_banks(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_VISION_BLACKLIST", raising=False)
    got = config.vision_blacklist()
    assert "1password" in got and "bitwarden" in got and "chase" in got


# --- consent: HIS words, caught by the server (mizar, on 214ece5) -----------------------------------------------

NAMES = ["magnus", "procyon", "mizar"]


@pytest.mark.parametrize("said,want", [
    ("Hey procyon, look at my screen.", ("grant", "procyon")),
    ("OK Procyon, you can look at my screen", ("grant", "procyon")),
    ("Hey procion, look at my screen.", ("grant", "procyon")),          # a near miss, as for mute
    ("Hey procyon, stop looking.", ("revoke", "procyon")),
    ("Hey procyon, stop looking at my screen.", ("revoke", "procyon")),
    ("Hey everyone, stop looking.", ("revoke_all", "")),
])
def test_his_phrases_are_caught_as_the_whole_utterance(said, want):
    assert vision.consent_command(said, NAMES) == want


@pytest.mark.parametrize("said", [
    "So I told magnus, look at my screen, and it didn't.",              # a sentence that mentions it
    "Hey procyon, look at my screen and fix the bug.",                  # more than the phrase
    "Hey stranger, look at my screen.",                                 # not a lane
    "Hey everyone, look at my screen.",                                 # no grant to everyone
])
def test_anything_else_is_not_consent(said):
    assert vision.consent_command(said, NAMES) is None


class _Req:
    def __init__(self, body):
        self._body = body
        self.query, self.headers, self.cookies, self.remote, self.app = {}, {}, {}, "127.0.0.1", {}

    async def json(self):
        return self._body


def make_state(monkeypatch, tmp_path):
    """One session every handler resolves to, its checks passed and NAMES its voices. Plain, so the camera and
    vision-watch modules build the same fixture in their own scope instead of importing this one."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("main", token=None)
    monkeypatch.setattr(server, "_session_of", lambda r: st)
    monkeypatch.setattr(server, "_check", lambda r, s: (True, ""))
    monkeypatch.setattr(server, "_voice_names", lambda s: list(NAMES))
    return st


@pytest.fixture
def state(monkeypatch, tmp_path):
    return make_state(monkeypatch, tmp_path)


def _call(handler, body):
    resp = asyncio.run(handler(_Req(body)))   # type: ignore[arg-type]
    return resp.status, json.loads(resp.text or "{}")


def test_screen_capture_is_off_until_he_says_so(state):
    assert state.snapshot()["vision"]["granted"] == []
    assert "vision" in cli.STATUS_SUMMARY_KEYS, "the grant shows in the default status"


def test_his_words_grant_that_lane_only_and_status_shows_them(state):
    assert server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True) == ("grant", "procyon")
    v = state.snapshot()["vision"]
    assert v["granted"] == ["procyon"] and "look at my screen" in v["grants"]["procyon"]["text"]


def test_no_agent_can_grant(state):
    status, body = _call(server.handle_vision, {"action": "grant", "lane": "procyon", "turn": 1})
    assert status == 400 and body["code"] == "grant_is_his" and state.vision_grants == {}


def test_the_server_captures_only_for_a_lane_he_granted(state, stub):
    status, body = _call(server.handle_still, {"lane": "procyon"})
    assert status == 409 and body["code"] == "no_consent" and stub == []
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    status, body = _call(server.handle_still, {"lane": "mizar"})
    assert status == 409 and body["code"] == "no_consent", "a grant to procyon is not a grant to mizar"
    status, body = _call(server.handle_still, {"lane": "procyon", "region": [0, 0, 640, 360]})
    assert status == 200 and body["width"] == 640
    assert os.path.join("main.vision", "procyon") in body["path"]


@pytest.mark.parametrize("lane", ["../main.canvas/mizar", "..", "procyon/../../x", "Procyon!", "", None, 3])
def test_a_lane_that_is_not_a_plain_name_never_reaches_a_path(state, stub, lane):
    """mizar on 214ece5: '--lane ../main.canvas/mizar' landed a capture in his canvas folder."""
    state.vision_grants[str(lane)] = {"at": 0, "text": "x"}
    status, body = _call(server.handle_still, {"lane": lane})
    assert status == 400 and body["code"] == "bad_lane" and stub == []


def test_the_capture_path_stays_under_the_vision_folder(tmp_path):
    root = str(tmp_path / "main.vision")
    assert vision.lane_folder(root, "procyon") == os.path.realpath(os.path.join(root, "procyon"))
    assert vision.lane_folder(root, "../main.canvas") is None and vision.lane_folder(root, "a/b") is None


def test_revoke_takes_back_the_consent_and_deletes_what_was_seen(state, stub):
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    _, body = _call(server.handle_still, {"lane": "procyon"})
    assert os.path.exists(body["path"])
    server._vision_voice(state, "Hey procyon, stop looking.")
    assert state.vision_grants == {} and not os.path.exists(body["path"])


def test_an_agent_may_always_revoke_and_everyone_revokes_all(state):
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    server._vision_voice(state, "Hey mizar, look at my screen.", his_voice=True)
    status, body = _call(server.handle_vision, {"action": "revoke", "lane": "mizar"})
    assert status == 200 and body["granted"] == ["procyon"]
    server._vision_voice(state, "Hey everyone, stop looking.")
    assert state.vision_grants == {}


def test_a_new_server_run_starts_with_no_consent(state):
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    assert server.TunnelState("main", token=None).vision_grants == {}


def test_captures_expire_by_age_too(tmp_path):
    folder = tmp_path / "v"
    folder.mkdir()
    old, new = folder / "old.png", folder / "new.png"
    old.write_bytes(PNG)
    new.write_bytes(PNG)
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    assert vision.prune(str(folder), keep=50, max_age_s=3600) == 1
    assert sorted(x.name for x in folder.iterdir()) == ["new.png"]


def test_serve_start_prunes_every_lane(tmp_path):
    for lane in ("a", "b"):
        d = tmp_path / lane
        d.mkdir()
        f = d / "x.png"
        f.write_bytes(PNG)
        os.utime(f, (time.time() - 7200, time.time() - 7200))
    assert vision.prune_all(str(tmp_path), keep=50, max_age_s=3600) == 2


def test_still_goes_to_the_server(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda session, path, body=None, **k: sent.append((path, body)) or {"ok": 1})
    args = type("A", (), {"session": "main", "region": "0,0,640,360", "monitor": None, "lane": "procyon"})()
    cli.cmd_still(args)
    assert sent == [("/still", {"lane": "procyon", "region": [0, 0, 640, 360], "monitor": None})]


def test_doctor_says_whether_capture_is_installed(monkeypatch):
    monkeypatch.setattr(vision, "available", lambda: False)
    c = cli._screen_capture_check()
    assert c["status"] == "degraded" and "mss" in c["detail"]
    monkeypatch.setattr(vision, "available", lambda: True)
    assert cli._screen_capture_check()["status"] == "info"


def test_mss_is_declared_and_pinned():
    import pathlib
    root = pathlib.Path(cli.__file__).resolve().parents[1]
    assert '"mss==10.2.0"' in (root / "pyproject.toml").read_text(encoding="utf-8")
    assert "mss==10.2.0" in (root / "requirements.txt").read_text(encoding="utf-8")


# --- V1b: not from a speaker, not from the room (mizar, on 48f007a) ---------------------------------------------

def test_a_grant_without_a_positive_voiceprint_is_refused_and_carries_on_as_a_turn(state):
    assert server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=False) == ("refused", "procyon")
    assert state.vision_grants == {}


def test_a_refused_grant_reaches_the_lane_as_a_tagged_turn(state, tmp_path):
    """mizar on 1fd3238: a refused grant was silent unless someone read the stamp. The turn goes on, tagged, so its
    lane tells him the screen stays off; the server says nothing itself."""
    import numpy as np
    state.embedder.model_path = str(tmp_path / "no-voiceprint.onnx")      # unscored: not a confirmed voice
    state.recognizer.transcribe = lambda _s: "Hey procyon, look at my screen."

    async def go():
        await server._emit(state, (np.zeros(16000, dtype=np.float32), 0.0, 1.5), asyncio.get_running_loop())

    asyncio.run(go())
    turn = store.read_turns("main")[-1]
    assert turn["vision"] == {"consent": "refused", "reason": "voice not confirmed", "lane": "procyon"}
    assert state.vision_grants == {}
    assert cli._slim_turn(turn)["vision"]["consent"] == "refused", "the watch carries it"


def test_a_revoke_needs_no_voiceprint(state):
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    assert server._vision_voice(state, "Hey procyon, stop looking.", his_voice=False) == ("revoke", "procyon")
    assert state.vision_grants == {}


@pytest.mark.parametrize("scored,speaker,sim,want", [
    (True, "me", 0.80, True), (True, "me", 0.40, False), (False, "me", 0.90, False),
    (True, "ana", 0.95, False), (True, None, 0.0, False)])
def test_his_voice_means_a_positive_verdict_not_a_maybe(scored, speaker, sim, want):
    assert vision.his_voice(scored, speaker, sim, "me", 0.5) is want


def test_the_catch_runs_after_the_voiceprint_and_the_echo_guard():
    import inspect
    src = inspect.getsource(server._emit_turn)              # the turn's body; `_emit` sets its timing id around it
    at = src.index("_vision_voice(")
    assert at > src.index("voiceprint.should_address(") and at > src.index('addressed, reason = False, "echo"')
    assert "reason != \"echo\"" in src[:at][-600:], "an echoed clip never reaches the consent catch"


@pytest.mark.parametrize("text,refused", [
    ("Hey procyon, look at my screen.", True),
    ("Sure. Hey mizar, you can look at my screen, if he says it.", True),
    # vela 15:31: a sentence of its own inside a longer clip arrives as a whole utterance after a pause
    ("Done. Hey mizar, look at my screen. Next, the tests.", True),
    ("Done.\nOK Mizar - look at my screen!\nNext.", True),
    ("Say hey, my name, then look at my screen.", False),
    ("Can you look at my screen layout later?", False),
])
def test_say_refuses_a_clip_that_speaks_a_consent_phrase(text, refused):
    assert vision.speaks_consent(text) is refused


def test_say_refuses_it_before_anything_is_synthesized(state, monkeypatch):
    synth = []
    monkeypatch.setattr(server, "_speak", lambda *a, **k: synth.append(1))
    status, body = _call(server.handle_say, {"text": "Hey procyon, look at my screen.", "lane": "procyon"})
    assert status == 400 and body["code"] == "consent_phrase" and synth == []


# --- his two calls (JJ): the orb off ends consent; a grant lapses ----

class _Sock:
    async def send_json(self, _obj):
        pass


def test_the_orb_going_off_revokes_every_grant_and_what_was_seen(state, stub):
    """(a): the conversation ended, so the consent does. It deletes the captures, as every revoke does."""
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    server._vision_voice(state, "Hey mizar, look at my screen.", his_voice=True)
    _, body = _call(server.handle_still, {"lane": "procyon"})
    assert os.path.exists(body["path"])
    state.channel_open = True
    asyncio.run(server._on_control(state, json.dumps({"type": "channel", "value": False}), _Sock()))  # type: ignore[arg-type]
    assert state.vision_grants == {} and not os.path.exists(body["path"])


def test_the_orb_coming_on_grants_nothing(state):
    state.channel_open = False
    asyncio.run(server._on_control(state, json.dumps({"type": "channel", "value": True}), _Sock()))  # type: ignore[arg-type]
    assert state.vision_grants == {}


def test_a_grant_lapses_after_thirty_minutes(state, stub):
    """(b): a grant he never revokes still ends: VISION_GRANT_S after he said it."""
    assert config.VISION_GRANT_S == 1800.0
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    _, body = _call(server.handle_still, {"lane": "procyon"})
    kept = body["path"]
    state.vision_grants["procyon"]["at"] = time.time() - config.VISION_GRANT_S - 1
    status, body = _call(server.handle_still, {"lane": "procyon"})
    assert status == 409 and body["code"] == "consent_lapsed" and "look at my screen" in body["remedy"]
    assert state.vision_grants == {} and not os.path.exists(kept), "a lapse takes back what was seen, like a revoke"
    assert len(stub) == 1, "nothing grabbed after the lapse"


def test_saying_it_again_renews_the_grant(state, stub):
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    state.vision_grants["procyon"]["at"] = time.time() - config.VISION_GRANT_S + 60    # a minute left
    server._vision_voice(state, "Hey procyon, you can look at my screen.", his_voice=True)
    assert config.VISION_GRANT_S - 5 <= state.snapshot()["vision"]["grants"]["procyon"]["left_s"] <= config.VISION_GRANT_S


def test_a_lapse_deletes_its_captures_on_time_with_nothing_touching_consent(state, stub):
    """mizar on ff31ecf (vela 18:14): a lapse deleted captures only when consent was next touched, so describe's 'a lapse
    deletes what was captured' could wait hours. The serve's sweep, every VISION_SWEEP_S, does it on its own."""
    assert config.VISION_SWEEP_S == 60.0
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    _, body = _call(server.handle_still, {"lane": "procyon"})
    state.vision_grants["procyon"]["at"] = time.time() - config.VISION_GRANT_S - 1
    assert server._vision_sweep([state]) == {"main": ["procyon"]}
    assert state.vision_grants == {} and not os.path.exists(body["path"])
    assert server._vision_sweep([state]) == {}, "nothing left to sweep"


def test_the_sweep_runs_on_every_serve():
    import inspect
    src = inspect.getsource(server.make_app) if hasattr(server, "make_app") else inspect.getsource(server)
    assert "app.on_startup.append(_start_vision_sweep)" in src and "app.on_cleanup.append(_stop_vision_sweep)" in src


def test_status_shows_the_time_left_and_never_a_lapsed_grant(state):
    server._vision_voice(state, "Hey procyon, look at my screen.", his_voice=True)
    server._vision_voice(state, "Hey mizar, look at my screen.", his_voice=True)
    state.vision_grants["procyon"]["at"] = time.time() - 600
    state.vision_grants["mizar"]["at"] = time.time() - config.VISION_GRANT_S - 1
    v = state.snapshot()["vision"]
    assert v["granted"] == ["procyon"], "a lapsed grant is not shown as granted, even before anything touches it"
    assert 1190 <= v["grants"]["procyon"]["left_s"] <= 1200
    assert "mizar" not in v["grants"]
