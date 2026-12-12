"""OSCORE (RFC 8613) protection for the LoRa command path.

The cryptography is aiocoap's ``oscore`` module (install ``.[secure]``). Only
its message and OSCORE layers are used: no CoAP transport, socket, or asyncio
loop is created. A protected CoAP message is serialized with the RFC 7252 UDP
encoding (type NON, two-byte token) and becomes the body of a
``SECURE_REQUEST``/``SECURE_RESPONSE`` application frame.

aiocoap is imported lazily so that RTCM-only installs never need it.

Coupling to the pinned aiocoap release, covered by tests:

* ``FilesystemSecurityContext`` persists sender sequence numbers in reserved
  blocks before use and initializes an unknown replay window only from a
  request whose inner Echo option equals ``echo_recovery``. The robot sets
  ``echo_recovery`` to its current freshness challenge.
* After a failed sequence-number write the library would continue with
  unpersisted numbers. :class:`SecureContext` therefore latches every storage
  error and refuses all further protection until the process restarts.
* ``_destroy()`` is the library's only clean-shutdown path.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.lora_usb import application

ALGORITHM = "AES-CCM-16-128-128"
KDF_HASH = "sha256"
SECRET_SIZE = 32
SALT_SIZE = 8
TOKEN_SIZE = 2
BASE_SENDER_ID = b"\x01"
ROBOT_SENDER_ID = b"\x02"
ROLE_IDS = {
    "base": (BASE_SENDER_ID, ROBOT_SENDER_ID),
    "robot": (ROBOT_SENDER_ID, BASE_SENDER_ID),
}
SETTINGS_FILE = "settings.json"
SECRET_FILE = "secret.json"
SEQUENCE_FILE = "sequence.json"
PEER_SEQUENCE_FILE = "peer-sequence.json"
SETTINGS_KEYS = frozenset(
    {"sender-id_hex", "recipient-id_hex", "algorithm", "kdf-hashfun"}
)
SECRET_KEYS = frozenset({"secret_hex", "salt_hex"})


class SecureError(RuntimeError):
    """Base class; every subclass means "fail closed, no side effect"."""


class ContextUnavailable(SecureError):
    pass


class StorageFailure(ContextUnavailable):
    pass


class AuthenticationFailed(SecureError):
    pass


class ReplayRejected(SecureError):
    pass


class FreshnessUnproven(SecureError):
    """Authentic request, but the replay window cannot prove it is new."""


class CounterRollback(SecureError):
    pass


@dataclass(frozen=True)
class ProtectedRequest:
    payload: bytes
    echo: bytes | None
    request_id: Any
    sequence_number: int
    token: bytes
    message_id: int


def _aiocoap():
    try:
        from aiocoap import oscore
        from aiocoap.message import Message
        from aiocoap.numbers import CHANGED, POST
        from aiocoap.numbers.types import Type
    except ImportError as exc:
        raise ContextUnavailable(
            "commands need the optional OSCORE dependencies: pip install '.[secure]'"
        ) from exc
    return oscore, Message, POST, CHANGED, Type


def _check_private(path: Path, *, directory: bool) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise ContextUnavailable(f"{path}: {exc.strerror}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ContextUnavailable(f"{path} must not be a symlink")
    if directory and not stat.S_ISDIR(info.st_mode):
        raise ContextUnavailable(f"{path} must be a directory")
    if not directory and not stat.S_ISREG(info.st_mode):
        raise ContextUnavailable(f"{path} must be a regular file")
    if info.st_uid != os.geteuid():
        raise ContextUnavailable(f"{path} must be owned by the service user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ContextUnavailable(f"{path} must not be accessible by group or others")
    return info


def _read_json(path: Path, keys: frozenset[str]) -> dict[str, str]:
    _check_private(path, directory=False)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ContextUnavailable(f"{path} is unreadable") from exc
    if not isinstance(data, dict) or set(data) != keys:
        raise ContextUnavailable(f"{path} must contain exactly {sorted(keys)}")
    if not all(isinstance(value, str) for value in data.values()):
        raise ContextUnavailable(f"{path} values must be strings")
    return data


def _hex(data: dict[str, str], key: str, size: int, path: Path) -> bytes:
    try:
        value = bytes.fromhex(data[key])
    except ValueError as exc:
        raise ContextUnavailable(f"{path}: {key} is not hex") from exc
    if len(value) != size:
        raise ContextUnavailable(f"{path}: {key} must be {size} bytes")
    return value


def validate_context_dir(directory: str | Path, role: str) -> None:
    """Check provisioning before aiocoap sees the files; raise on any doubt."""
    if role not in ROLE_IDS:
        raise ContextUnavailable("role must be base or robot")
    path = Path(directory)
    if not path.is_absolute():
        raise ContextUnavailable("context directory must be an absolute path")
    _check_private(path, directory=True)
    settings = _read_json(path / SETTINGS_FILE, SETTINGS_KEYS)
    secret = _read_json(path / SECRET_FILE, SECRET_KEYS)
    if settings["algorithm"] != ALGORITHM or settings["kdf-hashfun"] != KDF_HASH:
        raise ContextUnavailable(f"context must use {ALGORITHM} with HKDF-SHA-256")
    sender = _hex(settings, "sender-id_hex", 1, path)
    recipient = _hex(settings, "recipient-id_hex", 1, path)
    if (sender, recipient) != ROLE_IDS[role]:
        raise ContextUnavailable(f"context sender/recipient IDs do not match {role}")
    _hex(secret, "secret_hex", SECRET_SIZE, path)
    _hex(secret, "salt_hex", SALT_SIZE, path)
    for optional in (SEQUENCE_FILE, PEER_SEQUENCE_FILE):
        if os.path.lexists(path / optional):
            _check_private(path / optional, directory=False)
    if not os.access(path, os.W_OK | os.X_OK):
        raise StorageFailure(f"{path} is not writable; sequence numbers cannot persist")


def _atomic_write(directory: Path, name: str, data: bytes) -> None:
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=f".{name}-")
    try:
        with os.fdopen(handle, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, directory / name)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class SecureContext:
    """One OSCORE security context with fail-closed persistence semantics."""

    def __init__(self, directory: str | Path, role: str) -> None:
        self.directory = Path(directory)
        self.role = role
        self.failure: str | None = None
        validate_context_dir(self.directory, role)
        (
            self._oscore,
            self._Message,
            self._POST,
            self._CHANGED,
            self._Type,
        ) = _aiocoap()
        try:
            self._context = self._oscore.FilesystemSecurityContext(str(self.directory))
        except Exception as exc:  # lock contention, permissions, bad state file
            raise ContextUnavailable(f"OSCORE context unavailable: {exc}") from exc
        if (
            self._context.alg_aead is not self._oscore.algorithms[ALGORITHM]
            or (self._context.sender_id, self._context.recipient_id) != ROLE_IDS[role]
        ):
            self.close()
            raise ContextUnavailable("loaded OSCORE context does not match the role")
        self.peer_high_water = self._load_peer_high_water()

    # -- state -------------------------------------------------------------

    @property
    def usable(self) -> bool:
        return self.failure is None and self._context is not None

    @property
    def sender_sequence_number(self) -> int:
        return self._context.sender_sequence_number

    def fail(self, reason: str) -> None:
        if self.failure is None:
            self.failure = reason

    def _require(self) -> None:
        if self._context is None:
            raise ContextUnavailable("OSCORE context closed")
        if self.failure is not None:
            raise ContextUnavailable(self.failure)

    def close(self) -> None:
        context, self._context = getattr(self, "_context", None), None
        if context is None or context.lockfile is None:
            return
        try:
            context._destroy()
        except OSError:
            lock, context.lockfile = context.lockfile, None
            lock.release()

    def set_echo_recovery(self, value: bytes) -> None:
        """Accept an unknown replay window only for this robot challenge."""
        self._require()
        self._context.echo_recovery = value

    # -- CoAP framing ------------------------------------------------------

    def _encode(self, outer, token: bytes, message_id: int) -> bytes:
        outer.mtype = self._Type.NON
        outer.mid = message_id & 0xFFFF
        outer.token = token
        raw = outer.encode()
        if len(raw) > application.MAX_BODY_SIZE:
            raise SecureError("protected message exceeds the application body")
        return raw

    def _decode(self, raw: bytes):
        if not 0 < len(raw) <= application.MAX_BODY_SIZE:
            raise AuthenticationFailed("protected message size")
        try:
            message = self._Message.decode(raw)
        except Exception as exc:  # untrusted bytes; any parser error rejects
            raise AuthenticationFailed("malformed CoAP message") from exc
        if message.mtype != self._Type.NON or len(message.token) != TOKEN_SIZE:
            raise AuthenticationFailed("unexpected CoAP header")
        return message

    def _state_identity(self) -> tuple[int, int] | None:
        try:
            state = os.stat(self.directory / SEQUENCE_FILE)
        except FileNotFoundError:
            return None
        return state.st_ino, state.st_mtime_ns

    def _guard(self, operation, *args):
        before = self._state_identity()
        try:
            result = operation(*args)
            # aiocoap fsyncs its temporary state file and renames it over
            # sequence.json, but does not fsync the directory. Without that,
            # a power loss can bring back the previous sequence block and the
            # sender would reuse AES-CCM nonces. Make the rename durable
            # before the protected message can reach the radio.
            if self._state_identity() != before:
                descriptor = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            return result
        except OSError as exc:
            self.fail(f"OSCORE state storage failed: {exc}")
            raise StorageFailure(self.failure) from exc
        except self._oscore.ContextUnavailable as exc:
            self.fail(f"OSCORE context exhausted: {exc}")
            raise ContextUnavailable(self.failure) from exc

    # -- requests ----------------------------------------------------------

    def protect_request(
        self, payload: bytes, *, echo: bytes, token: bytes, message_id: int
    ) -> tuple[bytes, Any]:
        self._require()
        if len(token) != TOKEN_SIZE:
            raise SecureError("token size")
        message = self._Message(code=self._POST, payload=payload, echo=echo)
        outer, request_id = self._guard(self._context.protect, message)
        return self._encode(outer, token, message_id), request_id

    def unprotect_request(self, raw: bytes) -> ProtectedRequest:
        self._require()
        message = self._decode(raw)
        if message.code != self._POST:
            raise AuthenticationFailed("unexpected outer code")
        oscore = self._oscore
        try:
            inner, request_id = self._guard(self._context.unprotect, message)
        except SecureError:
            raise
        except oscore.ReplayErrorWithEcho as exc:
            raise FreshnessUnproven(
                "replay window unknown and challenge absent"
            ) from exc
        except oscore.ReplayError as exc:
            raise ReplayRejected(str(exc)) from exc
        except Exception as exc:  # tag failure, wrong key, malformed OSCORE
            raise AuthenticationFailed(str(exc) or type(exc).__name__) from exc
        if inner.code != self._POST:
            raise AuthenticationFailed("unexpected inner code")
        return ProtectedRequest(
            payload=inner.payload,
            echo=inner.opt.echo,
            request_id=request_id,
            sequence_number=int.from_bytes(request_id.partial_iv, "big"),
            token=message.token,
            message_id=message.mid,
        )

    # -- responses ---------------------------------------------------------

    def protect_response(
        self, payload: bytes, request_id: Any, *, token: bytes, message_id: int
    ) -> bytes:
        self._require()
        message = self._Message(code=self._CHANGED, payload=payload)
        outer, _ = self._guard(self._context.protect, message, request_id)
        return self._encode(outer, token, message_id)

    def unprotect_response(self, raw: bytes, request_id: Any) -> bytes:
        self._require()
        message = self._decode(raw)
        try:
            inner, _ = self._guard(self._context.unprotect, message, request_id)
        except SecureError:
            raise
        except Exception as exc:  # not bound to this request, tampered, wrong key
            raise AuthenticationFailed(str(exc) or type(exc).__name__) from exc
        if inner.code != self._CHANGED:
            raise AuthenticationFailed("unexpected inner response code")
        return inner.payload

    # -- peer sequence high-water mark (robot) -------------------------------

    def _load_peer_high_water(self) -> int:
        path = self.directory / PEER_SEQUENCE_FILE
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return -1
        except (OSError, ValueError) as exc:
            self.close()
            raise ContextUnavailable(f"{path} is unreadable") from exc
        value = data.get("highest-accepted") if isinstance(data, dict) else None
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            self.close()
            raise ContextUnavailable(f"{path} is malformed")
        return value

    def record_peer_sequence(self, sequence_number: int) -> None:
        """Persist the peer's highest accepted sequence before side effects.

        A request at or below the stored value means the peer reused sequence
        numbers (for example a restored context backup) or the request was
        held back and re-injected; it is rejected without latching, so a
        radio attacker cannot use it to disable the command path.
        """
        self._require()
        if sequence_number <= self.peer_high_water:
            raise CounterRollback(
                f"peer sequence {sequence_number} <= {self.peer_high_water}"
            )
        body = json.dumps({"highest-accepted": sequence_number}).encode()
        try:
            _atomic_write(self.directory, PEER_SEQUENCE_FILE, body)
        except OSError as exc:
            self.fail(f"peer sequence storage failed: {exc}")
            raise StorageFailure(self.failure) from exc
        self.peer_high_water = sequence_number
