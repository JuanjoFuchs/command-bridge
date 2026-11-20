"""A voiceprint per microphone (spec 066).

JJ, 2026-10-30 09:11: "I think we need to have multiple voice recognition files for me, depending on what
microphone I'm using." One centroid averaged every channel he speaks through. Now each speaker keeps a profile
per mic, learned passively from wake-confirmed turns, and a match takes the best of them all.
"""
import json

import numpy as np
import pytest

from command_bridge import config, server, voiceprint


def _vec(i):
    v = np.zeros(8, dtype=np.float32)
    v[i] = 1.0
    return v


@pytest.fixture
def gallery(tmp_path):
    return str(tmp_path / "voiceprints.json")


def _seed(gallery, name="me", centroid=None, count=100):
    with open(gallery, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "speakers": {name: {"centroid": list(map(float, _vec(0) if centroid is None else centroid)),
                                                      "count": count}}}, fh)


def test_an_old_gallery_still_matches_as_the_profile_all(gallery):
    _seed(gallery)
    assert voiceprint.match_profile(_vec(0), path=gallery) == ("me", pytest.approx(1.0), "all")
    assert voiceprint.match(_vec(0), path=gallery)[0] == "me"


def test_a_turn_enrolls_only_its_own_microphones_profile(gallery):
    _seed(gallery)
    voiceprint.enroll("me", _vec(1), path=gallery, profile="headset")
    rec = voiceprint._load(gallery)["speakers"]["me"]
    assert rec["centroid"] == list(map(float, _vec(0))) and rec["count"] == 100, "the old centroid was blended"
    assert rec["profiles"]["headset"]["count"] == 1


def test_match_takes_the_best_of_every_profile(gallery):
    _seed(gallery)
    for _ in range(voiceprint.PROFILE_MIN):
        voiceprint.enroll("me", _vec(1), path=gallery, profile="headset")
    assert voiceprint.match_profile(_vec(1), path=gallery) == ("me", pytest.approx(1.0), "headset")
    assert voiceprint.match_profile(_vec(0), path=gallery)[2] == "all"


def test_a_profile_under_the_minimum_cannot_match(gallery):
    _seed(gallery)
    for _ in range(voiceprint.PROFILE_MIN - 1):
        voiceprint.enroll("me", _vec(1), path=gallery, profile="headset")
    assert voiceprint.match_profile(_vec(1), path=gallery)[1] == 0.0


def test_known_lists_each_profile(gallery):
    _seed(gallery)
    voiceprint.enroll("me", _vec(1), path=gallery, profile="phone")
    rec = voiceprint.known(gallery)[0]
    assert rec["profiles"]["phone"]["count"] == 1 and rec["count"] == 100


@pytest.mark.parametrize("label,native,want", [
    ("HyperX SoloCast (03f0:0f8e)", False, "solocast"), ("Headset Microphone (Jabra)", False, "headset"),
    ("Some New Mic", False, "other"), (None, False, "other"), ("anything", True, "phone")])
def test_the_microphone_label_picks_the_profile(label, native, want):
    assert config.voice_profile_for(label, native) == want


def test_two_sockets_keep_their_own_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)

    class Ws:
        pass
    a, b = Ws(), Ws()

    st.client_profiles[a] = config.voice_profile_for("HyperX SoloCast")
    st.client_profiles[b] = config.voice_profile_for("Headset Mic")
    assert server._profile_of(st, a) == "solocast" and server._profile_of(st, b) == "headset"
    st.native_clients[a] = object()
    assert server._profile_of(st, a) == "phone"
