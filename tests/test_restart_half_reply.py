"""A restart never keeps half of a reply as if it were all of it.

A restart waits for the replies being made, up to a cap. Past it, one still rendering was saved with the first piece it
had, came back on its hold as a whole clip, and he heard a sentence that broke off. Its agent's `say` had failed with
the restart, so it said the reply again as well.

Such a reply is not saved. A `say` that waits is told by its own error to say it again; a `say --now` was already
answered "queued", so its agent's next watch tells it. Drives the real `handle_say` and `_persist_held`.
"""
import asyncio
import json
import socket
import threading
from types import SimpleNamespace

import pytest

from command_bridge import cli, server
from tests.test_streamed_speech import PIECES, _Req, state  # noqa: F401


@pytest.fixture
def slow(state, monkeypatch):  # noqa: F811
    """The first piece of a reply is made at once, the rest when `rest` is set."""
    rest = threading.Event()

    def stream(text, voice=None, speed=None, pause=None):
        yield PIECES[0], 24000
        rest.wait(10)
        for p in PIECES[1:]:
            yield p, 24000

    monkeypatch.setattr(server.tts, "synthesize_stream", stream)
    return SimpleNamespace(state=state, rest=rest)


async def until(what, why):
    for _ in range(1000):
        if what():
            return
        await asyncio.sleep(0.005)       # real time: it renders on another thread
    raise AssertionError(f"precondition: {why}")


def request(st, text, now=False):
    return asyncio.create_task(server.handle_say(_Req(st, {"text": text, "lane": "magnus", "async": now})))


def after_the_restart(st):
    server._persist_held(st)
    fresh = server.TunnelState("t", token=None)
    server._restore_held(fresh)
    return fresh


def held(st):
    return [(c["header"]["text"], c["pcm"]) for clips in st.lane_held.values() for c in clips]


def told(st):
    return [(p["text"], p["cut"]) for p in st.lane_played.get("magnus", [])]


def pieces(st):
    return [p for kind, p in st.sock.frames if kind == "bytes"]


async def finish(slow, *tasks):
    slow.rest.set()
    await asyncio.gather(*tasks)
    await until(lambda: not slow.state.synth_inflight, "every reply was made")


@pytest.mark.parametrize("now, news", [(False, []), (True, [("Half made.", "restart")])])
def test_a_reply_still_being_made_is_not_kept(slow, now, news):
    async def drive():
        task = request(slow.state, "Half made.", now)
        await until(lambda: pieces(slow.state), "its first piece went out")
        fresh = after_the_restart(slow.state)
        assert held(fresh) == [] and told(fresh) == news
        await finish(slow, task)

    asyncio.run(drive())


@pytest.mark.parametrize("now, news", [(False, []), (True, [("Next in line.", "restart")])])
def test_nor_one_whose_first_piece_waits_for_the_clip_ahead(slow, now, news):
    async def drive():
        await slow.state._clip_lock.acquire()
        task = request(slow.state, "Next in line.", now)
        await until(lambda: slow.state.lane_inflight.get("magnus"), "it waits for the lock")
        fresh = after_the_restart(slow.state)
        assert held(fresh) == [] and told(fresh) == news
        slow.state._clip_lock.release()
        await finish(slow, task)

    asyncio.run(drive())


def test_nor_one_the_lost_connection_left_awaiting_its_receipt(slow):
    async def drive():
        task = request(slow.state, "Half made.")
        await until(lambda: pieces(slow.state), "its first piece went out")
        await server._drop_client(slow.state, slow.state.sock)
        assert slow.state.barged_inflight or slow.state.lane_held, "precondition: it left the air"
        assert held(after_the_restart(slow.state)) == []
        await finish(slow, task)

    asyncio.run(drive())


@pytest.mark.parametrize("now, kept", [(False, []), (True, [("All of it.", b"".join(PIECES))])])
def test_a_whole_clip_not_sent_yet_is_kept_only_if_nobody_says_it_again(slow, now, kept):
    """A page that takes no stream gets one whole clip. The waiting `say` fails and is said again: kept too, he would
    hear it twice."""
    async def drive():
        slow.state.stream_clients.clear()
        slow.rest.set()
        await slow.state._clip_lock.acquire()
        task = request(slow.state, "All of it.", now)
        await until(lambda: slow.state.lane_inflight.get("magnus"), "it waits for the lock")
        fresh = after_the_restart(slow.state)
        assert held(fresh) == kept and told(fresh) == []
        slow.state._clip_lock.release()
        await finish(slow, task)

    asyncio.run(drive())


@pytest.mark.parametrize("now", [False, True])
def test_a_reply_made_whole_is_kept_and_its_agent_told_nothing(slow, now):
    async def drive():
        await finish(slow, request(slow.state, "All of it.", now))
        fresh = after_the_restart(slow.state)
        assert held(fresh) == [("All of it.", b"".join(PIECES))] and told(fresh) == []
        assert not slow.state.half_made and not slow.state.saying_now

    asyncio.run(drive())


@pytest.mark.parametrize("streams", [True, False])
@pytest.mark.parametrize("now", [False, True])
def test_a_reply_is_kept_from_the_moment_it_is_whole_and_out(slow, monkeypatch, now, streams):
    """Its `say` can go on for a while after that, waiting for the frame it showed. Heard to its end by then, there is
    nothing to keep and nothing to tell."""
    seen = []
    real = server._mark_due

    def due(st, clip):
        real(st, clip)
        fresh = after_the_restart(st)
        seen.append((held(fresh), told(fresh)))
        flying = dict(st.lane_inflight)
        st.lane_inflight.clear()                  # its receipt came
        fresh = after_the_restart(st)
        seen.append((held(fresh), told(fresh)))
        st.lane_inflight.update(flying)

    async def drive():
        monkeypatch.setattr(server, "_mark_due", due)
        if not streams:
            slow.state.stream_clients.clear()
        await finish(slow, request(slow.state, "All of it.", now))
        assert seen == [([("All of it.", b"".join(PIECES))], []), ([], [])]

    asyncio.run(drive())


def test_nor_half_of_one_already_back_on_its_hold(slow):
    async def drive():
        task = request(slow.state, "Half made.")
        await until(lambda: pieces(slow.state), "its first piece went out")
        [half] = slow.state.lane_inflight.pop("magnus")
        slow.state.lane_held["magnus"] = [half]
        assert held(after_the_restart(slow.state)) == []
        await finish(slow, task)

    asyncio.run(drive())


def test_a_now_reply_he_cut_is_told_once(slow):
    """Cut by his voice while it was being made: that is the news, not the restart."""
    async def drive():
        task = request(slow.state, "Half made.", now=True)
        await until(lambda: pieces(slow.state), "its first piece went out")
        [half] = slow.state.lane_inflight.pop("magnus")
        slow.state.barged_inflight[half["header"]["id"]] = {"lane": "magnus", "clip": half, "why": "barge"}
        assert told(after_the_restart(slow.state)) == [("Half made.", "barge_in")]
        await finish(slow, task)

    asyncio.run(drive())


@pytest.mark.parametrize("code, exits, remedy", [("server_restarting", 4, "say it again"),
                                                 ("server_unreachable", 3, "the server's own")])
def test_the_waiting_say_is_told_to_say_it_again(monkeypatch, capsys, code, exits, remedy):
    monkeypatch.setattr(cli, "_request", lambda session, path, payload=None: {
        "running": False, "error": "gone", "code": code, "remedy": "the server's own"} if path == "/say" else {})
    assert cli.main(["say", "--lane", "magnus", "All of it."]) == exits
    assert remedy in json.loads(capsys.readouterr().out)["remedy"]


@pytest.mark.parametrize("meanwhile, exits", [("marked", 4), ("the next server is up", 4), ("nothing", 3), ("stopped", 3)])
def test_a_say_open_when_the_restart_comes_is_told_so(monkeypatch, tmp_path, capsys, meanwhile, exits):
    """The mark is written while the `say` waits for its answer, over a real socket that then closes without one."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    with socket.create_server(("127.0.0.1", 0)) as srv:
        port = srv.getsockname()[1]

        def write(pid):
            monkeypatch.setattr(cli.os, "getpid", lambda: pid)
            cli.write_runtime("main", "127.0.0.1", port, "tok")

        write(111)

        def dies():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    if b"/say" not in conn.recv(65536).split(b"\r\n")[0]:
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                        continue
                    if meanwhile == "marked":
                        cli.mark_restarting("main")
                    elif meanwhile == "the next server is up":
                        write(222)
                    elif meanwhile == "stopped":
                        cli._clear_runtime("main")

        threading.Thread(target=dies, daemon=True).start()
        assert cli.main(["say", "--lane", "magnus", "All of it."]) == exits
    assert ("say it again" in json.loads(capsys.readouterr().out)["remedy"]) is (exits == 4)


def test_the_watch_says_why_it_was_cut(monkeypatch):
    said = []
    monkeypatch.setattr(cli, "_emit_next", lambda result, args, *a, **kw: said.append(a[-1]))
    monkeypatch.setattr(cli, "_say_cmd", lambda args: "say")
    cli._lead_next_with_reissue({"played": [{"clip": "c1", "text": "Half made.", "cut": "restart"}]}, SimpleNamespace())
    assert "the server restarted while it was being made" in said[0]
