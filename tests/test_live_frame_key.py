"""A live frame's own files load on his phone over the home Wi-Fi, through a key in the frame's path.

A live frame runs in an iframe sandboxed to scripts, so its page's own requests for its sibling files (a `layout.js`, a
`chart.js`) carry no cookie. They carry a capability in the path instead: the canvas builds the frame's src as /canvas/live/<lane>/<frame>/~<key>/<page>,
where the key is an HMAC of the server token over the lane and frame, never the token itself. Relative URLs inherit the
path, so every sub-request carries it. Its rules: one frame folder only, GET only, derived and
never the token, void once the token changes, never logged, never sent on as a Referer.

In-process: fake LAN requests through the real `_lan_gate` and `_refusal_stamp`, the real live-file handler on a real
frame folder, and the real `live.frame_record`. No server is started.
"""
import asyncio
import json
import re
from typing import Any

import pytest
from aiohttp import web

from command_bridge import live, server, store
from command_bridge.canvas import aio

LAN = {"ip": "192.0.2.42", "subnet": "192.0.2.0/24", "port": 8765, "url": "http://192.0.2.42:8765"}
PHONE = "192.0.2.50"


class _Transport:
    def __init__(self, local):
        self.local = local

    def get_extra_info(self, name):
        return (self.local, 8765) if name == "sockname" else None


class _Req:
    def __init__(self, state, path, *, method="GET", local=LAN["ip"], cookies=None):
        self.app = {"state": state, "lan": LAN, "page_key": "page-key"}
        self.transport = _Transport(local)
        self.remote = PHONE
        self.path = path
        self.method = method
        self.host = f"{LAN['ip']}:8765"
        self.headers: dict[str, str] = {}
        self.query: dict[str, str] = {}
        self.cookies = cookies or {}


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    server._refusal_last.clear()
    return server.TunnelState("t", token="tok")


async def _ok(request):
    return web.Response(text="served")


def _gate(req) -> Any:
    return asyncio.run(server._lan_gate(req, _ok))


MAIN = store.resolve_session(None)


def _key(lane="magnus", frame="notes", secret="tok", session=None):
    return live.frame_key(secret, session or MAIN, lane, frame)


# --- the gate --------------------------------------------------------------------------------------------------------

def test_a_live_frames_own_script_is_refused_without_a_credential(state):
    """What the phone hit: the sibling script with no cookie and no key."""
    assert _gate(_Req(state, "/canvas/live/magnus/notes/layout.js")).status == 403


def test_the_frames_key_in_its_path_opens_its_own_files(state):
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/~{_key()}/layout.js")).status == 200
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/~{_key()}/lib/three.min.js")).status == 200


def test_the_key_opens_no_other_frame_and_no_other_lane(state):
    k = _key()
    assert _gate(_Req(state, f"/canvas/live/magnus/tasks/~{k}/index.html")).status == 403
    assert _gate(_Req(state, f"/canvas/live/vela/notes/~{k}/layout.js")).status == 403


def test_the_key_opens_nothing_but_a_get(state):
    for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD"):
        assert _gate(_Req(state, f"/canvas/live/magnus/notes/~{_key()}/layout.js", method=method)).status == 403, method


def test_the_key_opens_no_other_route(state):
    k = _key()
    for path in (f"/canvas/status/~{k}/x", f"/ui/~{k}/x", f"/canvas/live/magnus/notes/x/~{k}/layout.js",
                 f"/canvas/live/magnus/~{k}/notes/layout.js", f"/x/canvas/live/magnus/notes/~{k}/layout.js"):
        assert _gate(_Req(state, path)).status == 403, path


def test_a_wrong_key_is_refused(state):
    k = _key()
    wrong = ("0" if k[0] != "0" else "1") + k[1:]
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/~{wrong}/layout.js")).status == 403
    assert _gate(_Req(state, "/canvas/live/magnus/notes/~/layout.js")).status == 403
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/~{k[:16]}/layout.js")).status == 403


def test_a_new_token_voids_every_key(state, monkeypatch, tmp_path):
    k = _key()
    rotated = server.TunnelState("t", token="tok2")
    assert _gate(_Req(rotated, f"/canvas/live/magnus/notes/~{k}/layout.js")).status == 403
    assert _gate(_Req(rotated, f"/canvas/live/magnus/notes/~{_key(secret='tok2')}/layout.js")).status == 200


def test_the_key_is_derived_never_the_token():
    k = _key()
    assert re.fullmatch(r"[0-9a-f]{32}", k)
    assert "tok" not in k and k != _key(lane="vela") and k != _key(frame="tasks")
    assert live.frame_key(None, MAIN, "magnus", "notes") is None, "no token, no key"
    assert live.frame_key("", MAIN, "magnus", "notes") is None, "an empty token is no token"
    assert _key(lane="ab", frame="c") != _key(lane="a", frame="bc"), "the parts are length-prefixed"
    assert _key(session="workshop") != _key(), "the session is part of it"


def test_a_refused_keyed_path_is_logged_with_the_key_masked(state, tmp_path):
    k = _key()
    wrong = ("0" if k[0] != "0" else "1") + k[1:]
    _gate(_Req(state, f"/canvas/live/magnus/notes/~{wrong}/layout.js"))
    _gate(_Req(state, f"/canvas/live/magnus/tasks/~{k}/index.html"))
    text = next(tmp_path.rglob("t.timing.jsonl")).read_text(encoding="utf-8")
    stamps = [json.loads(x) for x in text.splitlines() if '"lan_refused"' in x]
    assert len(stamps) == 2
    assert k not in text and wrong not in text
    assert all("/~" in s["path"] for s in stamps), "the mask keeps the shape of the path"


# --- the frame and its files ----------------------------------------------------------------------------------------

def _folder(root):
    f = root / "ant.live"
    f.mkdir(parents=True, exist_ok=True)
    (f / live.MANIFEST).write_text(json.dumps({"page": "index.html", "actions": {}}), encoding="utf-8")
    (f / "index.html").write_text("<p>chart</p><script src='chart.js'></script>", encoding="utf-8")
    (f / "chart.js").write_text("// draws", encoding="utf-8")
    return f


def test_the_frame_record_holds_no_key_and_goes_out_keyed_per_server(tmp_path):
    """The record is the process's, shared by every server in it: it holds the plain path, and each stream keys the
    src with its own server's token and session as the frame goes out."""
    folder = _folder(tmp_path / "rigel")
    record = live.frame_record(folder, "rigel")[0]
    plain = json.loads(record["content"])["src"]
    assert plain.startswith("/canvas/live/rigel/ant/index.html?v=") and "~" not in plain
    out = {**record, "lane": "rigel"}
    src = json.loads(live.keyed_frame(out, "tok", MAIN)["content"])["src"]
    assert src == plain.replace("/ant/", f"/ant/@{MAIN}/~{live.frame_key('tok', MAIN, 'rigel', 'ant')}/", 1)
    other = json.loads(live.keyed_frame(out, "tok", "workshop")["content"])["src"]
    assert f"/@workshop/~{live.frame_key('tok', 'workshop', 'rigel', 'ant')}/" in other
    bare = json.loads(live.keyed_frame(out, None, "workshop")["content"])["src"]
    assert bare == plain.replace("/ant/", "/ant/@workshop/", 1), "with no token the session still rides in the path"
    assert live.keyed_frame({**out, "kind": "markdown"}, "tok", MAIN)["content"] == out["content"]
    twice = live.keyed_frame(live.keyed_frame(out, "tok", MAIN), "tok", MAIN)
    assert json.loads(twice["content"])["src"] == src, "a keyed src is never keyed again"


def test_every_frame_the_stream_writes_goes_through_the_key():
    """The canvas stream writes frames from its backlog, its catch-up pump and its live queue; each write keys a live
    frame. Read from the source, since driving the stream needs a server: no write sends a frame or a queued event
    without `keyed`."""
    import inspect
    src = inspect.getsource(aio.handle_events)
    assert "_live.keyed_frame(payload, secret, st.name)" in src
    assert src.count("_sse(event, keyed(event, payload))") == 2
    assert '_sse("frame", keyed("frame", {**frame, "lane": lane}))' in src
    assert "_sse(event, payload)" not in src and '_sse("frame", {**frame' not in src


def test_two_servers_in_one_process_mint_their_own_keys(monkeypatch, tmp_path):
    """No module state: each app keys with its own token, and building one never changes another's keys."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    a = server.build_app("t", token="tok-a", lan=LAN)
    b = server.build_app("t", token="tok-b", lan=LAN)

    class _R:
        def __init__(self, app):
            self.app = app
    ka, kb = aio._key_secret(_R(a)), aio._key_secret(_R(b))  # type: ignore[arg-type]
    assert (ka, kb) == ("tok-a", "tok-b")
    assert live.frame_key(ka, MAIN, "rigel", "ant") != live.frame_key(kb, MAIN, "rigel", "ant")
    assert aio._key_secret(_R(a)) == "tok-a", "building b left a's secret as it was"  # type: ignore[arg-type]


class _FileReq:
    def __init__(self, store, lane, frame, path, token="tok"):
        self.match_info = {"lane": lane, "frame": frame, "path": path}
        self._store = store

        class _State:
            pass
        st = _State()
        st.token = token  # type: ignore[attr-defined]
        self.app = {"state": st}


def _serve(tmp_path, monkeypatch, path):
    from command_bridge.canvas import folder as fs
    _folder(tmp_path / "rigel")
    store = fs.FolderStore(tmp_path)
    store.load()

    class _St:
        name = MAIN
    st = _St()
    st.store = store  # type: ignore[attr-defined]
    monkeypatch.setattr(aio, "_st", lambda request: st)
    return asyncio.run(aio.handle_live_file(_FileReq(store, "rigel", "ant", path)))  # type: ignore[arg-type]


def test_the_handler_serves_the_frames_files_under_its_key(tmp_path, monkeypatch):
    k = live.frame_key("tok", MAIN, "rigel", "ant")
    resp = _serve(tmp_path, monkeypatch, f"~{k}/chart.js")
    assert resp.status == 200 and resp.body == b"// draws"


def test_every_live_frame_response_sends_no_referrer(tmp_path, monkeypatch):
    """A frame that loads an outside URL must never carry its key out in a Referer."""
    k = live.frame_key("tok", MAIN, "rigel", "ant")
    for path in (f"~{k}/chart.js", f"~{k}/index.html", f"~{k}/nope.js", "chart.js"):
        resp = _serve(tmp_path, monkeypatch, path)
        assert resp.headers.get("Referrer-Policy") == "no-referrer", path


def test_the_handler_refuses_another_frames_key(tmp_path, monkeypatch):
    other = live.frame_key("tok", MAIN, "rigel", "bee")
    assert _serve(tmp_path, monkeypatch, f"~{other}/chart.js").status == 404
    elsewhere = live.frame_key("tok", "workshop", "rigel", "ant")
    assert _serve(tmp_path, monkeypatch, f"~{elsewhere}/chart.js").status == 404


def test_the_handler_keeps_a_keyed_path_inside_its_folder(tmp_path, monkeypatch):
    k = live.frame_key("tok", MAIN, "rigel", "ant")
    for bad in (f"~{k}/../x.html", f"~{k}/live.json", f"~{k}/", f"~{k}", f"~{k}/C:/Windows/win.ini"):
        assert _serve(tmp_path, monkeypatch, bad).status == 404, bad


def test_every_key_compare_is_constant_time():
    """A timing difference can't be seen by a behaviour test, so the source is read: each place that compares a key
    does it with hmac.compare_digest, and none with `==`."""
    import inspect
    for fn in (live.key_opens, live.route_of):
        src = inspect.getsource(fn)
        assert "hmac.compare_digest(" in src, fn.__name__
        assert not re.search(r"(want|key\[1:\]|group\([34]\))\s*[!=]=", src), fn.__name__


# --- a session other than the default (a demo day) ------------------------------------------------------------------

def test_a_frames_files_load_from_the_session_its_path_names(tmp_path, monkeypatch):
    """The page's sibling files carry no `?session=`: the session rides in the path, and the handler serves from that
    session's canvas, with or without a key."""
    from command_bridge.canvas import folder as fs
    from command_bridge.canvas import server as canvas_server
    _folder(tmp_path / "demo.canvas" / "rigel")
    demo_store = fs.FolderStore(tmp_path / "demo.canvas")
    demo_store.load()

    class _Demo:
        name = "demo"
    demo = _Demo()
    demo.store = demo_store  # type: ignore[attr-defined]

    _folder(tmp_path / "main.canvas" / "rigel")
    main_store = fs.FolderStore(tmp_path / "main.canvas")
    main_store.load()

    class _Main:
        name = MAIN
        store = main_store      # the default session has the same frame: a bad session must not fall back to it
    class _Other:                   # any other session: a canvas of its own, empty, as canvas.state makes one
        name = "other"
        store = fs.FolderStore(tmp_path / "other.canvas")

    def state(s=None):
        if s == "demo":
            return demo
        if s in (None, MAIN):
            return _Main()
        if s != store.resolve_session(s):
            raise canvas_server.InvalidSession(s)
        return _Other()
    monkeypatch.setattr(aio, "_st", lambda request: _Main())
    monkeypatch.setattr(canvas_server, "state", state)
    monkeypatch.setattr(canvas_server, "exists", lambda s: s in (None, MAIN, "demo"))   # (only these were made)
    k = live.frame_key("tok", "demo", "rigel", "ant")
    keyed = asyncio.run(aio.handle_live_file(_FileReq(None, "rigel", "ant", f"@demo/~{k}/chart.js")))  # type: ignore[arg-type]
    assert keyed.status == 200 and keyed.body == b"// draws"
    loop = asyncio.run(aio.handle_live_file(_FileReq(None, "rigel", "ant", "@demo/chart.js", token=None)))  # type: ignore[arg-type]
    assert loop.status == 200, "on a server with no token (loopback) the session alone routes it"
    wrong = live.frame_key("tok", MAIN, "rigel", "ant")
    assert asyncio.run(aio.handle_live_file(  # type: ignore[arg-type]
        _FileReq(None, "rigel", "ant", f"@demo/~{wrong}/chart.js"))).status == 404, "a main key opens nothing in demo"
    for bad in ("@/chart.js", "@Not_A_Session/chart.js", "@bad name/chart.js", "@../chart.js", "@demo", "@demo/"):
        assert asyncio.run(aio.handle_live_file(_FileReq(None, "rigel", "ant", bad))).status == 404, bad  # type: ignore[arg-type]


def test_the_gate_takes_the_session_from_the_path(state):
    k = _key(session="demo")
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/@demo/~{k}/layout.js")).status == 200
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/@{MAIN}/~{k}/layout.js")).status == 403
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/@Bad_Name/~{k}/layout.js")).status == 403
    main_key = _key()
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/@demo/~{main_key}/layout.js")).status == 403


# --- a key of another session, frame or token ------------------------------------------------------------------------------------

def test_a_key_minted_for_another_session_is_refused(state):
    k = _key(session="workshop")
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/~{k}/layout.js")).status == 403
    req = _Req(state, f"/canvas/live/magnus/notes/~{k}/layout.js")
    req.query = {"session": "workshop"}
    assert _gate(req).status == 200, "in its own session it opens"


def test_the_concatenation_collision_is_refused(state):
    k = _key(lane="ab", frame="c")
    assert _gate(_Req(state, f"/canvas/live/a/bc/~{k}/x.js")).status == 403


def test_the_key_is_never_a_token(state):
    """Neither as `?token=` nor as the page's cookie."""
    k = _key()
    req = _Req(state, "/ui")
    req.query = {"token": k}
    resp = _gate(req)
    assert resp.status == 403
    assert _gate(_Req(state, "/ui", cookies={server.PAGE_COOKIE: k})).status == 403


def test_the_raw_token_in_the_key_slot_is_refused(state):
    assert _gate(_Req(state, "/canvas/live/magnus/notes/~tok/layout.js")).status == 403
    padded = "tok".ljust(32, "0")
    assert _gate(_Req(state, f"/canvas/live/magnus/notes/~{padded}/layout.js")).status == 403


def test_a_key_of_another_shape_is_refused(state):
    k = _key()
    for shape in (k.upper(), k + "0", "~" + k, k[:31] + "g"):
        assert _gate(_Req(state, f"/canvas/live/magnus/notes/~{shape}/layout.js")).status == 403, shape


def test_a_server_with_no_token_opens_nothing_by_a_key(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    bare = server.TunnelState("t", token=None)
    assert not live.key_opens(f"/canvas/live/magnus/notes/~{_key()}/x.js", None, MAIN)
    assert not live.key_opens("/canvas/live/magnus/notes/~/x.js", "", MAIN)
    # Through the gate it is whatever the token-less gate already decides, never the key's doing.
    keyed = _gate(_Req(bare, f"/canvas/live/magnus/notes/~{_key()}/x.js")).status
    plain = _gate(_Req(bare, "/canvas/live/magnus/notes/x.js")).status
    assert keyed == plain
