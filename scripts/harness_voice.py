"""The voice a browser harness speaks with: Windows' own (sapi) there, Piper anywhere else. The harnesses named sapi
outright, so on Linux every clip failed and each check that needs one read as a page fault.

    env = dict(os.environ, COMMAND_BRIDGE_DIR=workdir, **harness_voice.env())"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from command_bridge import config  # noqa: E402


def env() -> dict[str, str]:
    if os.name == "nt":
        return {"COMMAND_BRIDGE_TTS": "sapi"}
    places = [config.models_dir(), os.path.expanduser("~/.local/share/command-bridge/models")]
    voice = f"{config.DEFAULT_PIPER_VOICE}.onnx"
    models = next((d for d in places if os.path.isfile(os.path.join(d, voice))), None)
    if models is None:
        raise SystemExit(f"no {voice} in {' or '.join(places)}: run `command-bridge setup`")
    return {"COMMAND_BRIDGE_TTS": "piper", "COMMAND_BRIDGE_MODELS_DIR": models}
