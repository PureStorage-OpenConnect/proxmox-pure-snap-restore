from __future__ import annotations

import datetime as _dt
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtensionOID, NameOID

from app.config import get_settings

log = logging.getLogger(__name__)


@dataclass
class TlsStatus:
    present: bool
    subject: str | None = None
    issuer: str | None = None
    not_before: str | None = None
    not_after: str | None = None
    fingerprint_sha256: str | None = None
    self_signed: bool | None = None
    san: list[str] | None = None
    error: str | None = None


def _cert_path() -> Path:
    return Path(get_settings().tls_cert_dir) / "cert.pem"


def _key_path() -> Path:
    return Path(get_settings().tls_cert_dir) / "key.pem"


def _name_to_str(name: x509.Name) -> str:
    return ", ".join(f"{a.oid._name}={a.value}" for a in name)


def _san_list(cert: x509.Certificate) -> list[str]:
    try:
        ext = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
    except x509.ExtensionNotFound:
        return []
    san = ext.value
    out: list[str] = []
    for n in san:
        if isinstance(n, x509.DNSName):
            out.append(f"DNS:{n.value}")
        elif isinstance(n, x509.IPAddress):
            out.append(f"IP:{n.value}")
    return out


def read_status() -> TlsStatus:
    cp = _cert_path()
    kp = _key_path()
    if not cp.exists() or not kp.exists():
        return TlsStatus(present=False)
    try:
        cert_pem = cp.read_bytes()
        cert = x509.load_pem_x509_certificate(cert_pem)
        fp = cert.fingerprint(hashes.SHA256()).hex(":")
        return TlsStatus(
            present=True,
            subject=_name_to_str(cert.subject),
            issuer=_name_to_str(cert.issuer),
            not_before=cert.not_valid_before_utc.isoformat(),
            not_after=cert.not_valid_after_utc.isoformat(),
            fingerprint_sha256=fp,
            self_signed=cert.subject == cert.issuer,
            san=_san_list(cert),
        )
    except Exception as e:
        return TlsStatus(present=True, error=str(e))


def validate_cert_and_key(cert_pem: bytes, key_pem: bytes) -> None:
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
    except Exception as e:
        raise ValueError(f"invalid certificate PEM: {e}") from e
    try:
        key = serialization.load_pem_private_key(key_pem, password=None)
    except Exception as e:
        raise ValueError(f"invalid private key PEM (encrypted keys not supported): {e}") from e

    cert_pub = cert.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    key_pub = key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    if cert_pub != key_pub:
        raise ValueError("certificate public key does not match the supplied private key")


def write_cert_and_key(cert_pem: bytes, key_pem: bytes) -> None:
    validate_cert_and_key(cert_pem, key_pem)
    cdir = Path(get_settings().tls_cert_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    cp = _cert_path()
    kp = _key_path()
    cp_tmp = cp.with_suffix(".pem.tmp")
    kp_tmp = kp.with_suffix(".pem.tmp")
    cp_tmp.write_bytes(cert_pem)
    kp_tmp.write_bytes(key_pem)
    os.chmod(cp_tmp, 0o644)
    os.chmod(kp_tmp, 0o600)
    os.replace(cp_tmp, cp)
    os.replace(kp_tmp, kp)


def generate_self_signed(common_name: str = "proxmox-pure-snap-restore",
                         days: int = 825) -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = _dt.datetime.now(_dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    san = x509.SubjectAlternativeName([
        x509.DNSName(common_name),
        x509.DNSName("localhost"),
    ])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + _dt.timedelta(days=days))
        .add_extension(san, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return cert_pem, key_pem


def reload_frontend() -> None:
    """Send SIGHUP to the frontend container so nginx reloads cert + config."""
    settings = get_settings()
    sock = settings.docker_socket
    name = settings.frontend_container
    if not os.path.exists(sock):
        raise RuntimeError(f"docker socket not available at {sock}")
    transport = httpx.HTTPTransport(uds=sock)
    with httpx.Client(transport=transport, base_url="http://docker", timeout=10.0) as client:
        r = client.post(f"/v1.41/containers/{name}/kill", params={"signal": "HUP"})
        if r.status_code not in (204, 200):
            raise RuntimeError(
                f"docker kill -s HUP {name} failed: HTTP {r.status_code} {r.text.strip()}"
            )
    log.info("sent SIGHUP to %s for nginx reload", name)
