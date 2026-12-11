"""scripts/pageprofile.py never reaches his live server or his data (the reviewer's safety read of the first version).

S1: a scratch folder copied from his sessions carried `main.server.json` (his port and token), and the CLI finds its
server through that file, so the cleanup's `stop` could have stopped his live server. S2: the live-folder refusal fell
back to the worktree and missed links. S3: a copied real transcript would have been rendered. S4: WebSockets to the
colony were not blocked. Each is a test here; nothing starts a browser or a command-bridge server.

Run:  python -m pytest tests/test_pageprofile.py -q
"""
import importlib.util
import json
import os
import pathlib
import socket
import subprocess
import sys
import threading

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "pageprofile.py"
spec = importlib.util.spec_from_file_location("pageprofile", SCRIPT)
pp = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
spec.loader.exec_module(pp)  # type: ignore[union-attr]


@pytest.fixture
def scratch(tmp_path):
    """A scratch folder with a lane canvas, and a separate stand-in for the live sessions folder."""
    live = tmp_path / "live" / "sessions"
    live.mkdir(parents=True)
    sdir = tmp_path / "scratch"
    (sdir / "main.canvas" / "magnus").mkdir(parents=True)
    return sdir, os.path.normcase(os.path.realpath(live))


def test_a_clean_scratch_folder_passes(scratch):
    sdir, live = scratch
    assert pp.preflight(str(sdir), "magnus", 8797, live) is None


def test_s1_a_copied_runtime_file_is_refused(scratch):
    sdir, live = scratch
    (sdir / "main.server.json").write_text(json.dumps({"port": 8765, "token": "his", "pid": 1}), encoding="utf-8")
    why = pp.preflight(str(sdir), "magnus", 8797, live)
    assert why and "main.server.json" in why and "runtime" in why


def test_s1_the_cli_is_used_only_when_the_runtime_file_names_this_run(scratch):
    sdir, _ = scratch
    ours = {4242, 4243}          # the launcher this run started, and the server it runs as its child
    assert not pp.runtime_is_ours(str(sdir), 8797, ours), "no runtime file: no CLI call"
    rt = sdir / "main.server.json"
    rt.write_text(json.dumps({"port": 8765, "pid": 4243}), encoding="utf-8")
    assert not pp.runtime_is_ours(str(sdir), 8797, ours), "his port"
    rt.write_text(json.dumps({"port": 8797, "pid": 99}), encoding="utf-8")
    assert not pp.runtime_is_ours(str(sdir), 8797, ours), "a pid outside this run's tree"
    rt.write_text(json.dumps({"port": 8797, "pid": 4243}), encoding="utf-8")
    assert pp.runtime_is_ours(str(sdir), 8797, ours), "the child the launcher runs"


def test_s1_a_copied_runtime_file_is_never_contacted(scratch, tmp_path):
    """The whole script, run on a folder whose copied runtime file points at a listener standing in for his server:
    it refuses, and the listener never sees a connection."""
    sdir, _ = scratch
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    srv.settimeout(0.2)
    port = srv.getsockname()[1]
    hits = []
    done = threading.Event()

    def accept():
        while not done.is_set():
            try:
                c, _ = srv.accept()
                hits.append(1)
                c.close()
            except OSError:
                pass
    threading.Thread(target=accept, daemon=True).start()
    (sdir / "main.server.json").write_text(json.dumps({"host": "127.0.0.1", "port": port, "token": "his",
                                                       "pid": os.getpid()}), encoding="utf-8")
    out = run_script("--session-dir", str(sdir), "--port", str(pp.free_port()))
    done.set()
    srv.close()
    assert out.returncode == 2 and "refused" in out.stdout, out.stdout + out.stderr
    assert hits == [], "the copied runtime file's server was contacted"


def run_script(*args: str) -> subprocess.CompletedProcess:
    """The whole script, on a free port, and nothing it started outlives the test: a fixed port once collided with an
    orphan this test's own timeout left behind (the timeout killed the script, not the server under it)."""
    import psutil
    p = subprocess.Popen([sys.executable, str(SCRIPT), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True)
    try:
        so, se = p.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        for c in psutil.Process(p.pid).children(recursive=True):
            c.kill()
        p.kill()
        so, se = p.communicate()
    return subprocess.CompletedProcess(p.args, p.returncode, so, se)


@pytest.mark.skipif(os.name != "nt", reason="the job object is Windows-only; elsewhere the finally and hard stop remain")
def test_a_killed_run_takes_what_it_started_with_it():
    """The orphan case itself: a run killed from outside (no finally runs) must not leave its children holding ports."""
    import psutil
    code = ("import importlib.util,subprocess,sys,time;"
            f"s=importlib.util.spec_from_file_location('pp',{str(SCRIPT)!r});m=importlib.util.module_from_spec(s);"
            "s.loader.exec_module(m);assert m.bind_children_to_me();"
            "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);print(c.pid,flush=True);"
            "time.sleep(120)")
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert parent.stdout is not None
    child = int(parent.stdout.readline())
    assert psutil.pid_exists(child)
    parent.kill()
    parent.wait(timeout=10)
    try:
        psutil.Process(child).wait(timeout=10)
    except psutil.NoSuchProcess:
        pass
    assert not psutil.pid_exists(child), "the child outlived the killed run"


def test_a_port_already_in_use_is_refused_before_anything_starts(scratch):
    """Something else listening on the chosen port: a /health answer would come from it, so nothing runs."""
    sdir, _ = scratch
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    try:
        out = run_script("--session-dir", str(sdir), "--port", str(taken.getsockname()[1]))
    finally:
        taken.close()
    assert out.returncode == 2 and "already in use" in out.stdout, out.stdout + out.stderr
    assert not (sdir / "serve.log").exists(), "a server was started"


def test_s2_the_live_folder_and_anything_inside_it_are_refused(scratch):
    sdir, live = scratch
    assert "live sessions folder" in pp.preflight(live, "magnus", 8797, live)
    inside = pathlib.Path(live) / "copy"
    (inside / "main.canvas" / "magnus").mkdir(parents=True)
    assert "live sessions folder" in pp.preflight(str(inside), "magnus", 8797, live)


def test_s2_a_link_into_the_live_folder_is_refused(scratch, tmp_path):
    sdir, live = scratch
    target = pathlib.Path(live) / "copy"
    (target / "main.canvas" / "magnus").mkdir(parents=True)
    link = tmp_path / "looks-like-scratch"
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        if r.returncode != 0:
            pytest.skip("no junction here")
    else:
        os.symlink(target, link, target_is_directory=True)
    assert "live sessions folder" in pp.preflight(str(link), "magnus", 8797, live)


def test_s2_nothing_runs_when_git_cannot_name_the_live_folder(scratch, tmp_path):
    sdir, _ = scratch
    assert pp.live_sessions_dir(str(tmp_path)) is None, "a folder outside any git checkout"
    assert "git could not name" in pp.preflight(str(sdir), "magnus", 8797, None)


def test_s2_the_live_folder_is_the_main_checkouts_by_real_path():
    live = pp.live_sessions_dir()
    if live is None:
        pytest.skip("not run from a git checkout (an archive export): the harness refuses to run there, by design")
    assert live.endswith(os.path.normcase(os.path.join("", "sessions")))
    assert live == os.path.normcase(os.path.realpath(live))


def test_s3_a_transcript_without_the_made_up_marker_is_refused(scratch):
    sdir, live = scratch
    for name in ("main.jsonl", "main.said.jsonl"):
        (sdir / name).write_text('{"text": "his words"}\n', encoding="utf-8")
        assert "may be his real transcript" in pp.preflight(str(sdir), "magnus", 8797, live)
        (sdir / (name + pp.MARK)).write_text("", encoding="utf-8")
        assert pp.preflight(str(sdir), "magnus", 8797, live) is None


def test_s3_the_made_up_transcript_is_made_up_and_never_overwrites_a_real_one(scratch):
    sdir, _ = scratch
    (sdir / "main.jsonl").write_text('{"text": "his words"}\n', encoding="utf-8")
    with pytest.raises(RuntimeError):
        pp.write_fake_transcript(str(sdir), 5, "magnus")
    assert (sdir / "main.jsonl").read_text(encoding="utf-8") == '{"text": "his words"}\n'
    (sdir / "main.jsonl").unlink()
    pp.write_fake_transcript(str(sdir), 50, "magnus")
    rows = [json.loads(ln) for ln in (sdir / "main.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 50 and (sdir / ("main.jsonl" + pp.MARK)).exists()
    words = set(pp.WORDS)
    assert all(w.strip(".").lower() in words for r in rows for w in r["text"].split())


def test_his_port_is_refused(scratch):
    sdir, live = scratch
    assert "his live server" in pp.preflight(str(sdir), "magnus", 8765, live)


def test_the_fake_fleet_is_made_up_and_shaped_like_the_board():
    b = pp.fake_board(4, 40, 5, 1000.0)
    assert sorted(b) == pp.fake_lanes(4) == ["fleet01", "fleet02", "fleet03", "fleet04"]
    files = [(p, f) for ln in b.values() for p, f in ln["files"].items()]
    assert len(files) == 40
    assert all(p.startswith("D:/dev/made-up-repo-") and f["in_repo"] and f["repo"].startswith("made-up-repo-")
               for p, f in files)
    assert sum(1000.0 - f["t"] < 15 for _, f in files) == 5, "exactly ACTIVE files touched in the last seconds"
    assert pp.fake_board(4, 40, 5, 1000.0) == b, "the same board for the same clock: before and after compare"


def test_only_the_fleet_board_is_swapped():
    board_at = lambda epoch: {"fleet01": {"files": {}, "at": epoch}}   # noqa: E731
    push = json.dumps({"type": "lane_activity", "server_epoch": 50.0, "lanes": {}, "pins": {"x": 1}})
    got = json.loads(pp.swap_fleet(push, board_at))
    assert got["lanes"] == {"fleet01": {"files": {}, "at": 50.0}} and got["pins"] == {"x": 1}
    hello = json.dumps({"type": "state", "lane_activity": {"server_epoch": 9.0, "lanes": {}}, "lanes": ["demo"]})
    got = json.loads(pp.swap_fleet(hello, board_at))
    assert got["lane_activity"]["lanes"]["fleet01"]["at"] == 9.0 and got["lanes"] == ["demo"]
    for other in (json.dumps({"type": "turn", "text": "lane_activity in words"}), b"\x00\x01audio", "not json"):
        assert pp.swap_fleet(other, board_at) == other


def test_a_bad_fleet_spec_is_refused_before_anything_starts(scratch):
    sdir, _ = scratch
    out = run_script("--session-dir", str(sdir), "--fake-fleet", "x,y")
    assert out.returncode != 0
    out = run_script("--session-dir", str(sdir), "--fake-fleet", "0,10")
    assert out.returncode == 2 and "LANES,FILES" in out.stdout, out.stdout + out.stderr
    assert not (sdir / "serve.log").exists()


@pytest.mark.parametrize("gate,refused", [("50", True), ("60", True), ("61", False)])
def test_the_cpu_gate_refuses_a_machine_at_or_over_it(scratch, monkeypatch, capsys, gate, refused):
    """The reading is the test's own: a quiet machine really reads 0. (A bad fleet spec, which the script refuses right
    after the gate, so one that lets the run on still starts nothing.)"""
    import psutil
    monkeypatch.setattr(psutil, "cpu_percent", lambda interval=None: 60.0)
    monkeypatch.setattr(sys, "argv", ["pageprofile.py", "--session-dir", str(scratch[0]), "--cpu-gate", gate, "--fake-fleet", "0,10"])
    assert pp.main() == 2
    said = capsys.readouterr().out
    assert ("total CPU 60 pct" in said) == refused and ("LANES,FILES" in said) != refused


def test_s4_the_colony_is_refused_for_requests_and_websockets_on_every_local_name():
    class Ctx:
        def __init__(self):
            self.http, self.ws = [], []

        def route(self, pattern, _h):
            self.http.append(pattern)

        def route_web_socket(self, pattern, _h):
            self.ws.append(pattern)
    ctx = Ctx()
    pp.block_colony(ctx, __import__("collections").Counter())
    for host in ("127.0.0.1", "localhost", "[::1]"):
        assert f"**://{host}:8790/**" in ctx.http and f"ws://{host}:8790/**" in ctx.ws
    assert "**/tni/**" in ctx.http and "**/tni/**" in ctx.ws
