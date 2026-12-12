"""PBKDF2 password hashes and HTTP Basic credential checks (stdlib only)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os

ALGORITHM = "pbkdf2_sha256"
DEFAULT_ITERATIONS = 200_000
MIN_ITERATIONS = 50_000


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, iterations: int = DEFAULT_ITERATIONS) -> str:
    if not password:
        raise ValueError("password must not be empty")
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{ALGORITHM}${iterations}${_b64(salt)}${_b64(digest)}"


def parse_password_hash(encoded: str) -> tuple[int, bytes, bytes]:
    parts = encoded.split("$")
    if len(parts) != 4 or parts[0] != ALGORITHM:
        raise ValueError(f"password_hash must look like {ALGORITHM}$<n>$<salt>$<hash>")
    try:
        iterations = int(parts[1])
        salt, digest = _unb64(parts[2]), _unb64(parts[3])
    except (ValueError, binascii.Error) as exc:
        raise ValueError("password_hash is malformed") from exc
    if iterations < MIN_ITERATIONS or len(salt) < 8 or len(digest) != 32:
        raise ValueError("password_hash is too weak or malformed")
    return iterations, salt, digest


def verify_password(password: str, encoded: str) -> bool:
    iterations, salt, digest = parse_password_hash(encoded)
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return hmac.compare_digest(candidate, digest)


class BasicAuth:
    """Check `Authorization: Basic` headers, caching only successful results."""

    def __init__(self, username: str, password_hash: str) -> None:
        parse_password_hash(password_hash)
        self.username, self.password_hash = username, password_hash
        self._accepted: set[str] = set()

    def check(self, header: str | None) -> bool:
        if not header or not header.startswith("Basic "):
            return False
        token = header[6:].strip()
        if token in self._accepted:
            return True
        try:
            decoded = base64.b64decode(token, validate=True).decode("utf-8")
        except ValueError:  # binascii.Error, UnicodeDecodeError, non-ASCII header
            return False
        username, sep, password = decoded.partition(":")
        if not sep:
            return False
        user_ok = hmac.compare_digest(username.encode(), self.username.encode())
        password_ok = verify_password(password, self.password_hash)
        if user_ok and password_ok:
            if len(self._accepted) < 64:
                self._accepted.add(token)
            return True
        return False
