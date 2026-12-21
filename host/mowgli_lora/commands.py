"""Authenticated high-level command handling for base and robot.

Nothing here talks to ROS or the radio. The robot handler verifies an
OSCORE-protected request completely, persists the peer sequence high-water
mark, and only then hands one allowlisted logical command (``stop``, ``home``
or ``start``) to an executor. Every failure before that point is a rejection
without side effect. STOP is a high-level behaviour request; it is not a
safety-rated emergency stop and never replaces local mower safety.
"""

from __future__ import annotations

import math
import secrets
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Protocol

from tools.lora_usb import application
from tools.lora_usb.profiles import DEFAULT_LINK_TIMING

from .metrics import Metrics
from .secure import (
    TOKEN_SIZE,
    AuthenticationFailed,
    ContextUnavailable,
    CounterRollback,
    FreshnessUnproven,
    ProtectedRequest,
    ReplayRejected,
    SecureContext,
    SecureError,
    StorageFailure,
)

COMMANDS = tuple(application.COMMAND_CODES)
EXECUTOR_RESULTS = frozenset(
    {"applied", "expired", "failed_service_call", "busy", "rejected_not_allowed"}
)


class CommandExecutor(Protocol):
    """Robot-side sink for verified commands; it owns the only side effect."""

    @property
    def available(self) -> bool: ...

    def submit(self, command_id: str, command: str, deadline: float) -> bool: ...

    def take_results(self) -> list[tuple[str, str]]: ...


class FakeExecutor:
    """Deterministic executor for tests and simulations; never touches ROS."""

    def __init__(
        self,
        result: str = "applied",
        *,
        available: bool = True,
        delay_s: float = 0.0,
        monotonic=time.monotonic,
    ) -> None:
        self.result, self.available, self.delay_s = result, available, delay_s
        self._monotonic = monotonic
        self.calls: list[tuple[str, str]] = []
        self._pending: deque[tuple[float, str, str]] = deque()

    def submit(self, command_id: str, command: str, deadline: float) -> bool:
        if not self.available:
            return False
        now = self._monotonic()
        if now > deadline:
            self._pending.append((now, command_id, "expired"))
            return True
        self.calls.append((command_id, command))
        self._pending.append((now + self.delay_s, command_id, self.result))
        return True

    def take_results(self) -> list[tuple[str, str]]:
        now = self._monotonic()
        results = []
        while self._pending and self._pending[0][0] <= now:
            _, command_id, result = self._pending.popleft()
            results.append((command_id, result))
        return results


# --------------------------------------------------------------------------
# Robot
# --------------------------------------------------------------------------


@dataclass
class _RobotChallenge:
    value: bytes
    created_at: float
    first_tx_at: float | None = None


@dataclass
class _CacheEntry:
    payload: bytes
    result: int | None = None
    reply_to: tuple[Any, bytes, int] | None = None
    started_at: float = 0.0


class RobotCommandHandler:
    """Verify protected commands and produce protected, request-bound ACKs."""

    CHALLENGE_LIFETIME_S = 20.0
    CHALLENGE_BROADCAST_S = 3.0
    CACHE_SIZE = 64
    MAX_RESPONSES = 8
    ACTIVE_TIMEOUT_S = 10.0

    def __init__(
        self,
        context: SecureContext | None,
        allow: frozenset[str] | set[str] | tuple[str, ...],
        executor: CommandExecutor,
        metrics: Metrics,
        *,
        random_bytes=secrets.token_bytes,
    ) -> None:
        unknown = set(allow) - set(COMMANDS)
        if unknown:
            raise ValueError(f"unknown commands in allowlist: {sorted(unknown)}")
        self.context, self.allow = context, frozenset(allow)
        self.executor, self.metrics = executor, metrics
        self._random = random_bytes
        self.target = 0
        while not self.target:
            self.target = int.from_bytes(self._random(4), "big")
        self.challenges: deque[_RobotChallenge] = deque(
            maxlen=1 + math.ceil(self.CHALLENGE_LIFETIME_S / self.CHALLENGE_BROADCAST_S)
        )
        self.cache: OrderedDict[bytes, _CacheEntry] = OrderedDict()
        self.active: bytes | None = None
        self.responses: deque[tuple[bytes, bytes]] = deque()
        self._next_broadcast = -math.inf

    @property
    def ready(self) -> bool:
        return self.context is not None and self.context.usable

    # -- challenges ----------------------------------------------------------

    def _rotate(self, now: float) -> None:
        """Use a new value for every broadcast.

        Expiry counts from when the robot sent the value the base answers. If a
        value were repeated, a base that missed the first broadcast would have
        its commands expire early, on a weak link before they could arrive.
        """
        if not self.ready:
            return
        current = self.challenges[-1] if self.challenges else None
        if current is None or (
            current.first_tx_at is not None and now >= self._next_broadcast
        ):
            challenge = _RobotChallenge(
                self._random(application.CHALLENGE_VALUE_SIZE), now
            )
            self.challenges.append(challenge)
            self._next_broadcast = now
            self.metrics.add("command_challenges_rotated")

    def _live_challenge(
        self, value: bytes | None, now: float
    ) -> _RobotChallenge | None:
        for challenge in self.challenges:
            if (
                challenge.value == value
                and challenge.first_tx_at is not None
                and now < challenge.created_at + self.CHALLENGE_LIFETIME_S
            ):
                return challenge
        return None

    def _unprotect(self, body: bytes, now: float) -> ProtectedRequest:
        """After a lost replay window, any live challenge proves freshness."""
        for challenge in reversed(self.challenges):
            if self._live_challenge(challenge.value, now) is None:
                continue
            self.context.set_echo_recovery(challenge.value)
            try:
                return self.context.unprotect_request(body)
            except FreshnessUnproven:
                continue
        self.context.set_echo_recovery(self.challenges[-1].value)
        return self.context.unprotect_request(body)

    def challenge_due(self, now: float) -> bool:
        self._rotate(now)
        return self.ready and bool(self.challenges) and now >= self._next_broadcast

    def challenge_body(self, now: float) -> tuple[bytes, bytes] | None:
        if not self.challenge_due(now):
            return None
        challenge = self.challenges[-1]
        remaining = challenge.created_at + self.CHALLENGE_LIFETIME_S - now
        flags = application.CHALLENGE_FLAG_COMMANDS_READY
        if self.executor.available:
            flags |= application.CHALLENGE_FLAG_EXECUTOR_READY
        body = application.encode_challenge(
            application.Challenge(
                self.target,
                challenge.value,
                max(1, min(0xFFFF, int(remaining * 1000))),
                flags,
            )
        )
        return challenge.value, body

    def challenge_sent(self, value: bytes, now: float) -> None:
        """Anchor command expiry at the first hand-off to the modem."""
        for challenge in self.challenges:
            if challenge.value == value and challenge.first_tx_at is None:
                challenge.first_tx_at = now
        self._next_broadcast = now + self.CHALLENGE_BROADCAST_S
        self.metrics.add("command_challenges_sent")

    # -- requests ------------------------------------------------------------

    def handle_request(self, body: bytes, now: float) -> None:
        self.metrics.add("command_requests_received")
        if not self.ready:
            self.metrics.add("command_requests_context_unavailable")
            return
        self._rotate(now)
        try:
            request = self._unprotect(body, now)
        except FreshnessUnproven:
            self.metrics.add("command_requests_freshness_unproven")
            return
        except ReplayRejected:
            self.metrics.add("command_requests_replayed")
            return
        except StorageFailure:
            self.metrics.add("command_storage_failures")
            return
        except ContextUnavailable:
            self.metrics.add("command_requests_context_unavailable")
            return
        except AuthenticationFailed:
            self.metrics.add("command_requests_auth_failed")
            return
        try:
            command = application.decode_command_payload(request.payload)
        except application.ApplicationError:
            self.metrics.add("command_requests_malformed")
            return
        try:
            self.context.record_peer_sequence(request.sequence_number)
        except CounterRollback:
            self.metrics.add("command_requests_counter_rollback")
            return
        except SecureError:
            self.metrics.add("command_storage_failures")
            return
        reply_to = (request.request_id, request.token, request.message_id)
        entry = self.cache.get(command.command_id)
        if entry is not None:
            self.metrics.add("command_requests_duplicate")
            if entry.payload != request.payload:
                self._reply(
                    command.command_id,
                    application.RESULT_REJECTED_NOT_ALLOWED,
                    reply_to,
                )
            elif entry.result is None:
                entry.reply_to = reply_to
            else:
                self._reply(command.command_id, entry.result, reply_to)
            return
        result = self._evaluate(command, request.echo, now)
        entry = _CacheEntry(request.payload, result, reply_to, now)
        self.cache[command.command_id] = entry
        while len(self.cache) > self.CACHE_SIZE:
            oldest = next(iter(self.cache))
            if oldest == self.active:
                self.cache.move_to_end(oldest)
                continue
            self.cache.popitem(last=False)
        if result is None:
            self.active = command.command_id
            self.metrics.add("command_requests_submitted")
        else:
            self._reply(command.command_id, result, reply_to)

    def _evaluate(
        self, command: application.CommandPayload, echo: bytes | None, now: float
    ) -> int | None:
        if command.target != self.target:
            return application.RESULT_WRONG_TARGET
        challenge = self._live_challenge(echo, now)
        if challenge is None:
            return application.RESULT_STALE
        if command.issued_ms > self.CHALLENGE_LIFETIME_S * 1000:
            return application.RESULT_STALE
        deadline = (
            challenge.first_tx_at + (command.issued_ms + command.expiry_ms) / 1000
        )
        if now > deadline:
            return application.RESULT_EXPIRED
        name = application.COMMAND_NAMES[command.command]
        if name not in self.allow:
            return application.RESULT_REJECTED_NOT_ALLOWED
        if self.active is not None:
            return application.RESULT_BUSY
        if not self.executor.available:
            return application.RESULT_FAILED_SERVICE_CALL
        if not self.executor.submit(command.command_id.hex(), name, deadline):
            return application.RESULT_FAILED_SERVICE_CALL
        return None

    def poll(self, now: float) -> None:
        self._rotate(now)
        for command_id_hex, result_name in self.executor.take_results():
            try:
                command_id = bytes.fromhex(command_id_hex)
            except ValueError:
                continue
            entry = self.cache.get(command_id)
            if entry is None or entry.result is not None:
                self.metrics.add("command_executor_unexpected_results")
                continue
            if result_name not in EXECUTOR_RESULTS:
                result_name = "failed_service_call"
            self._finish(command_id, entry, application.RESULT_CODES[result_name])
        if self.active is not None:
            entry = self.cache.get(self.active)
            if entry is not None and now - entry.started_at > self.ACTIVE_TIMEOUT_S:
                self.metrics.add("command_executor_timeouts")
                self._finish(self.active, entry, application.RESULT_FAILED_SERVICE_CALL)

    def _finish(self, command_id: bytes, entry: _CacheEntry, result: int) -> None:
        entry.result = result
        if self.active == command_id:
            self.active = None
        self.metrics.add(f"command_result_{application.RESULT_NAMES[result]}")
        if entry.reply_to is not None:
            self._reply(command_id, result, entry.reply_to)

    def _reply(self, command_id: bytes, result: int, reply_to) -> None:
        request_id, token, message_id = reply_to
        payload = application.encode_ack_payload(
            application.AckPayload(command_id, result)
        )
        try:
            body = self.context.protect_response(
                payload, request_id, token=token, message_id=message_id
            )
        except SecureError:
            self.metrics.add("command_responses_protect_failed")
            return
        # Retries of one command collapse to the newest bound response.
        self.responses = deque(item for item in self.responses if item[0] != command_id)
        self.responses.append((command_id, body))
        while len(self.responses) > self.MAX_RESPONSES:
            self.responses.popleft()
            self.metrics.add("command_responses_dropped")
        self.metrics.add("command_responses_queued")

    def take_response(self) -> bytes | None:
        if not self.responses:
            return None
        return self.responses.popleft()[1]


# --------------------------------------------------------------------------
# Base
# --------------------------------------------------------------------------


@dataclass
class _Attempt:
    token: bytes
    request_id: Any
    outcome: str = "queued"  # queued, accepted, completed, failed, uncertain


@dataclass
class CommandRecord:
    id: str
    command: str
    command_id: bytes
    created_at: float
    created_mono: float
    state: str = "pending"
    result: str | None = None
    updated_at: float = 0.0
    payload: bytes | None = None
    echo: bytes | None = None
    first_send_at: float | None = None
    final_deadline: float | None = None
    attempts: list[_Attempt] = field(default_factory=list)

    def public(self) -> dict[str, object]:
        return {
            "id": self.id,
            "command": self.command,
            "state": self.state,
            "result": self.result,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @property
    def final(self) -> bool:
        return self.state not in ("pending", "sent")

    @property
    def possibly_on_air(self) -> bool:
        return any(attempt.outcome != "failed" for attempt in self.attempts)


class BaseCommandController:
    """Queue, protect, retry and track commands; thread-safe for the HTTP API."""

    MAX_HISTORY = 64
    CHALLENGE_WAIT_S = 4.0
    CHALLENGE_MARGIN_S = 0.5
    ACK_GRACE_S = 2.0
    MAX_CHALLENGES = 4
    MAX_LATE_ACK_RECORDS = 4

    def __init__(
        self,
        context: SecureContext | None,
        allow: frozenset[str] | set[str] | tuple[str, ...],
        expiry_ms: int,
        metrics: Metrics,
        *,
        monotonic=time.monotonic,
        wall=time.time,
        random_bytes=secrets.token_bytes,
    ) -> None:
        if not 0 < expiry_ms <= application.MAX_COMMAND_EXPIRY_MS:
            raise ValueError("expiry_ms out of range")
        unknown = set(allow) - set(COMMANDS)
        if unknown:
            raise ValueError(f"unknown commands in allowlist: {sorted(unknown)}")
        self.context, self.allow = context, frozenset(allow)
        self.expiry_ms, self.metrics = expiry_ms, metrics
        self._monotonic, self._wall, self._random = monotonic, wall, random_bytes
        self._lock = threading.Lock()
        self.records: OrderedDict[str, CommandRecord] = OrderedDict()
        self.pending: deque[str] = deque()
        self.active: str | None = None
        self.target: int | None = None
        self.robot_flags = 0
        self.challenges: OrderedDict[bytes, list[float]] = OrderedDict()
        self._message_id = int.from_bytes(self._random(2), "big")
        #: Attempt times; the base service sets them from the radio profile.
        self.retry_offsets_s = DEFAULT_LINK_TIMING.command_offsets_s

    @property
    def enabled(self) -> bool:
        return self.context is not None and self.context.usable

    # -- HTTP side -----------------------------------------------------------

    def submit(self, command: object) -> tuple[int, dict[str, object]]:
        with self._lock:
            if not self.enabled:
                self.metrics.add("command_api_rejected_disabled")
                return 403, {"error": "commands_disabled"}
            if not isinstance(command, str) or command not in self.allow:
                self.metrics.add("command_api_rejected_not_allowed")
                return 400, {"error": "command_not_allowed"}
            # At most one command waits behind the active one: the newest
            # request replaces any that has not been transmitted yet. That
            # includes the active command while it still waits for a robot
            # challenge, so a STOP never queues behind an unsent HOME.
            wall = self._wall()
            active = self.records.get(self.active) if self.active else None
            if active is not None and not active.attempts:
                self._finalize(active, "failed", "superseded", wall)
            for superseded in self.pending:
                self._finalize(self.records[superseded], "failed", "superseded", wall)
            self.pending.clear()
            command_id = bytes(application.COMMAND_ID_SIZE)
            while command_id == bytes(application.COMMAND_ID_SIZE) or (
                command_id.hex() in self.records
            ):
                command_id = self._random(application.COMMAND_ID_SIZE)
            record = CommandRecord(
                command_id.hex(),
                command,
                command_id,
                created_at=wall,
                created_mono=self._monotonic(),
                updated_at=wall,
            )
            self.records[record.id] = record
            self.pending.append(record.id)
            self._trim_history()
            self.metrics.add("command_api_accepted")
            return 202, {"id": record.id, "command": command, "state": "pending"}

    def get(self, record_id: str) -> dict[str, object] | None:
        with self._lock:
            record = self.records.get(record_id)
            return None if record is None else record.public()

    def _trim_history(self) -> None:
        while len(self.records) > self.MAX_HISTORY:
            for record_id, record in self.records.items():
                if record.final:
                    del self.records[record_id]
                    break
            else:
                return

    def _finalize(
        self, record: CommandRecord, state: str, result: str | None, wall=None
    ) -> None:
        record.state, record.result = state, result
        record.updated_at = self._wall() if wall is None else wall
        if self.active == record.id:
            self.active = None
        self.metrics.add(f"command_final_{state}")

    # -- radio side ----------------------------------------------------------

    def on_challenge(self, challenge: application.Challenge, now: float) -> None:
        # Challenges are unauthenticated. Never believe a lifetime beyond the
        # robot's own maximum, counted from when this value was first seen, so
        # a forged or replayed challenge cannot push ``issued_ms`` past what
        # the robot accepts (or past the u16 field).
        lifetime_s = RobotCommandHandler.CHALLENGE_LIFETIME_S
        with self._lock:
            if challenge.target != self.target:
                self.target = challenge.target
                self.challenges.clear()
            valid_until = now + min(challenge.valid_for_ms / 1000, lifetime_s)
            entry = self.challenges.get(challenge.value)
            if entry is None:
                self.challenges[challenge.value] = [now, valid_until]
                while len(self.challenges) > self.MAX_CHALLENGES:
                    self.challenges.popitem(last=False)
            else:
                entry[1] = min(valid_until, entry[0] + lifetime_s)
            self.robot_flags = challenge.flags

    def _usable_challenge(self, now: float) -> tuple[bytes, float] | None:
        needed = self.expiry_ms / 1000 + self.CHALLENGE_MARGIN_S
        for value, (first_seen, valid_until) in reversed(self.challenges.items()):
            if valid_until - now >= needed:
                return value, first_seen
        return None

    def _tick(self, now: float) -> None:
        record = self.records.get(self.active) if self.active else None
        if record is None:
            return
        if record.payload is None:
            if now - record.created_mono > self.CHALLENGE_WAIT_S:
                self._finalize(record, "failed", "no_challenge")
        elif record.final_deadline is not None and now >= record.final_deadline:
            if record.possibly_on_air:
                self._finalize(record, "expired", None)
            else:
                self._finalize(record, "failed", "send_failed")

    def tick(self, now: float) -> None:
        with self._lock:
            self._tick(now)

    def next_packet(self, now: float) -> tuple[bytes, _Attempt] | None:
        """Return the next due SECURE_REQUEST body, if any."""
        with self._lock:
            self._tick(now)
            if self.active is None and self.pending:
                self.active = self.pending.popleft()
            record = self.records.get(self.active) if self.active else None
            if record is None or not self.enabled:
                if record is not None:
                    self._finalize(
                        record,
                        "expired" if record.possibly_on_air else "failed",
                        None if record.possibly_on_air else "context_unavailable",
                    )
                return None
            if record.payload is None:
                usable = self._usable_challenge(now)
                if usable is None or self.target is None:
                    return None
                value, first_seen = usable
                issued_ms = int((now - first_seen) * 1000)
                try:
                    record.payload = application.encode_command_payload(
                        application.CommandPayload(
                            record.command_id,
                            application.COMMAND_CODES[record.command],
                            self.target,
                            issued_ms,
                            self.expiry_ms,
                        )
                    )
                except application.ApplicationError:
                    self.challenges.pop(value, None)
                    self.metrics.add("command_payload_encode_failures")
                    return None
                record.echo = value
                record.first_send_at = now
                record.final_deadline = now + self.expiry_ms / 1000 + self.ACK_GRACE_S
            index = len(record.attempts)
            if index >= len(self.retry_offsets_s) or now < (
                record.first_send_at + self.retry_offsets_s[index]
            ):
                return None
            tokens = {attempt.token for attempt in record.attempts}
            token = self._random(TOKEN_SIZE)
            while token in tokens:
                token = self._random(TOKEN_SIZE)
            self._message_id = (self._message_id + 1) & 0xFFFF
            try:
                body, request_id = self.context.protect_request(
                    record.payload,
                    echo=record.echo,
                    token=token,
                    message_id=self._message_id,
                )
            except SecureError:
                self.metrics.add("command_protect_failures")
                return None
            attempt = _Attempt(token, request_id)
            record.attempts.append(attempt)
            return body, attempt

    def sent(self, attempt: _Attempt, accepted: bool) -> None:
        with self._lock:
            record = self._record_for(attempt)
            if record is None:
                return
            if not accepted:
                # Never reached the modem; try again at the next opportunity.
                record.attempts.remove(attempt)
                return
            attempt.outcome = "accepted"
            if record.state == "pending":
                record.state, record.updated_at = "sent", self._wall()
            self.metrics.add("command_attempts_sent")

    def on_tx_outcome(self, attempt: _Attempt, completed: bool | None) -> None:
        with self._lock:
            attempt.outcome = {True: "completed", False: "failed"}.get(
                completed, "uncertain"
            )

    def _record_for(self, attempt: _Attempt) -> CommandRecord | None:
        record = self.records.get(self.active) if self.active else None
        if record is not None and attempt in record.attempts:
            return record
        return None

    def on_response(self, body: bytes, now: float) -> bool:
        with self._lock:
            token = body[4 : 4 + (body[0] & 0x0F)] if len(body) >= 4 else b""
            record, attempt = self._match_response(token)
            if attempt is None or not self.enabled:
                self.metrics.add("command_responses_unmatched")
                return False
            try:
                payload = self.context.unprotect_response(body, attempt.request_id)
                ack = application.decode_ack_payload(payload)
            except (SecureError, application.ApplicationError):
                self.metrics.add("command_responses_rejected")
                return False
            if ack.command_id != record.command_id:
                self.metrics.add("command_responses_wrong_command")
                return False
            name = application.RESULT_NAMES[ack.result]
            self._finalize(
                record,
                "acked" if ack.result == application.RESULT_APPLIED else "rejected",
                name,
            )
            return True

    def _match_response(self, token: bytes):
        """Find the attempt for a token: the active command first, then a
        recently expired one, whose unknown outcome a late ACK may resolve."""
        candidates = [self.records.get(self.active)] if self.active else []
        expired = [item for item in self.records.values() if item.state == "expired"]
        candidates.extend(reversed(expired[-self.MAX_LATE_ACK_RECORDS :]))
        for record in candidates:
            for attempt in record.attempts if record is not None else ():
                if attempt.token == token:
                    return record, attempt
        return None, None

    @property
    def idle(self) -> bool:
        with self._lock:
            return self.active is None and not self.pending
