"""The pure half of scripts/voiceprint_route_replay.py: which turns are his, on which route, and the hold-out split
(vela: "a no-model unit test on the split"). The replay itself loads the voiceprint model and runs in an
away slot. Hand-written turns; values by hand."""
import importlib.util
import pathlib

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "voiceprint_route_replay.py"
spec = importlib.util.spec_from_file_location("voiceprint_route_replay", SCRIPT)
assert spec is not None and spec.loader is not None
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)

SPEAKER = {"client": "android_app", "mic": {"route": "speakerphone"}}
HEADSET = {"client": "laptop_browser", "mic": {"route": "headset"}}


def turn(i, hv, wall="2026-11-25T10:00:00-05:00", a=10.0, b=13.0, addressed=True, text="hey magnus"):
    return {"id": i, "final": True, "text": text, "addressed": addressed, "wall": wall, "t_start": a, "t_end": b,
            "heard_via": hv}


def test_the_route_is_client_and_mic():
    assert replay.route_of(turn(1, SPEAKER)) == "android_app:speakerphone"
    assert replay.route_of(turn(1, HEADSET)) == "laptop_browser:headset"
    assert replay.route_of({"id": 1}) is None
    assert replay.route_of(turn(1, {"client": "android_app"})) == "android_app:?"


def test_his_turns_are_addressed_final_in_this_run_and_inside_the_wav():
    turns = [turn(1, SPEAKER), turn(2, SPEAKER, addressed=False),                 # not meant for an agent
             turn(3, SPEAKER, wall="2026-11-24T23:00:00-05:00"),                  # an earlier run
             turn(4, SPEAKER, a=10.0, b=10.5),                                    # under 1 s
             turn(5, SPEAKER, a=900.0, b=905.0),                                  # past the end of the WAV
             turn(6, HEADSET), {**turn(7, SPEAKER), "final": False}, turn(8, None)]
    got = replay.his_turns(turns, "2026-11-25T09:00", wav_s=600.0)
    assert {r: [t["id"] for t in ts] for r, ts in got.items()} == {"android_app:speakerphone": [1],
                                                                     "laptop_browser:headset": [6]}


def test_the_holdout_never_scores_a_turn_that_built_the_centroid():
    build, test = replay.holdout([turn(i, SPEAKER) for i in range(10, 17)])
    assert [t["id"] for t in build] == [10, 12, 14, 16]
    assert [t["id"] for t in test] == [11, 13, 15]
    assert not {t["id"] for t in build} & {t["id"] for t in test}


def test_the_summary_counts_against_the_line():
    assert replay.summary([0.4, 0.5, 0.7]) == {"n": 3, "mean": 0.533, "median": 0.5, "clear": 2, "below": 1}
    assert replay.summary([]) == {"n": 0}


def test_with_no_model_it_refuses_by_path_instead_of_reporting_zeros(tmp_path, monkeypatch, capsys):
    """The away-slot run, from the worktree: config.models_dir() resolved to the worktree's own
    models/, which does not exist, so every embed returned None and the report said `scored: 0` with exit 0, a
    measurement of nothing read as one. No model is loaded here: there is none to load."""
    import json
    import sys
    import wave
    sessions, models = tmp_path / "sessions", tmp_path / "no-models"
    sessions.mkdir()
    models.mkdir()
    with wave.open(str(sessions / "main.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * 20)
    (sessions / "main.jsonl").write_text("\n".join(json.dumps(turn(i, SPEAKER)) for i in (2, 3)), encoding="utf-8")
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(sessions))
    monkeypatch.setenv("COMMAND_BRIDGE_MODELS_DIR", str(models))
    monkeypatch.setattr(sys, "argv", ["replay", "--since", "2026-11-25T09:00"])
    assert replay.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert "no voiceprint model" in out["error"] and str(models) in out["error"], out
    assert "COMMAND_BRIDGE_MODELS_DIR" in out["remedy"], out


def test_held_out_turns_that_all_fail_to_embed_are_refused_not_scored_zero(tmp_path, monkeypatch, capsys):
    """found on b64c036 (vela): the build half embedding is not enough; held-out turns that all fail to embed
    reported `scored: 0` with exit 0, the same silent nothing. A stand-in embedder: the build turn embeds, the held-out
    one does not."""
    import json
    import sys
    import wave

    import numpy as np

    from command_bridge import voiceprint
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    with wave.open(str(sessions / "main.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * 20)
    (sessions / "main.jsonl").write_text("\n".join(json.dumps(turn(i, SPEAKER)) for i in (2, 3)), encoding="utf-8")

    class Fake:
        available, model_path, calls = True, "fake", 0

        def embed(self, samples):
            Fake.calls += 1
            return np.ones(4, dtype=np.float32) if Fake.calls == 1 else None

    monkeypatch.setattr(voiceprint, "Embedder", Fake)
    monkeypatch.setattr(voiceprint, "_load", lambda *a, **k: {})
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(sessions))
    monkeypatch.setattr(sys, "argv", ["replay", "--since", "2026-11-25T09:00"])
    assert replay.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert "held-out" in out["error"], out
