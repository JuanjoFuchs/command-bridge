"""`doctor` checks an asserted front LIVE, and says down when it is down.

mizar, 2026-11-15 11:31: doctor's exposure check reported the Tailscale front "via asserted" from config, so it showed
the front as up while the Tailscale backend was NoState and the ts.net name did not resolve. vela, 11:31: "Proper fix:
doctor probes the front live (DNS plus the /health reply), says down when it's down, and gives a remedy (log in from
the Tailscale tray)." `status` reads the server's 30 s check instead (test_phone_live_front.py); `doctor` is one
process run by hand, so it can afford one probe of its own, and it must not trust a cached answer from a server that
may be the thing that is broken.

Calls `_exposure_check` directly: no doctor run, no model, no network (both probes stood in for).
"""
import pytest

from command_bridge import cli, paths

TS = "https://box.tail1234.ts.net"
REAL_RESOLVES = cli._front_resolves
REAL_TAILSCALE_IPS = cli._tailscale_ips
"""Captured at import, before conftest's `no_live_tunnel` stubs it (as test_phone_reachability's REAL_NGROK_FRONTS)."""


@pytest.fixture
def asserted(monkeypatch, tmp_sessions):
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", TS)
    monkeypatch.setenv("COMMAND_BRIDGE_TOKEN", "chosen")
    cli.write_runtime("main", "127.0.0.1", 8765, "chosen")
    monkeypatch.setattr(cli, "_live_server_on", lambda c: c[0])
    monkeypatch.setattr(paths, "front_audience", lambda url, port: "public")      # (who it lets in: test_reach_audience)


def _probes(monkeypatch, *, resolves, answers):
    calls = []
    monkeypatch.setattr(cli, "_front_resolves", lambda url: calls.append(("dns", url)) or resolves)
    monkeypatch.setattr(cli, "_front_check", lambda url: calls.append(("health", url)) or answers)
    return calls


def _lines():
    checks = {c["name"]: c for c in cli._exposure_checks()}
    return checks["exposure"], checks.get("public_front")


def test_a_front_whose_name_does_not_resolve_is_down_not_public(asserted, monkeypatch):
    """The 11:31 case: Tailscale logged out, the ts.net name gone."""
    calls = _probes(monkeypatch, resolves=False, answers=False)
    exposure, front = _lines()
    assert front is not None and front["status"] == "degraded", "a dead front is something to fix, not information"
    assert "DOWN" in front["detail"] and "does not resolve" in front["detail"]
    assert "box.tail1234.ts.net" in front["detail"] and "8765" in front["detail"]
    assert "Tailscale" in front["remedy"] and "tray" in front["remedy"]
    assert not exposure["detail"].startswith(cli.PUBLIC_EXPOSURE_PREFIX), "nothing is publicly reachable through it"
    assert ("health", TS) not in calls, "a name that does not resolve is not then fetched"


def test_a_front_that_resolves_but_does_not_answer_is_down(asserted, monkeypatch):
    _probes(monkeypatch, resolves=True, answers=False)
    exposure, front = _lines()
    assert front is not None and front["status"] == "degraded"
    assert "DOWN" in front["detail"] and "/health" in front["detail"]
    assert not exposure["detail"].startswith(cli.PUBLIC_EXPOSURE_PREFIX)


def test_a_front_that_answers_is_reported_as_live_exposure(asserted, monkeypatch):
    _probes(monkeypatch, resolves=True, answers=True)
    exposure, front = _lines()
    assert exposure["detail"].startswith(cli.PUBLIC_EXPOSURE_PREFIX)
    assert "answered /health" in exposure["detail"], "say how it was checked, not 'asserted'"
    assert exposure["status"] == "info"
    assert front is not None and front["status"] == "info"


def test_a_dead_asserted_front_does_not_hide_a_live_ngrok_microphone(asserted, monkeypatch):
    """mizar on 02ca8cc: with ngrok live and Tailscale down, the early return hid a public microphone behind
    'front DOWN'. The setting outranks ngrok in _public_front, so the dead front must hand the port back to ngrok."""
    monkeypatch.delenv("COMMAND_BRIDGE_TOKEN")          # and the unchosen-token verdict must still run
    monkeypatch.setattr(cli, "_ngrok_fronts", lambda p: {"via": "ngrok", "public_url": "https://x.ngrok-free.app",
                                                         "detected": True, "how": "test"} if int(p) == 8765 else None)
    _probes(monkeypatch, resolves=False, answers=False)
    exposure, front = _lines()
    assert exposure["detail"].startswith(cli.PUBLIC_EXPOSURE_PREFIX), "the live ngrok microphone is still reported"
    assert "ngrok-free.app" in exposure["detail"] and "ts.net" not in exposure["detail"]
    assert exposure["status"] == "degraded" and "GENERATED" in exposure["detail"], "the token verdict still runs"
    assert front is not None and "DOWN" in front["detail"]


def test_a_non_tailscale_front_down_gets_a_remedy_that_fits_it(monkeypatch, tmp_sessions):
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", "https://cb.example.com")
    cli.write_runtime("main", "127.0.0.1", 8765, "t")
    monkeypatch.setattr(cli, "_live_server_on", lambda c: c[0])
    _probes(monkeypatch, resolves=True, answers=False)
    _, front = _lines()
    assert front is not None and front["status"] == "degraded"
    assert "tray" not in front["remedy"], "the Tailscale step is for a Tailscale name only"
    assert "COMMAND_BRIDGE_PUBLIC_URL" in front["remedy"]


def test_no_asserted_front_adds_no_line(monkeypatch, tmp_sessions):
    cli.write_runtime("main", "127.0.0.1", 8765, "t")
    calls = _probes(monkeypatch, resolves=False, answers=False)
    assert [c["name"] for c in cli._exposure_checks()] == ["exposure"]
    assert calls == []


def test_a_detected_ngrok_front_needs_no_probe(monkeypatch, tmp_sessions):
    """ngrok's own API said the tunnel is up; that is already a live answer."""
    cli.write_runtime("main", "127.0.0.1", 8765, "t")
    monkeypatch.setattr(cli, "_ngrok_fronts", lambda p: {"via": "ngrok", "public_url": "https://x.ngrok-free.app",
                                                         "detected": True, "how": "test"})
    monkeypatch.setattr(cli, "_live_server_on", lambda c: c[0])
    calls = _probes(monkeypatch, resolves=False, answers=False)
    check = cli._exposure_check()
    assert check["detail"].startswith(cli.PUBLIC_EXPOSURE_PREFIX)
    assert calls == []


def test_the_probe_sends_only_the_host_to_dns(monkeypatch):
    seen = []
    monkeypatch.setattr(cli.socket, "getaddrinfo", lambda host, port, *a, **k: seen.append((host, port)) or [1])
    assert REAL_RESOLVES(TS + "/?token=secret") is True
    assert seen == [("box.tail1234.ts.net", 443)]
    monkeypatch.setattr(cli.socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(OSError("no such name")))
    assert REAL_RESOLVES(TS) is False


def test_a_hung_lookup_does_not_hold_the_answer(monkeypatch):
    """mizar on 02ca8cc: a pool worker is joined at exit, so a hung getaddrinfo held doctor open. Now it is a daemon
    thread abandoned after the timeout."""
    import threading
    import time
    release = threading.Event()
    monkeypatch.setattr(cli, "FRONT_CHECK_TIMEOUT_S", 0.2)
    monkeypatch.setattr(cli.socket, "getaddrinfo", lambda *a, **k: release.wait(10) and [1])
    before = set(threading.enumerate())
    t0 = time.monotonic()
    try:
        assert REAL_RESOLVES(TS) is False
        assert time.monotonic() - t0 < 2, "the answer comes at the timeout, not when the lookup ends"
        left = [t for t in threading.enumerate() if t not in before and t.is_alive()]
        assert left and all(t.daemon for t in left), "the hung lookup is left on a daemon thread, never joined at exit"
    finally:
        release.set()


# --- a ts.net front: Tailscale resolves it, not the system (mizar, 2026-11-15 16:42) ----------------------------

def test_a_ts_net_front_the_system_cannot_resolve_but_tailscale_can_is_up(asserted, monkeypatch):
    """On this laptop the router doesn't know the ts.net name while Tailscale's resolver does, so the system
    resolver read a live front as DOWN: the mirror of the morning's false up."""
    pinned = []
    monkeypatch.setattr(cli, "_front_resolves", lambda url: False)          # the system resolver fails
    monkeypatch.setattr(cli, "_tailscale_ips", lambda host: ["192.0.2.7"])
    monkeypatch.setattr(cli, "_pinned_health", lambda host, ip, port: pinned.append((host, ip, port)) or True)
    exposure, front = _lines()
    assert front is not None and front["status"] == "info", "up, not a false down"
    assert exposure["detail"].startswith(cli.PUBLIC_EXPOSURE_PREFIX)
    assert pinned == [("box.tail1234.ts.net", "192.0.2.7", 443)], "probed at the tailnet IP, under its real name"


def test_a_ts_net_front_tailscale_knows_but_that_does_not_answer_is_down_on_health(asserted, monkeypatch):
    monkeypatch.setattr(cli, "_tailscale_ips", lambda host: ["192.0.2.7"])
    monkeypatch.setattr(cli, "_pinned_health", lambda host, ip, port: False)
    _, front = _lines()
    assert front is not None and front["status"] == "degraded" and "/health" in front["detail"]


def test_when_tailscale_cannot_be_asked_the_system_resolver_decides(asserted, monkeypatch):
    monkeypatch.setattr(cli, "_tailscale_ips", lambda host: None)
    _probes(monkeypatch, resolves=False, answers=False)
    _, front = _lines()
    assert front is not None and "does not resolve" in front["detail"]


def test_another_front_never_asks_tailscale(monkeypatch, tmp_sessions):
    monkeypatch.setenv("COMMAND_BRIDGE_PUBLIC_URL", "https://cb.example.com")
    cli.write_runtime("main", "127.0.0.1", 8765, "t")
    monkeypatch.setattr(cli, "_live_server_on", lambda c: c[0])
    asked = []
    monkeypatch.setattr(cli, "_tailscale_ips", lambda host: asked.append(host) or ["192.0.2.44"])
    _probes(monkeypatch, resolves=True, answers=True)
    cli._exposure_checks()
    assert asked == []


def test_tailscale_status_is_read_for_self_and_peers(monkeypatch):
    import json as _json
    import shutil as _shutil
    import subprocess as _sp
    status = {"Self": {"DNSName": "box.tail1234.ts.net.", "TailscaleIPs": ["192.0.2.7", "fd7a::7"]},
              "Peer": {"k": {"DNSName": "phone.tail1234.ts.net.", "TailscaleIPs": ["192.0.2.9"]}}}
    monkeypatch.setattr(_shutil, "which", lambda name: "tailscale")
    monkeypatch.setattr(_sp, "run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": _json.dumps(status)})())
    assert REAL_TAILSCALE_IPS("box.tail1234.ts.net") == ["192.0.2.7", "fd7a::7"]
    assert REAL_TAILSCALE_IPS("PHONE.tail1234.ts.net") == ["192.0.2.9"]
    assert REAL_TAILSCALE_IPS("other.tail1234.ts.net") == []
    monkeypatch.setattr(_shutil, "which", lambda name: None)
    assert REAL_TAILSCALE_IPS("box.tail1234.ts.net") is None
