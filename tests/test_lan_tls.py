"""The home Wi-Fi listener speaks https with a certificate kept across restarts; the app pins it, not an address.

JJ: "never hard code an address". These are the pure halves: the kept certificate and its pin, the pin on every
pairing link and path, the laptop pair link, the refusal without `cryptography`, and doctor saying so. The listener
itself (two sites on one port, the pin a client sees) is tests/test_lan_tls_listener.py.
"""
import argparse
import hashlib
import json
import os
import ssl

import pytest

from command_bridge import cli, lan_tls, pairing, paths

PIN = "ab" * 32


def test_the_certificate_is_made_once_and_kept(tmp_path):
    first = lan_tls.ensure(str(tmp_path))
    assert os.path.isfile(first["cert"]) and os.path.isfile(first["key"])
    # A restart reads the same files: the same pin, so a paired app keeps working.
    again = lan_tls.ensure(str(tmp_path))
    assert again["pin"] == first["pin"]
    with open(first["cert"], "rb") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read().decode("ascii"))
    assert first["pin"] == hashlib.sha256(der).hexdigest() and len(first["pin"]) == 64


def test_a_new_certificate_has_a_new_pin(tmp_path):
    a = lan_tls.ensure(str(tmp_path / "a"))
    b = lan_tls.ensure(str(tmp_path / "b"))
    assert a["pin"] != b["pin"]


def test_the_certificate_names_no_address(tmp_path):
    # The pin is its identity; an address in it would go stale at the next DHCP move.
    from cryptography import x509
    with open(lan_tls.ensure(str(tmp_path))["cert"], "rb") as f:
        cert = x509.load_pem_x509_certificate(f.read())
    with pytest.raises(x509.ExtensionNotFound):
        cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert "192.168" not in cert.subject.rfc4514_string()


def test_the_private_key_is_outside_git():
    # The real place (sessions/lan-tls/ under the checkout), asked of git itself.
    import subprocess
    root = os.path.dirname(os.path.dirname(os.path.abspath(lan_tls.__file__)))
    key = os.path.join("sessions", "lan-tls", lan_tls.KEY_NAME)
    r = subprocess.run(["git", "-C", root, "check-ignore", "-q", key], capture_output=True)
    if r.returncode == 128:
        pytest.skip("not a git checkout")
    assert r.returncode == 0, f"{key} is not ignored by git"


def test_the_private_key_is_readable_by_this_user_only(tmp_path):
    key = lan_tls.ensure(str(tmp_path))["key"]
    if os.name != "nt":
        assert os.stat(key).st_mode & 0o077 == 0
        return
    import getpass
    import subprocess
    # icacls prints "<path> <entry>" then one entry per line, then a "Successfully processed" line.
    out = subprocess.run(["icacls", key], capture_output=True, text=True).stdout
    lines = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith("Successfully")]
    entries = [lines[0][len(key):].strip() if lines[0].startswith(key) else lines[0].strip()]
    entries += [ln.strip() for ln in lines[1:]]
    assert len(entries) == 1 and getpass.getuser().lower() in entries[0].lower() and "(F)" in entries[0], out


@pytest.mark.parametrize("fails_at", [None, 0, 1])
def test_on_windows_the_file_is_reset_before_inheritance_is_taken_out(monkeypatch, fails_at):
    """Else entries a folder gave it unmarked stay. Either step failing means the key is not protected."""
    import subprocess
    ran = []

    def icacls(cmd, **_k):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 5 if len(ran) - 1 == fails_at else 0)
    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", icacls)
        m.setattr(lan_tls.os, "name", "nt")
        took = lan_tls.owner_only("the.pem")
    assert took is (fails_at is None)
    assert ran[0] == ["icacls", "the.pem", "/reset"]
    if fails_at != 0:
        assert ran[1][:4] == ["icacls", "the.pem", "/inheritance:r", "/grant:r"] and ran[1][4].endswith(":F")


def test_a_key_that_cannot_be_protected_is_never_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(lan_tls, "owner_only", lambda path: False)
    with pytest.raises(lan_tls.KeyUnprotected):
        lan_tls.ensure(str(tmp_path))
    assert not os.listdir(tmp_path), "neither the key nor a certificate without it is left behind"


def test_serve_lan_refuses_when_the_key_cannot_be_protected(serve_here, monkeypatch, capsys):
    monkeypatch.setattr(lan_tls, "owner_only", lambda path: False)
    with pytest.raises(SystemExit):
        cli.cmd_serve(_serve_args())
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["code"] == "lan_tls_key_unprotected" and serve_here == []


def test_the_server_context_loads_the_kept_pair(tmp_path):
    ctx = lan_tls.server_context(lan_tls.ensure(str(tmp_path)))
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_a_home_address_is_never_put_in_a_link_without_its_pin():
    with_pin = pairing.pair_links(None, "c", "https://192.168.1.43:8765", PIN)["link"]
    assert with_pin == f"commandbridge://pair?lan=https%3A%2F%2F192.168.1.43%3A8765&pin={PIN}&code=c"
    without = pairing.pair_links("https://a.app", "c", "https://192.168.1.43:8765", None)["link"]
    assert "lan=" not in without and without == "commandbridge://pair?base=https%3A%2F%2Fa.app&code=c"


def test_the_servers_home_path_carries_its_pin_and_only_it():
    got = paths.ordered("https://192.168.1.43:8765", [("tailscale", "https://pc.tail1.ts.net")], PIN)
    assert got == [{"kind": "lan", "url": "https://192.168.1.43:8765", "pin": PIN},
                   {"kind": "tailscale", "url": "https://pc.tail1.ts.net"}]
    assert paths.ordered(None, [("ngrok", "https://a.ngrok-free.app")], PIN) == [
        {"kind": "ngrok", "url": "https://a.ngrok-free.app"}]


def _serve_args(**kw):
    base = {"session": "t", "host": "127.0.0.1", "port": 8799, "token": "tok", "lan": True, "wake": None,
            "no_wake_gate": False}
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def serve_here(monkeypatch, tmp_path):
    """`cmd_serve` up to `server.run`, with no engine loaded and the Wi-Fi found at a made-up home address."""
    from command_bridge import config, lan, server, voiceprint
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "kokoro_cannot_start", lambda: None)
    monkeypatch.setattr(config, "asr_cannot_start", lambda: None)
    monkeypatch.setattr(config, "asr_engine", lambda: "parakeet")
    monkeypatch.setattr(voiceprint, "cannot_start", lambda: None)
    monkeypatch.setattr(lan, "detect", lambda: {"ip": "192.168.1.43", "prefix": 24,
                                                "subnet": "192.168.1.0/24", "alias": "Wi-Fi"})
    started: list = []
    monkeypatch.setattr(server, "run", lambda **k: started.append(k))
    return started


def test_serve_lan_without_cryptography_refuses_never_plain_http(serve_here, monkeypatch, capsys):
    monkeypatch.setattr(lan_tls, "available", lambda: False)
    with pytest.raises(SystemExit):
        cli.cmd_serve(_serve_args())
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["code"] == "no_lan_tls" and "command-bridge[lan]" in out["remedy"]
    assert serve_here == []


def test_a_kept_lan_without_cryptography_serves_on_the_tunnel_and_keeps_the_flag(serve_here, monkeypatch, capsys):
    # A bare restart after a --lan server, on an install missing cryptography: not a refusal (that would leave him
    # with no server), not plain http either: the tunnel only, said, and --lan still recorded for the next one.
    cli.cmd_serve(_serve_args())
    monkeypatch.setattr(lan_tls, "available", lambda: False)
    cli.cmd_serve(_serve_args(lan=False, no_lan=False))
    assert serve_here[-1]["lan"] is None and serve_here[-1]["serve_flags"] == ["--lan"]
    assert "serving on the tunnel only" in capsys.readouterr().out


def test_serve_lan_hands_the_server_https_and_the_pin(serve_here):
    started = serve_here
    cli.cmd_serve(_serve_args())
    got = started[0]["lan"]
    assert got["url"] == "https://192.168.1.43:8799"
    assert got["pin"] == lan_tls.ensure(cli.lan_tls_dir())["pin"]
    rt = json.loads(open(cli.runtime_path("t"), encoding="utf-8").read())
    assert rt["lan"]["pin"] == got["pin"]


def test_doctor_fails_the_lan_check_when_a_lan_server_lacks_cryptography(monkeypatch):
    monkeypatch.setattr(lan_tls, "available", lambda: False)
    on_lan = cli._lan_tls_check({"lan": {"url": "https://192.168.1.43:8765"}})
    assert on_lan["ok"] is False and "command-bridge[lan]" in on_lan["remedy"]
    off_lan = cli._lan_tls_check({"host": "127.0.0.1"})
    assert off_lan["ok"] is True and off_lan["status"] == "degraded"


def test_doctor_is_quiet_when_cryptography_is_there(monkeypatch):
    monkeypatch.setattr(lan_tls, "available", lambda: True)
    assert cli._lan_tls_check({"lan": {"url": "https://192.168.1.43:8765"}})["ok"] is True
