"""A server that can't speak says so, instead of answering `queued` and staying silent.

2026-11-09 10:22: a restart ran on an interpreter without `kokoro_onnx`. The server came up, `/health`
answered, `say --now` returned `spoke: queued`, and five clips died in a background task nobody read.
JJ: "I think since the restart, the command bridge server is dropping your say."
magnus, 10:32: make a restart that loses the engines fail loudly.
"""
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import types
import urllib.request
from typing import Any

import pytest

from command_bridge import cli, config, server, timing, tts


# ------------------------------------------------------------------------------ `serve` refuses
def _serve(monkeypatch, tmp_path, capsys, backend="kokoro", module=True, model="m.onnx", voices="v.bin",
           broken_import=None):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "tts_backend", lambda: backend)
    monkeypatch.setattr(config, "have_module", lambda name: module if name == "kokoro_onnx" else True)
    monkeypatch.setattr(config, "kokoro_model", lambda: model)
    monkeypatch.setattr(config, "kokoro_voices_bin", lambda: voices)
    monkeypatch.setattr(config, "kokoro_import_error", lambda: broken_import)
    ran, wrote = [], []
    monkeypatch.setattr(server, "run", lambda **kw: ran.append(kw))
    monkeypatch.setattr(cli, "write_runtime", lambda *a, **kw: wrote.append(a))
    args = types.SimpleNamespace(session="s", host="127.0.0.1", port=1, token="t", no_wake_gate=False,
                                 lan=False, wake=None)
    code = None
    try:
        cli.cmd_serve(args)
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip() else None), ran, wrote


@pytest.mark.parametrize("broken", [{"module": False}, {"model": None}, {"voices": None},
                                    {"broken_import": "OSError: DLL load failed while importing onnxruntime_pybind11_state"}])
def test_serve_refuses_when_the_configured_kokoro_cannot_load(monkeypatch, tmp_path, capsys, broken):
    code, out, ran, wrote = _serve(monkeypatch, tmp_path, capsys, **broken)
    assert code == 1 and out["code"] == "tts_unavailable"
    assert "bin/command-bridge" in out["remedy"]
    assert not ran, "the server started with no voice"
    assert not wrote, "a refused serve must not leave a runtime file claiming a server"


def test_the_refusal_names_the_interpreter_it_ran_on(monkeypatch, tmp_path, capsys):
    """Which python is the whole of the 11-09 diagnosis."""
    import sys
    _, out, _, _ = _serve(monkeypatch, tmp_path, capsys, module=False)
    assert sys.executable in out["error"]


def test_serve_starts_when_kokoro_can_load(monkeypatch, tmp_path, capsys):
    code, _, ran, wrote = _serve(monkeypatch, tmp_path, capsys)
    assert code is None and len(ran) == 1 and len(wrote) == 1


def _plant_package(monkeypatch, tmp_path, name, body):
    """A package by this name, first on the path, whose import runs `body`: found by `find_spec`, broken on import."""
    pkg = tmp_path / "planted" / name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(body, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path / "planted"))
    for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        monkeypatch.delitem(sys.modules, mod)


@pytest.mark.parametrize("name,body", [
    ("kokoro_onnx", "raise ImportError('No module named espeakng_loader')"),
    ("onnxruntime", "raise OSError('DLL load failed while importing onnxruntime_pybind11_state')"),
])
def test_a_package_that_is_found_but_wont_import_is_caught(monkeypatch, tmp_path, name, body):
    """find_spec finds a broken install; only importing it tells. Before, serve started and the first say was lost."""
    _plant_package(monkeypatch, tmp_path, name, body)
    if name == "onnxruntime":   # kokoro_onnx itself imports fine but pulls the broken runtime in
        _plant_package(monkeypatch, tmp_path, "kokoro_onnx", "import onnxruntime")
    assert config.have_module("kokoro_onnx")
    err = config.kokoro_import_error()
    assert err and ("espeakng_loader" in err or "DLL load failed" in err), err
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    monkeypatch.setattr(config, "kokoro_model", lambda: "m.onnx")
    monkeypatch.setattr(config, "kokoro_voices_bin", lambda: "v.bin")
    reason = config.kokoro_cannot_start()
    assert reason and "won't import" in reason and sys.executable in reason


def test_the_real_kokoro_imports_here():
    """The venv this suite runs on can speak: the guard's import isn't what refuses a healthy serve."""
    pytest.importorskip("kokoro_onnx", reason="the kokoro extra is not installed (a core-deps CI run)")
    assert config.kokoro_import_error() is None


@pytest.mark.parametrize("backend", ["sapi", "piper", "none"])
def test_another_backend_is_not_held_to_kokoro(monkeypatch, tmp_path, capsys, backend):
    code, _, ran, _ = _serve(monkeypatch, tmp_path, capsys, backend=backend, module=False, model=None)
    assert code is None and len(ran) == 1


def test_the_code_is_in_describe():
    assert "tts_unavailable" in cli.ERROR_CODES


# --------------------------------------------------------------------------- `say` tells the agent
class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


class _Page:
    async def send_json(self, _payload):
        pass

    async def send_bytes(self, _data):
        pass


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "turn_detect_enabled", lambda: False)
    st = server.TunnelState("loud", token=None, gate_enabled=True)
    st.consumed_cursor = -1
    st.clients.add(_Page())
    st.channel_open = True
    st.capturing = True
    monkeypatch.setattr(server.tts, "synthesize", lambda *a, **k: (b"\x00\x00" * 1000, 22050))
    monkeypatch.setattr(server.tts._KOKORO, "unavailable_reason", None)
    return st


def _say(state, **body):
    async def go():
        req: Any = _Req(state, {"text": "answer", "async": True, **body})
        resp = await server.handle_say(req)
        await asyncio.sleep(0.2)         # the background synthesis
        return resp
    resp = asyncio.run(go())
    return resp.status, json.loads(resp.text or "{}")


def _stages(state, name):
    return [e for e in timing.read(state.session) if e.get("stage") == name]


def _dead_engine(monkeypatch):
    monkeypatch.setattr(config, "tts_backend", lambda: "kokoro")
    monkeypatch.setattr(server.tts._KOKORO, "unavailable_reason", "the kokoro-onnx package is not importable")


@pytest.mark.parametrize("fire_and_forget", [True, False])
def test_say_is_refused_when_the_engine_is_known_dead(state, monkeypatch, fire_and_forget):
    _dead_engine(monkeypatch)
    status, body = _say(state, **{"async": fire_and_forget})
    assert status == 503 and body["spoke"] is False and body["code"] == "tts_unavailable"
    assert "kokoro-onnx" in body["error"] and body["remedy"]
    assert not _stages(state, "say_requested"), "nothing should have been queued"
    assert [e["code"] for e in _stages(state, "say_refused")] == ["tts_unavailable"]


def test_a_refused_say_drops_none_of_the_lanes_held_clips(state, monkeypatch):
    calls = []

    async def retract(*a, **k):
        calls.append(a)
        return {"dropped": []}
    monkeypatch.setattr(server, "_retract_held", retract)
    _dead_engine(monkeypatch)
    _say(state, replaces="all")
    assert calls == []


def _fail_synthesis(monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(server.tts, "synthesize", boom)


@pytest.mark.parametrize("exc", [server.tts.TTSError("the voice broke"), RuntimeError("the voice broke")])
def test_a_queued_say_that_fails_in_synthesis_is_reported_to_its_lane(state, monkeypatch, exc):
    _fail_synthesis(monkeypatch, exc)
    status, body = _say(state)
    who = state.lanes.default
    assert status == 200 and body.get("queued") is True      # it was accepted; the failure comes after
    [notice] = state.lane_expired[who]
    assert notice["text"] == "answer" and notice["why"] == "synthesis_failed"
    assert "the voice broke" in notice["error"]
    assert state.snapshot()["lane_say_failed"] == {who: 1}
    assert [e["lane"] for e in _stages(state, "say_failed")] == [who]
    assert state.lane_states.get(who, "idle") == "idle", "the card must not stick on synthesizing"


def test_a_say_that_synthesizes_reports_no_failure(state):
    status, _ = _say(state)
    assert status == 200 and not state.lane_expired.get(state.lanes.default)
    assert state.snapshot()["lane_say_failed"] == {}


def test_a_clip_that_simply_expired_does_not_count_as_a_failure(state):
    state.lane_expired["vela"] = [{"text": "old", "clip": "c", "waited_s": 9.0}]
    assert state.snapshot()["lane_say_failed"] == {}


# ---------------------------------------------------------------------- a waiting watch is woken
_IDLE = {"clients": 1, "channel_open": True, "capturing": True, "muted": False, "user_speaking": False,
         "lane": "vela"}
_NOTICE = {"text": "answer", "clip": None, "waited_s": 0.0, "why": "synthesis_failed", "error": "the voice broke"}


def _watch(monkeypatch, tmp_path, later, timeout=5.0):
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))
    calls = {"status": 0, "handed": []}

    def request(session, path, payload=None):
        if path == "/watching":
            if calls["status"] > 2 and payload.get("open"):
                calls["handed"].append(payload)
                return {"expired": [_NOTICE]}
            return {}
        if path != "/status":
            return {}
        calls["status"] += 1
        return _IDLE if calls["status"] <= 2 else later
    monkeypatch.setattr(cli, "_request", request)

    def watch(session, cursor, timeout=0.0, addressed_only=True, lane=None, default_lane=None):
        time.sleep(min(timeout, 0.1))
        return [], cursor
    monkeypatch.setattr(cli.store, "watch", watch)
    return cli.cmd_watch(types.SimpleNamespace(session="s", since=6, timeout=timeout, force=False,
                                               all_turns=False, lane="vela")), calls


def test_a_failed_say_wakes_the_watch_already_waiting(monkeypatch, tmp_path):
    started = time.monotonic()
    out, calls = _watch(monkeypatch, tmp_path, {**_IDLE, "lane_say_failed": {"vela": 1}}, timeout=20.0)
    assert time.monotonic() - started < 8.0, "the failure waited for the watch to run out"
    assert out["reason"] == "say_failed" and out["expired"] == [_NOTICE]
    assert len(calls["handed"]) == 1
    assert "say" in out["next"] and "failed" in out["next_why"].lower()


def test_another_lanes_failure_does_not_wake_me(monkeypatch, tmp_path):
    out, calls = _watch(monkeypatch, tmp_path, {**_IDLE, "lane_say_failed": {"orion": 1}}, timeout=0.6)
    assert out["reason"] == "quiet" and not calls["handed"]


# ---------------------------------------------------------------- doctor reads the RUNNING server
def _voice_check(monkeypatch, status):
    monkeypatch.setattr(cli, "_request", lambda session, path, payload=None: status)
    return cli._running_voice_check("s")


def _engine(**over):
    import sys
    return {"backend": "kokoro", "python": sys.executable, "prefix": sys.prefix, "loaded": True,
            "cannot_speak": None, **over}


def test_doctor_fails_when_the_running_server_cannot_speak(monkeypatch):
    c = _voice_check(monkeypatch, {"voice_engine": _engine(loaded=False, cannot_speak="no kokoro_onnx")})
    assert c["status"] == "failed" and "no kokoro_onnx" in c["detail"] and "bin/command-bridge" in c["remedy"]


def test_doctor_is_green_when_the_running_server_speaks(monkeypatch):
    assert _voice_check(monkeypatch, {"voice_engine": _engine()})["status"] == "ok"


def test_doctor_says_when_the_server_is_on_another_interpreter(monkeypatch):
    c = _voice_check(monkeypatch, {"voice_engine": _engine(prefix="C:/somewhere/else", python="C:/somewhere/else/python.exe")})
    assert c["status"] == "degraded" and "C:/somewhere/else/python.exe" in c["detail"]


def test_doctor_says_when_the_server_does_not_report_its_voice(monkeypatch):
    assert _voice_check(monkeypatch, {"clients": 0})["status"] == "degraded"


def test_doctor_says_when_the_running_voice_fell_back_to_the_cpu(monkeypatch):
    c = _voice_check(monkeypatch, {"voice_engine": _engine(device="cpu", fell_back="asked for CUDA, onnxruntime put "
                                                                                 "the voice on the CPU")})
    assert c["status"] == "degraded" and "on the CPU" in c["detail"] and "COMMAND_BRIDGE_TTS_PROVIDER" in c["remedy"]


# ---------------------------------------------- a CUDA voice that onnxruntime silently put on the CPU
def _fake_ort(providers):
    """onnxruntime, stood in for: its session reports `providers`, as a real one does after a silent fallback."""
    import types

    class _Sess:
        def get_providers(self):
            return list(providers)

    class _RunOptions:
        def add_run_config_entry(self, *_a):
            pass
    return types.SimpleNamespace(SessionOptions=lambda: types.SimpleNamespace(), RunOptions=_RunOptions,
                                 InferenceSession=lambda *_a, **_k: _Sess())


def _built(monkeypatch, providers):
    import sys
    import types
    monkeypatch.setitem(sys.modules, "onnxruntime", _fake_ort(providers))
    monkeypatch.setattr(tts.config, "tts_provider", lambda: "cuda")
    monkeypatch.setattr(tts.config, "add_cuda_dll_dirs", lambda: None)
    eng = tts._ResidentKokoro()
    kokoro_cls = types.SimpleNamespace(from_session=lambda sess, voices: types.SimpleNamespace(sess=sess))
    eng._build_kokoro(kokoro_cls, "model.onnx", "voices.bin")
    return eng


def test_a_cuda_session_that_lands_on_the_cpu_is_recorded_with_why(monkeypatch):
    eng = _built(monkeypatch, ["CPUExecutionProvider"])
    assert eng.device == "cpu" and eng.fell_back and "asked for CUDA" in eng.fell_back
    assert "CPUExecutionProvider" in eng.fell_back, "the session's own providers say what it got"


def test_a_cuda_session_on_the_gpu_records_nothing(monkeypatch):
    eng = _built(monkeypatch, ["CUDAExecutionProvider", "CPUExecutionProvider"])
    assert eng.device == "gpu" and eng.fell_back is None


def test_a_rebuild_that_reaches_the_gpu_clears_an_old_fallback(monkeypatch):
    """A reload (the GPU lent and given back, a recycle) that lands on the GPU this time must not keep saying CPU."""
    import sys
    eng = _built(monkeypatch, ["CPUExecutionProvider"])
    assert eng.fell_back
    monkeypatch.setitem(sys.modules, "onnxruntime", _fake_ort(["CUDAExecutionProvider", "CPUExecutionProvider"]))
    eng._build_kokoro(types.SimpleNamespace(from_session=lambda sess, voices: types.SimpleNamespace(sess=sess)),
                      "model.onnx", "voices.bin")
    assert eng.fell_back is None


def test_the_load_stamp_says_why(monkeypatch):
    """`engine_loaded` (memstat.loading's record of the load) carries the fallback, so the log shows it too."""
    import contextlib
    import sys

    from command_bridge import memstat
    monkeypatch.setitem(sys.modules, "onnxruntime", _fake_ort(["CPUExecutionProvider"]))
    monkeypatch.setitem(sys.modules, "kokoro_onnx", types.SimpleNamespace(
        Kokoro=types.SimpleNamespace(from_session=lambda sess, voices: types.SimpleNamespace(sess=sess))))
    monkeypatch.setattr(tts.config, "tts_provider", lambda: "cuda")
    monkeypatch.setattr(tts.config, "add_cuda_dll_dirs", lambda: None)
    monkeypatch.setattr(tts.config, "kokoro_model", lambda: "model.onnx")
    monkeypatch.setattr(tts.config, "kokoro_voices_bin", lambda: "voices.bin")
    seen: dict = {}

    @contextlib.contextmanager
    def loading(engine, phase="load"):
        facts: dict = {}
        yield facts
        seen.update(engine=engine, **facts)
    monkeypatch.setattr(memstat, "loading", loading)
    tts._ResidentKokoro()._load()
    assert seen["engine"] == "tts" and seen["provider"] == "cpu" and "asked for CUDA" in seen["fell_back"]


def test_status_carries_the_fallback(monkeypatch):
    import types
    monkeypatch.setattr(tts.config, "tts_backend", lambda: "kokoro")
    monkeypatch.setattr(tts, "_KOKORO", types.SimpleNamespace(loaded=True, device="cpu", fell_back="asked for CUDA",
                                                              unavailable_reason=None))
    monkeypatch.setattr(tts, "cannot_speak", lambda: None)
    e = tts.engine_state()
    assert e["device"] == "cpu" and e["fell_back"] == "asked for CUDA"


def test_status_reports_the_servers_own_voice(state, monkeypatch):
    _dead_engine(monkeypatch)
    engine = state.snapshot()["voice_engine"]
    assert engine["cannot_speak"] == "the kokoro-onnx package is not importable" and engine["python"]


# ------------------------------------------------- real processes, started without the engine
_NO_KOKORO = "import sys; sys.modules['kokoro_onnx'] = None; "


def _env(tmp_path):
    """A real process's environment. The gatherer's and the companion's commands are set, overriding his repo
    `.env`, so a serve that a planted-broken guard lets start can't launch the real gatherer or TNI (mizar). The
    gatherer's is a name nothing answers to, as conftest's: empty would fall back to TNI's real `agents.js`."""
    return {**os.environ, "COMMAND_BRIDGE_DIR": str(tmp_path), "COMMAND_BRIDGE_HOME": str(tmp_path),
            "COMMAND_BRIDGE_TTS": "kokoro", "COMMAND_BRIDGE_AGENTS_CMD": "tni-agents-never-started-by-a-test",
            "COMMAND_BRIDGE_COMPANION_CMD": ""}


def _port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_a_real_serve_without_the_engine_exits_and_never_listens(tmp_path):
    """The 10:22 restart, end to end. With the guard gone this serves, and the timeout fails the test."""
    port = _port()
    code = (_NO_KOKORO + "from command_bridge.cli import main; "
            f"sys.argv = ['command-bridge', 'serve', '--port', '{port}', '--token', 'probe']; sys.exit(main())")
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=_env(tmp_path), capture_output=True,
                       text=True, timeout=40)
    assert r.returncode == 1, r.stdout + r.stderr
    assert json.loads(r.stdout)["code"] == "tts_unavailable"
    with socket.socket() as s:
        s.settimeout(0.5)
        assert s.connect_ex(("127.0.0.1", port)) != 0, "something is listening"


_BASE = getattr(sys, "_base_executable", sys.executable)


def _lacks_kokoro(python: str) -> bool:
    r = subprocess.run([python, "-c", "import importlib.util as u, sys; sys.exit(0 if u.find_spec('kokoro_onnx') else 3)"],
                       capture_output=True, timeout=30)
    return r.returncode == 3


@pytest.mark.skipif(os.path.normcase(_BASE) == os.path.normcase(sys.executable) or not _lacks_kokoro(_BASE),
                    reason="needs a venv whose base interpreter has no kokoro_onnx: the 11-09 shape")
def test_the_11_09_restart_on_the_venvs_own_base_python_refuses(tmp_path):
    """The 10:22 restart exactly: no stub, no faked module. On Windows a venv's python.exe starts its BASE interpreter
    with the same arguments, so copying the running server's command line from its process ran that one, which has
    no kokoro_onnx. That serve must exit 1 with tts_unavailable naming it, and nothing may listen on its port."""
    port = _port()
    # (kokoro came from his .env that day; `_env` pins it, so his settings can't make this pass or fail)
    env = {**_env(tmp_path), "PYTHONPATH": REPO}
    proc = subprocess.Popen([_BASE, "-m", "command_bridge", "serve", "--port", str(port), "--token", "probe"],
                            cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, err = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate(timeout=30)
        pytest.fail("the base interpreter's serve kept running: it is serving with no voice")
    assert proc.returncode == 1, out + err
    refusal = json.loads(out)
    assert refusal["code"] == "tts_unavailable" and os.path.normcase(_BASE) in os.path.normcase(refusal["error"])
    with socket.socket() as s:
        s.settimeout(0.5)
        assert s.connect_ex(("127.0.0.1", port)) != 0, "something is listening"


def test_a_server_that_lost_its_engine_is_loud_to_doctor_and_say(tmp_path):
    """Past the guard on purpose (`server.run` directly): whatever gets a voiceless server running,
    doctor reads red and `say` is refused."""
    port = _port()
    session = config.DEFAULT_SESSION
    env = _env(tmp_path)
    code = (_NO_KOKORO + "from command_bridge import cli, server; "
            f"cli.write_runtime({session!r}, '127.0.0.1', {port}, 'probe', None); "
            f"server.run(session={session!r}, host='127.0.0.1', port={port}, token='probe', gate_enabled=False, lan=None)")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=REPO, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 60
        engine = None
        while time.monotonic() < deadline:
            try:
                live = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/status?token=probe", timeout=2))
                engine = live.get("voice_engine")
                if engine and engine.get("cannot_speak"):
                    break
            except OSError:
                pass
            time.sleep(0.2)
        assert engine and engine.get("cannot_speak"), engine

        def run(*a):
            return json.loads(subprocess.run([sys.executable, "-m", "command_bridge", *a], cwd=REPO, env=env,
                                             capture_output=True, text=True, timeout=90).stdout)
        doctor = run("doctor")
        [check] = [c for c in doctor["checks"] if c["name"] == "server_voice"]
        assert check["status"] == "failed" and "server_voice" in doctor["failed"]
        said = run("say", "--now", "hello")
        assert said["spoke"] is False and said["code"] == "tts_unavailable", said
    finally:
        proc.kill()
        proc.wait(timeout=30)
