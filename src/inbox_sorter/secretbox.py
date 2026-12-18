"""Encrypt account passwords at rest, using only the standard library.

A stream cipher from HMAC-SHA256 in counter mode, with a random nonce, and
encrypt-then-MAC with a separate HMAC key. The key lives in the data folder
(secret.key), so a copy of the database alone doesn't reveal the passwords.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from pathlib import Path

VERSION = b"\x01"


class SecretError(Exception):
    pass


def load_key(data_dir: Path) -> bytes:
    path = Path(data_dir) / "secret.key"
    try:
        key = path.read_bytes()
        if len(key) >= 32:
            return key[:32]
    except OSError:
        pass
    key = secrets.token_bytes(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(key)
    path.chmod(0o600)
    return key


def _keys(key: bytes) -> tuple[bytes, bytes]:
    return (hmac.new(key, b"encrypt", hashlib.sha256).digest(), hmac.new(key, b"authenticate", hashlib.sha256).digest())


def _stream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def encrypt(key: bytes, plaintext: str) -> str:
    enc, mac = _keys(key)
    nonce = secrets.token_bytes(16)
    data = plaintext.encode()
    body = bytes(a ^ b for a, b in zip(data, _stream(enc, nonce, len(data))))
    tag = hmac.new(mac, VERSION + nonce + body, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(VERSION + nonce + body + tag).decode()


def decrypt(key: bytes, token: str) -> str:
    enc, mac = _keys(key)
    try:
        raw = base64.urlsafe_b64decode(token.encode())
    except ValueError as exc:
        raise SecretError("not an encrypted value") from exc
    if len(raw) < 1 + 16 + 32 or raw[:1] != VERSION:
        raise SecretError("not an encrypted value")
    nonce, body, tag = raw[1:17], raw[17:-32], raw[-32:]
    if not hmac.compare_digest(tag, hmac.new(mac, raw[:-32], hashlib.sha256).digest()):
        raise SecretError("wrong key or damaged value")
    return bytes(a ^ b for a, b in zip(body, _stream(enc, nonce, len(body)))).decode()
