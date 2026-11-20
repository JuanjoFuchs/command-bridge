"""Start the REAL server for the baseline end-to-end suite, with only the models stood in for.

Run as a subprocess by `test_baseline_lanes.py`: `python tests/e2e/fake_serve.py serve --port ...`.
Everything an agent touches is the shipped code — `cli.main(["serve", ...])`, the aiohttp app, the
`/ws` audio path, the energy segmenter, the wake gate, lane routing, the turn log, held clips,
graceful shutdown. Three things are replaced, all of them models at the system boundary:

* **Speech recognition.** `Recognizer.transcribe` returns the next line of `<COMMAND_BRIDGE_DIR>/
  asr-script.txt` instead of decoding. The audio still arrives as PCM over the socket and is still
  segmented by the real `UtteranceBuffer`; only the words are scripted, so a turn's text is known
  in advance and no model loads (the live server holds the GPU).
* **Text to speech.** `tts.synthesize` returns a few bytes of silence per character.
* **Voiceprint.** The embedder points at a model that does not exist, so identity grants nothing
  and withholds nothing — routing is what this suite measures.

The caller isolates the process: COMMAND_BRIDGE_DIR, USERPROFILE/HOME and LOCALAPPDATA all point at a
scratch directory, so nothing here can reach a real session, canvas or setting.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from command_bridge import asr, tts, voiceprint  # noqa: E402
from command_bridge.canvas import folder as canvas_folder  # noqa: E402
from command_bridge.canvas import server as canvas_server  # noqa: E402

SCRIPT_NAME = "asr-script.txt"


def _script_path() -> str:
    return os.path.join(os.environ["COMMAND_BRIDGE_DIR"], SCRIPT_NAME)


def _next_line() -> str:
    """Pop the first line of the script: the words of the utterance that just closed."""
    path = _script_path()
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    if not lines:
        return ""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(line + "\n" for line in lines[1:]))
    return lines[0]


class ScriptedRecognizer(asr.Recognizer):
    def transcribe(self, samples, piece: bool = False):  # type: ignore[override]
        return "" if piece else _next_line()

    def try_transcribe(self, samples):  # type: ignore[override]
        return ""          # no live preview: it would consume a scripted line


def _synthesize(text, voice=None, speed=None, pause=None):
    return b"\x00\x00" * 160 * max(1, len(text)), 16000


def _synthesize_timed(text, voice=None, speed=None, pause=None, timings=False):
    pcm, rate = _synthesize(text)
    return pcm, rate, None


_embedder_init = voiceprint.Embedder.__init__


def _no_voiceprint(self, model_path=None):
    _embedder_init(self, os.path.join(os.environ["COMMAND_BRIDGE_DIR"], "no-voiceprint.onnx"))


def install() -> None:
    asr.Recognizer = ScriptedRecognizer  # type: ignore[misc]
    tts.synthesize = _synthesize  # type: ignore[assignment]
    tts.synthesize_timed = _synthesize_timed  # type: ignore[assignment]
    tts.warm = lambda: {}  # type: ignore[assignment]
    tts.available = lambda: "fake (e2e)"  # type: ignore[assignment]
    voiceprint.Embedder.__init__ = _no_voiceprint  # type: ignore[method-assign]
    home = os.environ["COMMAND_BRIDGE_DIR"]
    # Belt and braces over the HOME redirect: these paths were computed at import time.
    canvas_folder.LEGACY_FILE = canvas_folder.Path(home) / "legacy-canvas.json"
    canvas_server.STATE_FILE = canvas_server.Path(home) / "canvas-state.json"
    canvas_server.DRAW_SHOTS_DIR = canvas_server.Path(home) / "draws"
    canvas_server._spawn_draw_shot = lambda lane, out: None


if __name__ == "__main__":
    install()
    from command_bridge import cli

    raise SystemExit(cli.main(sys.argv[1:]))
