"""status.phone.ready reads a live check of the front that the SERVER runs, and says which way a phone can reach CB now.

mizar, 2026-11-14 19:14 (vela): `phone.ready` said true, "reachable from the public internet", while Tailscale was down.
The asserted COMMAND_BRIDGE_PUBLIC_URL was taken at its word. mizar on the first fix (c719940, vela 19:30): the CLI
checked it, but every `command-bridge status` is a new process, so its 30 s cache never carried and a timing-out front
cost every agent's status ~3.5 s. Now the long-lived server checks the front on a timer, failures included, and `status`
reads that result from the snapshot (`front_check`); the CLI never touches the network for it. Absent, stale, or about
another URL, the answer is `ready: null`, `reach: unknown`: not known, never a guess. No network here: stand-ins only.
"""
import asyncio
import json
import time

import pytest

from command_bridge import cli, server

TS = "https://box.tail1234.ts.net"
REAL_CHECK = cli._front_check          # taken at import, before conftest's autouse stand-in replaces it


@pytest.fixture
def asserted(monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", TS)


def _seen(ok: bool, url: str = TS, ago: float = 5.0) -> dict:
    return {"url": url, "ok": ok, "at": time.time() - ago}


# ---- the CLI's side: it reads the server's result, never checks itself


@pytest.fixture
def no_checks_here(monkeypatch):
    monkeypatch.setattr(cli, "_front_check", lambda url: pytest.fail("the CLI ran the front check itself"))


def test_a_front_the_server_saw_answer_is_ready_and_public(asserted, no_checks_here):
    v = cli._phone_reachability("127.0.0.1", 8765, front_check={**_seen(True), "audience": "public"})
    assert v["ready"] is True and v["reach"] == "public" and v["url"] == TS and "answered" in v["why"]


def test_a_front_the_server_saw_fail_is_not_ready(asserted, no_checks_here):
    v = cli._phone_reachability("127.0.0.1", 8765, front_check=_seen(False))
    assert v["ready"] is False and v["reach"] == "none"
    assert TS in v["why"] and "did not answer" in v["why"] and v["remedy"]


def test_with_the_home_wifi_path_up_a_dead_front_still_leaves_the_app_a_way(asserted, no_checks_here):
    v = cli._phone_reachability("127.0.0.1", 8765, lan=True, front_check=_seen(False))
    assert v["ready"] is False and v["reach"] == "lan"


@pytest.mark.parametrize("seen", [None, _seen(True, ago=10_000), _seen(True, url="https://old.ts.net")],
                         ids=["not-checked-yet", "stale", "another-url"])
def test_no_fresh_result_for_this_url_is_unknown_never_a_guess(asserted, no_checks_here, seen):
    v = cli._phone_reachability("127.0.0.1", 8765, front_check=seen)
    assert v["ready"] is None and v["reach"] == "unknown" and "not" in v["why"]


def test_a_detected_ngrok_front_is_public_with_no_server_result_needed(monkeypatch, no_checks_here):
    monkeypatch.setattr(cli, "_ngrok_fronts", lambda p: {"via": "ngrok", "public_url": "https://x.ngrok-free.app",
                                                         "detected": True, "how": "test"})
    v = cli._phone_reachability("127.0.0.1", 8765)
    assert v["ready"] is True and v["reach"] == "public"


def test_nothing_fronting_a_loopback_bind_is_reach_none_or_lan(no_checks_here):
    assert cli._phone_reachability("127.0.0.1", 8765)["reach"] == "none"
    assert cli._phone_reachability("127.0.0.1", 8765, lan=True)["reach"] == "lan"


def test_the_lean_status_reads_the_servers_result(asserted, no_checks_here, monkeypatch, capsys, tmp_sessions):
    cli.write_runtime("main", "127.0.0.1", 59998, "tok")
    monkeypatch.setattr(cli, "_request", lambda *a, **k: {"session": "main", "front_check": _seen(False)})
    cli.main(["status"])
    phone = json.loads(capsys.readouterr().out)["phone"]
    assert phone == {"ready": False, "reach": "none", "reachable_from": phone["reachable_from"]}


# ---- the probe itself


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_the_probe_sends_no_query_or_fragment_and_reads_a_5xx_as_down(monkeypatch):
    import urllib.error
    asked = []

    def opener(status):
        def urlopen(req, timeout=None):
            asked.append(req.full_url)
            if status >= 400:
                raise urllib.error.HTTPError(req.full_url, status, "x", None, None)  # type: ignore[arg-type]
            return _Resp(status)
        return urlopen
    url = "https://box.tail1234.ts.net/?token=SECRET#frag"
    for status, up in ((200, True), (403, True), (404, True), (500, False), (502, False)):
        monkeypatch.setattr(cli.urllib.request, "urlopen", opener(status))
        assert REAL_CHECK(url) is up, status
    assert set(asked) == {"https://box.tail1234.ts.net/health"}      # the token never leaves for the front


def test_a_tailnet_front_this_machine_cannot_resolve_is_up_when_tailscale_reaches_it(monkeypatch):
    # With Tailscale DNS off the system resolver doesn't know the ts.net name, while a phone does: the front is up.
    import urllib.error

    def no_dns(req, timeout=None):
        raise urllib.error.URLError("getaddrinfo failed")
    monkeypatch.setattr(cli.urllib.request, "urlopen", no_dns)
    asked = []
    monkeypatch.setattr(cli, "_tailscale_ips", lambda host: ["192.0.2.9"] if host == "box.tail1234.ts.net" else [])
    monkeypatch.setattr(cli, "_pinned_health", lambda host, ip, port: asked.append((host, ip, port)) or True)
    assert REAL_CHECK(TS + "/?token=SECRET") is True
    assert asked == [("box.tail1234.ts.net", "192.0.2.9", 443)]     # the real name as SNI, the tailnet IP dialled
    # Tailscale reaching nothing, or not asked (None), leaves it to the system resolver: still down here
    monkeypatch.setattr(cli, "_pinned_health", lambda host, ip, port: False)
    assert REAL_CHECK(TS) is False
    monkeypatch.setattr(cli, "_tailscale_ips", lambda host: None)
    assert REAL_CHECK(TS) is False
    # A front that is not on the tailnet never asks Tailscale
    monkeypatch.setattr(cli, "_tailscale_ips", lambda host: pytest.fail("asked Tailscale about a non-tailnet name"))
    assert REAL_CHECK("https://x.ngrok-free.app") is False


# ---- the server's side: a timer, failures cached too


def test_the_server_checks_on_its_timer_and_caches_the_failure(asserted, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_front_check", lambda url: calls.append(url) or False)
    server.FRONT_CHECK.clear()

    async def two_rounds():
        task = asyncio.create_task(server._front_loop(0.01))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    asyncio.run(two_rounds())
    assert calls and set(calls) == {TS}
    assert server.FRONT_CHECK["url"] == TS and server.FRONT_CHECK["ok"] is False
    assert time.time() - server.FRONT_CHECK["at"] < 5


def test_the_snapshot_carries_the_servers_result(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    server.FRONT_CHECK.clear()
    server.FRONT_CHECK.update(_seen(False))
    assert server.TunnelState("dev", "tok", True).snapshot()["front_check"]["ok"] is False
    server.FRONT_CHECK.clear()
    assert server.TunnelState("dev", "tok", True).snapshot().get("front_check") is None


def test_a_slow_front_never_stalls_the_server(asserted, monkeypatch):
    """mizar on 2c2808b (vela 19:37): the check is a blocking HTTP call of up to FRONT_CHECK_TIMEOUT_S. Run on the
    event loop, it would freeze every request and socket while a dead front times out. A heartbeat on the same
    loop has to keep ticking through a slow check."""
    monkeypatch.setattr(cli, "_front_check", lambda url: time.sleep(0.6) or True)
    server.FRONT_CHECK.clear()

    async def go():
        beats = 0
        task = asyncio.create_task(server._front_loop(60))
        t0 = time.monotonic()
        while time.monotonic() - t0 < 0.5:          # inside the 0.6 s check
            await asyncio.sleep(0.02)
            beats += 1
        await asyncio.sleep(0.3)                    # let the check land
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return beats
    beats = asyncio.run(go())
    assert beats >= 10, f"the loop stalled during the check ({beats} heartbeats in 0.5 s)"
    assert server.FRONT_CHECK.get("ok") is True


def test_a_url_unset_between_ticks_clears_the_result(monkeypatch, tmp_path):
    """mizar (vela 19:37): a front unset since the last check must not keep reading as checked."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", TS)
    monkeypatch.setattr(cli, "_front_check", lambda url: True)
    server.FRONT_CHECK.clear()

    async def go():
        task = asyncio.create_task(server._front_loop(0.05))
        await asyncio.sleep(0.02)
        first = dict(server.FRONT_CHECK)
        monkeypatch.delenv("COMMAND_BRIDGE_PUBLIC_URL")
        await asyncio.sleep(0.1)                    # at least one more tick
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return first
    first = asyncio.run(go())
    assert first.get("url") == TS
    assert server.TunnelState("dev", "tok", True).snapshot()["front_check"] is None


def test_with_no_url_set_the_server_checks_nothing(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_PUBLIC_URL", raising=False)
    monkeypatch.setattr(cli, "_front_check", lambda url: pytest.fail("checked with nothing to check"))
    server.FRONT_CHECK.clear()

    async def a_round():
        task = asyncio.create_task(server._front_loop(0.01))
        await asyncio.sleep(0.03)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    asyncio.run(a_round())
    assert not server.FRONT_CHECK
