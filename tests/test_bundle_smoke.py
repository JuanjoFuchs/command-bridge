"""The check release.yml runs on the Windows bundle (scripts/bundle_smoke.py), on stand-in programs: one that serves its
page, and one broken each way a bundle can be."""
import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("bundle_smoke", ROOT / "scripts" / "bundle_smoke.py")
assert _spec and _spec.loader
bundle_smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bundle_smoke)

PROGRAM = '''
import http.server, json, os, sys, time
MODE, WHAT = sys.argv[1], sys.argv[2]
if WHAT == "download":
    if MODE == "no-model":
        print(json.dumps({"error": "404"}))
        sys.exit(1)
    open(os.path.join(os.environ["COMMAND_BRIDGE_MODELS_DIR"], sys.argv[3]), "w").close()
    print(json.dumps({"ok": True}))
    sys.exit(0)
if WHAT == "say":
    if MODE == "crashes":
        print("the connection was closed")
        sys.exit(1)
    if MODE == "hangs":
        time.sleep(60)
    print(json.dumps({"spoke": False, "error": "no config.json"} if MODE == "no-voice" else {"spoke": False} if MODE == "says-nothing" else {"spoke": "held", "reason": "no_client"}))
    sys.exit(0)
if MODE == "stops":
    print("no such folder: web/vendor")
    sys.exit(3)
print(sorted(k for k in os.environ if k.startswith("COMMAND_BRIDGE_")), os.environ["COMMAND_BRIDGE_TTS"], os.getcwd(), flush=True)
PAGES = {"/health": b"{}", "/": b'<iframe id="ui">', "/ui": b'<div id="typebox">', "/vendor/lib-1/lib.min.js": b"lib()"}
if MODE == "no-ui":
    del PAGES["/ui"]
if MODE == "error-page":
    PAGES["/"] = b"command_bridge/web/shell.html missing"
if MODE == "other-script":
    PAGES["/vendor/lib-1/lib.min.js"] = b"other()"
if MODE == "silent":
    del PAGES["/health"]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(self.path)
        self.send_response(200 if body is not None else 500)
        self.end_headers()
        self.wfile.write(body or b"missing")
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H).serve_forever()
'''


@pytest.fixture
def run(tmp_path, monkeypatch):
    program, web = tmp_path / "program.py", tmp_path / "web"
    program.write_text(PROGRAM, encoding="utf-8")
    (web / "vendor" / "lib-1").mkdir(parents=True)
    (web / "vendor" / "lib-1" / "lib.min.js").write_bytes(b"lib()")
    made = []
    real = bundle_smoke.subprocess.Popen
    monkeypatch.setattr(bundle_smoke.subprocess, "Popen", lambda *a, **k: made.append(real(*a, **k)) or made[-1])

    def go(mode: str, limit: float = 20, **voice) -> int:
        code = bundle_smoke.smoke([sys.executable, str(program), mode], limit, web, **voice)
        assert made[-1].poll() is not None             # (stopped, whatever happened)
        return code
    return go


def test_a_bundle_that_serves_its_page_passes(run, capsys):
    assert run("whole") == 0
    assert "1 scripts" in capsys.readouterr().out


@pytest.mark.parametrize("mode,says", [
    ("stops", "stopped by itself, exit 3"),
    ("no-ui", "/ui: HTTP Error 500"),
    ("error-page", '/ does not hold id="ui"'),
    ("other-script", "/vendor/lib-1/lib.min.js is not the script"),
])
def test_a_broken_bundle_fails_and_says_why(run, capsys, mode, says):
    assert run(mode) == 1
    assert says in capsys.readouterr().out


def test_a_server_that_never_comes_up_fails_at_the_limit(run, capsys):
    began = time.monotonic()
    assert run("silent", limit=2) == 1
    assert time.monotonic() - began < 6
    assert "did not answer within 2 s" in capsys.readouterr().out


def test_what_serve_printed_is_shown_on_a_failure(run, capsys):
    run("stops")
    assert "no such folder: web/vendor" in capsys.readouterr().out


@pytest.mark.parametrize("voice,model", [("kokoro", "kokoro"), ("piper", "voice")])
def test_a_bundle_that_speaks_passes_its_own_download_and_say_run_with_that_voice(run, capsys, tmp_path, monkeypatch, voice, model):
    seen = []
    real = bundle_smoke.ask
    monkeypatch.setattr(bundle_smoke, "ask", lambda program, words, env, limit: seen.append((words[0], env["COMMAND_BRIDGE_TTS"])) or real(program, words, env, limit))
    assert run("whole", voice=voice, models=str(tmp_path)) == 0
    assert f"ok: {voice} speaks" in capsys.readouterr().out
    assert (tmp_path / model).exists() and seen == [("download", voice), ("say", voice)]


@pytest.mark.parametrize("mode,says", [
    ("no-voice", "kokoro: `say`: no config.json"),
    ("says-nothing", "kokoro: `say` answered"),
    ("crashes", "kokoro: `say` gave no answer, exit 1: the connection was closed"),
    ("no-ui", "/ui: HTTP Error 500"),
])
def test_a_bundle_that_cannot_speak_fails_and_says_why(run, capsys, tmp_path, mode, says):
    assert run(mode, voice="kokoro", models=str(tmp_path)) == 1
    out = capsys.readouterr().out
    assert says in out and "what serve printed" in out


def test_a_voice_whose_model_cannot_be_fetched_fails_before_anything_is_started(tmp_path, capsys):
    program = tmp_path / "program.py"
    program.write_text(PROGRAM, encoding="utf-8")
    assert bundle_smoke.smoke([sys.executable, str(program), "no-model"], 20, voice="kokoro", models=str(tmp_path)) == 1
    assert "FAILED: kokoro: `download`: 404" in capsys.readouterr().out


def test_a_command_that_never_ends_is_an_answer_too(tmp_path):
    program = tmp_path / "program.py"
    program.write_text(PROGRAM, encoding="utf-8")
    env = bundle_smoke.environment(str(tmp_path), "kokoro", str(tmp_path))
    assert bundle_smoke.ask([sys.executable, str(program), "hangs"], ["say"], env, 1) == ({}, "`say` did not end within 1 s")


def test_every_voice_asked_for_is_tried_after_the_page_and_one_failing_fails_it(monkeypatch):
    tried = []
    monkeypatch.setattr(bundle_smoke, "smoke", lambda command, limit, voice="none", models=None: tried.append((voice, models)) or int(voice == "kokoro"))
    assert bundle_smoke.main(["--speak", "kokoro", "--speak", "piper", "--models", "m", "--", "x.exe"]) == 1
    assert tried == [("none", None), ("kokoro", "m"), ("piper", "m")]
    assert bundle_smoke.main(["--", "x.exe"]) == 0


def test_nothing_of_this_machines_command_bridge_reaches_it(run, capsys, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_TTS", "kokoro")
    monkeypatch.setenv("COMMAND_BRIDGE_TOKEN", "secret")
    run("error-page")
    said = capsys.readouterr().out
    assert "COMMAND_BRIDGE_TOKEN" not in said and "] none " in said and "cb-smoke-" in said
    assert str(ROOT) not in said.split("] none ")[1].splitlines()[0]


def test_the_script_asks_for_the_libraries_this_checkout_ships():
    scripts = [p.name for p in (bundle_smoke.WEB / "vendor").rglob("*.js")]
    assert "mermaid.min.js" in scripts and os.path.isfile(bundle_smoke.WEB / "shell.html")
    for path, mark in bundle_smoke.PAGES.items():
        page = {"/": "shell.html", "/ui": "index.html"}[path]
        assert mark in (bundle_smoke.WEB / page).read_bytes()
