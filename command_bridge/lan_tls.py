"""The home Wi-Fi listener speaks https with a certificate this server makes once and keeps.

The phone app reaches the PC on the home Wi-Fi at whatever address DHCP gave it, with no address built into the
app (JJ: "never hard code an address"). So the app trusts this server's OWN certificate, by the SHA-256 of that certificate,
learned once at pairing (the pin), and sends its device key to no other.

The certificate names no address on purpose: the pin is its identity, and an address would go stale. It is made on the
first `serve --lan` and kept beside the sessions, so the pin survives every restart; deleting the two files makes a new
one, and then the app must be paired again.

`cryptography` makes the certificate (the `lan` extra). Without it `serve --lan` refuses, never falls back to plain
http, and `doctor` names the missing package.
"""
from __future__ import annotations

import datetime
import hashlib
import os
import ssl
from typing import Any

CERT_NAME = "lan-cert.pem"
KEY_NAME = "lan-key.pem"
VALID_DAYS = 3650
"""Ten years: an expiry would lock the app out the same way an address change did, and the pin, not the date, is
what the app checks."""


class KeyUnprotected(RuntimeError):
    """The private key could not be made readable by this user alone (`owner_only` failed)."""


def available() -> bool:
    """Can this install make the certificate? `doctor` and `serve --lan` ask before anything is bound."""
    import importlib.util
    try:
        return importlib.util.find_spec("cryptography.x509") is not None
    except ImportError:
        return False


def paths(folder: str) -> tuple[str, str]:
    return os.path.join(folder, CERT_NAME), os.path.join(folder, KEY_NAME)


def fingerprint(cert_pem: bytes) -> str:
    """SHA-256 of the certificate's DER bytes, lowercase hex: the pin the app compares (`X509Certificate.encoded`)."""
    der = ssl.PEM_cert_to_DER_cert(cert_pem.decode("ascii"))
    return hashlib.sha256(der).hexdigest()


def owner_only(path: str) -> bool:
    """The private key readable by this user alone. POSIX: mode 0600. Windows ignores the mode bits, so the file's
    inherited ACL is replaced by one entry, full control for the current user (`icacls`). True when it took.

    `/reset` first: some folders hand their entries to a new file as its own, not marked inherited (a Windows temp
    folder, a folder Python 3.13 made with mode 0700), and `/inheritance:r` takes out only what is marked. After the
    reset all of them are."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return True
    import getpass
    import subprocess
    for change in (["/reset"], ["/inheritance:r", "/grant:r", f"{getpass.getuser()}:F"]):
        try:
            r = subprocess.run(["icacls", path, *change], capture_output=True, text=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return False
        if r.returncode != 0:
            return False
    return True


def _make(cert_path: str, key_path: str) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "command-bridge home wi-fi")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=VALID_DAYS))
            .sign(key, hashes.SHA256()))
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    # The key first, written owner-only where the platform honours it; the certificate last, so a crash between the
    # two leaves no certificate without its key.
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key_pem)
    if not owner_only(key_path):
        # A key others can read is no key: never kept, never served with. `serve --lan` refuses on this.
        os.remove(key_path)
        raise KeyUnprotected(f"could not make {key_path} readable by this user only")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))


def ensure(folder: str) -> dict[str, Any]:
    """The kept certificate, made if absent: {cert, key, pin}. Kept means the same pin after every restart."""
    os.makedirs(folder, exist_ok=True)
    cert_path, key_path = paths(folder)
    if not (os.path.isfile(cert_path) and os.path.isfile(key_path)):
        _make(cert_path, key_path)
    with open(cert_path, "rb") as f:
        pin = fingerprint(f.read())
    return {"cert": cert_path, "key": key_path, "pin": pin}


def server_context(tls: dict[str, Any]) -> ssl.SSLContext:
    """The https context for the Wi-Fi listener only; loopback and the tunnel stay as they are."""
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(tls["cert"], tls["key"])
    return ctx
