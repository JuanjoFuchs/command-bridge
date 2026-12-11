"""scripts/pagecpu.py's arithmetic and guards, with no browser: the shares from two metric samples, the process sum,
the variants it measures, and its refusal of his live port."""
import importlib.util
import os
import pathlib
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("pagecpu", ROOT / "scripts" / "pagecpu.py")
assert _spec and _spec.loader
pagecpu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pagecpu)


def m(**kv):
    return [{"name": k, "value": v} for k, v in kv.items()]


def test_the_main_thread_share_is_the_busy_time_over_the_wall_time_with_its_split():
    a = m(TaskDuration=1.0, ScriptDuration=0.5, RecalcStyleDuration=0.2, LayoutDuration=0.1)
    b = m(TaskDuration=11.0, ScriptDuration=4.5, RecalcStyleDuration=4.2, LayoutDuration=1.1)
    assert pagecpu.main_thread_share(a, b, 20.0) == {"busy": 0.5, "script": 0.2, "style": 0.2, "layout": 0.05}


def test_a_missing_metric_reads_zero_and_a_counter_never_goes_negative():
    assert pagecpu.main_thread_share(m(TaskDuration=5.0), m(), 10.0)["busy"] == 0.0
    assert pagecpu.metric(m(), "Nodes") == 0.0


def test_the_process_share_sums_every_process_and_counts_a_new_one_from_zero():
    before = {1: 10.0, 2: 3.0, 3: 1.0}
    after = {1: 15.0, 2: 3.5, 4: 2.0}            # 3 gone, 4 born
    assert pagecpu.process_share(before, after, 10.0) == round((5.0 + 0.5 + 2.0) / 10.0, 3)


def test_a_zero_wall_time_is_refused():
    with pytest.raises(ValueError):
        pagecpu.main_thread_share(m(), m(), 0)
    with pytest.raises(ValueError):
        pagecpu.process_share({}, {}, 0)


def test_browser_cpu_reads_the_root_and_every_child_and_survives_a_gone_one():
    def proc(pid, u, s, kids=()):
        p = types.SimpleNamespace(pid=pid, cpu_times=lambda: types.SimpleNamespace(user=u, system=s),
                                  children=lambda recursive=True: list(kids))
        return p
    gone = types.SimpleNamespace(pid=9, cpu_times=lambda: (_ for _ in ()).throw(RuntimeError("gone")))
    root = proc(1, 1.0, 0.5, kids=[proc(2, 2.0, 1.0), gone])
    ps = types.SimpleNamespace(Process=lambda pid: root)
    assert pagecpu.browser_cpu(ps, 1) == {1: 1.5, 2: 3.0}
    assert pagecpu.browser_cpu(ps, None) == {}


def test_every_suspect_has_its_own_variant_and_all_off_is_their_sum():
    v = pagecpu.VARIANTS
    assert set(v) == {"baseline", "no-level", "no-glass", "no-css-anim", "all-off"}
    assert v["baseline"] == {"js": [], "css": []}
    assert v["all-off"]["js"] == v["no-level"]["js"]
    assert v["all-off"]["css"] == v["no-glass"]["css"] + v["no-css-anim"]["css"]
    assert '"--level"' in pagecpu.NO_LEVEL and "backdrop-filter: none" in pagecpu.NO_GLASS


def test_it_refuses_his_live_server(capsys):
    with pytest.raises(SystemExit):
        pagecpu.main(["--url", "http://127.0.0.1:8765/?token=x"])
    assert "refusing port 8765" in capsys.readouterr().err


LIVE = [{"session": "main", "host": "127.0.0.1", "port": 8765, "token": "livetok"}]


def _health(table):
    """A stand-in for GET: {url: answer}; anything else doesn't answer."""
    return lambda url: table.get(url)


def test_his_live_server_is_refused_by_its_token_whatever_the_address():
    get = _health({})
    assert "token" in pagecpu.live_reason("https://front.example/?token=livetok", LIVE, get)
    assert "token" in pagecpu.live_reason("http://localhost:8765/?token=livetok", LIVE, get)


def test_his_live_server_is_refused_by_its_server_id_under_another_name():
    get = _health({"http://localhost:8765/health": {"ok": True, "server_id": "S1"},
                   "http://127.0.0.1:8765/health": {"ok": True, "server_id": "S1"}})
    why = pagecpu.live_reason("http://localhost:8765/?token=other", LIVE, get)
    assert why and "live server" in why and "main" in why


def test_a_server_that_cannot_say_which_it_is_is_refused():
    no_id = _health({"https://front.example/health": {"ok": True}})
    assert "doesn't say which server" in pagecpu.live_reason("https://front.example/?token=x", LIVE, no_id)
    assert "doesn't answer" in pagecpu.live_reason("http://127.0.0.1:8799/?token=probe", LIVE, _health({}))


def test_an_isolated_serve_passes():
    get = _health({"http://127.0.0.1:8799/health": {"ok": True, "server_id": "S2"},
                   "http://127.0.0.1:8765/health": {"ok": True, "server_id": "S1"}})
    assert pagecpu.live_reason("http://127.0.0.1:8799/?token=probe", LIVE, get) is None


def test_no_runtime_file_found_refuses_whatever_answers():
    """Fails closed: from an export with no .git, or sessions/ elsewhere, nothing tells his server from another, and
    his live server answers /health with a server_id like any isolated one."""
    get = _health({"http://127.0.0.1:8765/health": {"ok": True, "server_id": "S1"}})
    why = pagecpu.live_reason("http://127.0.0.1:8765/?token=other", [], get)
    assert why and "no live runtime file" in why


def test_main_with_an_empty_live_sessions_folder_refuses_before_any_browser(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(pagecpu, "_get_json", lambda url: {"ok": True, "server_id": "S2"})
    monkeypatch.setattr(pagecpu, "live_session_dirs", lambda: pytest.fail("--live-sessions is the folder read"))
    with pytest.raises(SystemExit):
        pagecpu.main(["--url", "http://127.0.0.1:8799/?token=probe", "--live-sessions", str(tmp_path)])
    assert "no live runtime file" in capsys.readouterr().err


def test_main_refuses_an_alias_of_his_live_server_before_any_browser(monkeypatch, tmp_path, capsys):
    (tmp_path / "main.server.json").write_text('{"session": "main", "host": "127.0.0.1", "port": 8765, "token": "t"}')
    monkeypatch.setattr(pagecpu, "live_session_dirs", lambda: [str(tmp_path)])
    monkeypatch.setattr(pagecpu, "_get_json", lambda url: {"ok": True, "server_id": "S1"})
    with pytest.raises(SystemExit):
        pagecpu.main(["--url", "http://localhost:9999/?token=other"])
    assert "refusing --url" in capsys.readouterr().err


def test_the_runtime_files_are_read_from_every_folder_given(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "main.server.json").write_text('{"token": "t1"}')
    (tmp_path / "a" / "notes.json").write_text('{"token": "no"}')
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "demo.server.json").write_text('{"token": "t2"}')
    toks = sorted(r["token"] for r in pagecpu.live_runtimes([str(tmp_path / "a"), str(tmp_path / "b"), str(tmp_path / "x")]))
    assert toks == ["t1", "t2"]


def test_the_live_folders_include_the_main_checkout_s_sessions(monkeypatch, tmp_path):
    """Run from a worktree, this checkout's sessions/ is not where his server writes: the main checkout's is."""
    import subprocess
    main_git = tmp_path / "main" / ".git"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=str(main_git) + "\n"))
    dirs = pagecpu.live_session_dirs()
    assert os.path.normcase(str(tmp_path / "main" / "sessions")) in dirs
    assert os.path.normcase(os.path.join(pagecpu.REPO, "sessions")) in dirs


def test_a_web_folder_with_no_page_is_refused_before_any_browser(tmp_path, capsys):
    with pytest.raises(SystemExit):
        pagecpu.main(["--web", str(tmp_path)])
    assert "no index.html in --web" in capsys.readouterr().err


def test_an_unknown_variant_is_refused_before_any_browser(capsys):
    with pytest.raises(SystemExit):
        pagecpu.main(["--variants", "baseline,no-such"])
    assert "unknown variant" in capsys.readouterr().err


def _node(nid, fn, url="http://x/index.html?mock=fleet", line=0):
    return {"id": nid, "callFrame": {"functionName": fn, "url": url, "lineNumber": line}}


def test_the_profile_credits_each_sample_with_the_delta_after_it_and_splits_idle_from_js():
    prof = {"nodes": [_node(1, "(root)", ""), _node(2, "(idle)", ""), _node(3, "paint", line=99),
                      _node(4, "drawWaves", line=199), _node(5, "(garbage collector)", "")],
            # samples 3,3,4,2,5 with the delta AFTER each: 1000, 2000, 500, 4000, (none for the last)
            "samples": [3, 3, 4, 2, 5], "timeDeltas": [7, 1000, 2000, 500, 4000]}
    out = pagecpu.profile_top(prof)
    assert out["by_kind"] == {"idle": 4.0, "program": 0.0, "gc": 0.0, "js": 3.5}
    assert out["top"] == [{"fn": "paint", "where": "index.html:100", "ms": 3.0},
                          {"fn": "drawWaves", "where": "index.html:200", "ms": 0.5}]
    assert out["total_ms"] == 7.5


def test_an_unnamed_function_reads_anonymous_and_the_top_is_capped():
    prof = {"nodes": [_node(i, "" if i == 1 else f"f{i}") for i in range(1, 6)],
            "samples": [1, 2, 3, 4, 5, 1], "timeDeltas": [0, 10, 9, 8, 7, 6]}
    top = pagecpu.profile_top(prof, n=2)["top"]
    assert [t["fn"] for t in top] == ["(anonymous)", "f2"]


def test_callbacks_per_second_busiest_first():
    assert pagecpu.per_second({"paint": 600, "tick": 10, "poll": 20}, 10.0, n=2) == [
        {"fn": "paint", "per_s": 60.0}, {"fn": "poll", "per_s": 2.0}]
    with pytest.raises(ValueError):
        pagecpu.per_second({}, 0)


# --- an isolated server of its own (--serve-isolated) and briefs flowing (--briefs-every): no browser here

def test_serve_isolated_takes_only_a_rig_port_and_no_url(capsys):
    for argv, why in ((["--serve-isolated", "8765"], "--serve-isolated takes a port"),
                      (["--serve-isolated", "8811", "--url", "http://127.0.0.1:8811/"], "--serve-isolated takes a port"),
                      (["--briefs-every", "5"], "--briefs-every needs --serve-isolated")):
        with pytest.raises(SystemExit):
            pagecpu.main(argv)
        assert why in capsys.readouterr().err, argv
    with pytest.raises(ValueError):
        pagecpu.start_isolated(8765)


def test_the_briefer_posts_a_brief_to_the_lane_every_interval():
    import http.server
    import json
    import threading
    import time
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):  # noqa: A002 (the base class's name)
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        b = pagecpu.Briefer(f"http://127.0.0.1:{srv.server_address[1]}", 0.1).start()
        time.sleep(0.55)
        res = b.stop()
    finally:
        srv.shutdown()
        srv.server_close()
    assert res["sent"] >= 3 and res["failed"] == 0 and res["sent"] == len(got)
    assert all(p == "/brief?token=probe" and body["lane"] == "worker" and body["text"] for p, body in got)


def test_a_brief_that_fails_is_counted_failed_never_sent():
    import socket
    import time
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                     # nothing listens there now
    b = pagecpu.Briefer(f"http://127.0.0.1:{port}", 0.05).start()
    time.sleep(0.3)
    res = b.stop()
    assert res["sent"] == 0 and res["failed"] >= 1


# THE ISOLATED SERVE NEVER OUTLIVES A FAILED START: a serve left running holds the rig port, so the next rig fails to
# bind or measures the wrong server. A fake process (alive until stopped) and a fake HTTP call stand in for both.
class _FakeServe:
    def __init__(self, *a, **k):
        self.returncode = None
        self.stopped = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.stopped, self.returncode = True, -15

    def kill(self):
        self.terminate()

    def wait(self, timeout=None):
        return self.returncode


def _start(opener):
    made = []

    def popen(*a, **k):
        made.append(_FakeServe())
        return made[-1]
    return made, (lambda: pagecpu.start_isolated(8811, popen=popen, opener=opener, sleep=lambda s: None))


def test_a_serve_that_never_answers_health_is_stopped_and_raises():
    def opener(url, timeout=None):
        raise OSError("refused")
    made, start = _start(opener)
    with pytest.raises(RuntimeError, match="never answered"):
        start()
    assert made and made[0].stopped


def test_a_lane_add_that_fails_stops_the_serve_and_raises():
    def opener(req, timeout=None):
        if isinstance(req, str) and req.endswith("/health"):
            return object()
        raise OSError("lane add refused")
    made, start = _start(opener)
    with pytest.raises(OSError, match="lane add refused"):
        start()
    assert made and made[0].stopped


def test_a_start_that_works_leaves_the_serve_running_for_the_run():
    made, start = _start(lambda req, timeout=None: object())
    proc, sdir, url = start()
    assert proc is made[0] and not proc.stopped and url.endswith("/?token=" + pagecpu.ISOLATED_TOKEN)
