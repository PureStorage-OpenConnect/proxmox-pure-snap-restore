from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings


def _derive_key(raw: str) -> bytes:
    """Accept either a proper Fernet key or any string (derived via SHA-256)."""
    if not raw:
        raise RuntimeError("APP_ENCRYPTION_KEY is not set")
    try:
        # If already a valid urlsafe-base64 32-byte key, use as-is.
        decoded = base64.urlsafe_b64decode(raw.encode())
        if len(decoded) == 32:
            return raw.encode()
    except Exception:
        pass
    digest = hashlib.sha256(raw.encode()).digest()
    return base64.urlsafe_b64encode(digest)


def _fernet() -> Fernet:
    return Fernet(_derive_key(get_settings().encryption_key or get_settings().secret_key))


def encrypt(plaintext: str) -> str:
    if plaintext is None:
        return ""
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise RuntimeError("Failed to decrypt stored secret (wrong key?)") from e
