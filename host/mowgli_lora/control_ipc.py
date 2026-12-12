"""Local control channel between the robot service and the ROS adapter.

The robot service (no ROS) listens on an owner-only Unix stream socket. The
optional ``mowgli-lora-mowgli-rtcm`` adapter (ROS) connects, pushes telemetry
snapshots and executes commands that the robot service has already verified
cryptographically. Messages are newline-delimited JSON objects of bounded size:

* adapter -> service: ``{"v":1,"type":"hello"}``,
  ``{"v":1,"type":"telemetry","data":{...}}``,
  ``{"v":1,"type":"result","id":"<16 hex>","result":"applied"|...}``
* service -> adapter:
  ``{"v":1,"type":"command","id":"<16 hex>","command":"stop"|"home"|"start",
  "deadline_ms":<int>}``

A loopback TCP port would let any local user inject commands; the socket is
therefore mode ``0600`` and the peer UID is checked where the OS reports it.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import socket
import stat
import struct
import time
from pathlib import Path

from tools.lora_usb.application import TelemetryV2

from .metrics import Metrics
from .telemetry import sample_from_fields

LOG = logging.getLogger(__name__)
PROTOCOL_VERSION = 1
MAX_LINE = 4096
MAX_OUTPUT = 64 * 1024
COMMAND_ID = re.compile(r"[0-9a-f]{16}")
VALID_COMMANDS = frozenset({"stop", "home", "start"})
ADAPTER_RESULTS = frozenset(
    {"applied", "expired", "failed_service_call", "busy", "rejected_not_allowed"}
)


def _encode(message: dict[str, object]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


class _LineChannel:
    """Bounded nonblocking line I/O over one connected stream socket."""

    def __init__(self, sock: socket.socket) -> None:
        sock.setblocking(False)
        self.sock = sock
        self.input = bytearray()
        self.output = bytearray()
        self.closed = False

    def send(self, message: dict[str, object]) -> bool:
        if len(self.output) > MAX_OUTPUT:
            self.close()
            return False
        self.output.extend(_encode(message))
        return self.flush()

    def flush(self) -> bool:
        while self.output and not self.closed:
            try:
                sent = self.sock.send(self.output)
            except BlockingIOError:
                return True
            except OSError:
                self.close()
                return False
            del self.output[:sent]
        return not self.closed

    def read_messages(self) -> list[dict[str, object]]:
        messages = []
        while not self.closed:
            try:
                chunk = self.sock.recv(4096)
            except BlockingIOError:
                break
            except OSError:
                self.close()
                break
            if not chunk:
                self.close()
                break
            self.input.extend(chunk)
            while b"\n" in self.input:
                line, _, rest = bytes(self.input).partition(b"\n")
                self.input = bytearray(rest)
                if len(line) > MAX_LINE:
                    self.close()
                    return messages
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("v") == PROTOCOL_VERSION:
                    messages.append(message)
            if len(self.input) > MAX_LINE:
                self.close()
        return messages

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.sock.close()
            except OSError:
                pass


def _peer_allowed(sock: socket.socket) -> bool:
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return True  # The 0600 socket mode remains the access control.
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
    except OSError:
        return False
    _, uid, _ = struct.unpack("3i", raw)
    return uid in (os.geteuid(), 0)


class LocalControlServer:
    """Robot-service side; also acts as the verified-command executor."""

    TELEMETRY_STALE_S = 5.0
    MAX_UNANSWERED = 8

    def __init__(
        self, path: str | Path, metrics: Metrics, *, monotonic=time.monotonic
    ) -> None:
        self.path = Path(path)
        self.metrics = metrics
        self._monotonic = monotonic
        if os.path.lexists(self.path):
            if not stat.S_ISSOCK(os.lstat(self.path).st_mode):
                raise ValueError(f"refusing to replace non-socket {self.path}")
            os.unlink(self.path)
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            self.socket.bind(str(self.path))
        finally:
            os.umask(old_umask)
        os.chmod(self.path, 0o600)
        self.socket.listen(2)
        self.socket.setblocking(False)
        self.channel: _LineChannel | None = None
        self.hello = False
        self._telemetry: tuple[TelemetryV2, float] | None = None
        self._submitted: dict[str, float] = {}
        self._results: list[tuple[str, str]] = []
        self.metrics.set("control_adapter_connected", 0)

    # -- executor interface --------------------------------------------------

    @property
    def available(self) -> bool:
        return self.channel is not None and not self.channel.closed and self.hello

    def submit(self, command_id: str, command: str, deadline: float) -> bool:
        if not self.available or command not in VALID_COMMANDS:
            return False
        if len(self._submitted) >= self.MAX_UNANSWERED:
            # The adapter stopped answering; refuse rather than grow without bound.
            self.metrics.add("control_commands_refused_unanswered")
            return False
        remaining_ms = int((deadline - self._monotonic()) * 1000)
        if remaining_ms <= 0:
            self._results.append((command_id, "expired"))
            return True
        sent = self.channel.send(
            {
                "v": PROTOCOL_VERSION,
                "type": "command",
                "id": command_id,
                "command": command,
                "deadline_ms": remaining_ms,
                # Both processes run on one host and share CLOCK_MONOTONIC, so
                # the absolute deadline also covers time spent in the socket
                # buffer or a stalled adapter.
                "deadline_monotonic": deadline,
            }
        )
        if sent:
            self._submitted[command_id] = deadline
            self.metrics.add("control_commands_forwarded")
        return sent

    def take_results(self) -> list[tuple[str, str]]:
        results, self._results = self._results, []
        return results

    # -- telemetry ------------------------------------------------------------

    def telemetry(self, now: float | None = None) -> tuple[TelemetryV2, float] | None:
        now = self._monotonic() if now is None else now
        if self._telemetry is None:
            return None
        sample, received_at = self._telemetry
        age = now - received_at
        return None if age > self.TELEMETRY_STALE_S else (sample, age)

    # -- loop ---------------------------------------------------------------

    def _drop(self, reason: str) -> None:
        if self.channel is not None:
            self.channel.close()
            self.metrics.add(f"control_adapter_dropped_{reason}")
        self.channel, self.hello = None, False
        # A command whose result never arrived has an unknown outcome; the
        # robot reports it as an unconfirmed service call.
        for command_id in self._submitted:
            self._results.append((command_id, "failed_service_call"))
        self._submitted.clear()
        self.metrics.set("control_adapter_connected", 0)

    def poll(self, now: float | None = None) -> None:
        now = self._monotonic() if now is None else now
        while True:
            try:
                client, _ = self.socket.accept()
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            if not _peer_allowed(client):
                client.close()
                self.metrics.add("control_adapter_rejected_peer")
                continue
            if self.channel is not None:
                self._drop("replaced")
            self.channel = _LineChannel(client)
            self.metrics.add("control_adapter_connects")
            self.metrics.set("control_adapter_connected", 1)
        if self.channel is None:
            return
        for message in self.channel.read_messages():
            try:
                self._handle(message, now)
            except (TypeError, ValueError):
                # A malformed adapter message must not stop RTCM delivery.
                self.metrics.add("control_messages_malformed")
        self.channel.flush()
        if self.channel.closed:
            self._drop("closed")

    def _handle(self, message: dict[str, object], now: float) -> None:
        typ = message.get("type")
        if typ == "hello":
            self.hello = True
        elif typ == "telemetry" and isinstance(message.get("data"), dict):
            self._telemetry = (sample_from_fields(message["data"]), now)
            self.metrics.add("control_telemetry_received")
        elif typ == "result":
            command_id, result = message.get("id"), message.get("result")
            if (
                isinstance(command_id, str)
                and isinstance(result, str)
                and command_id in self._submitted
                and result in ADAPTER_RESULTS
            ):
                del self._submitted[command_id]
                self._results.append((command_id, result))
            else:
                self.metrics.add("control_results_unexpected")
        else:
            self.metrics.add("control_messages_unknown")

    def close(self) -> None:
        if self.channel is not None:
            self.channel.close()
        self.socket.close()
        try:
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                os.unlink(self.path)
        except OSError:
            pass


class LocalControlClient:
    """Adapter side: forward verified commands to a local executor."""

    def __init__(
        self,
        path: str | Path,
        executor,
        telemetry_source,
        *,
        telemetry_interval_s: float = 1.0,
        reconnect_s: float = 1.0,
        monotonic=time.monotonic,
    ) -> None:
        self.path = str(path)
        self.executor = executor
        self.telemetry_source = telemetry_source
        self.telemetry_interval_s = telemetry_interval_s
        self.reconnect_s = reconnect_s
        self._monotonic = monotonic
        self.channel: _LineChannel | None = None
        self._next_connect = 0.0
        self._next_telemetry = 0.0
        self.commands_received = 0

    @property
    def connected(self) -> bool:
        return self.channel is not None and not self.channel.closed

    def _connect(self, now: float) -> None:
        if now < self._next_connect:
            return
        self._next_connect = now + self.reconnect_s
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(0.5)
            sock.connect(self.path)
        except OSError as exc:
            sock.close()
            LOG.debug("control socket unavailable: %s", exc)
            return
        self.channel = _LineChannel(sock)
        self.channel.send({"v": PROTOCOL_VERSION, "type": "hello"})
        self._next_telemetry = now

    def poll(self, now: float | None = None) -> None:
        now = self._monotonic() if now is None else now
        if not self.connected:
            self.channel = None
            self._connect(now)
            if not self.connected:
                for _ in self.executor.take_results():
                    pass
                return
        for message in self.channel.read_messages():
            self._handle(message, now)
        for command_id, result in self.executor.take_results():
            self.channel.send(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "result",
                    "id": command_id,
                    "result": result,
                }
            )
        if now >= self._next_telemetry:
            self._next_telemetry = now + self.telemetry_interval_s
            snapshot = self.telemetry_source(now)
            if snapshot is not None:
                self.channel.send(
                    {"v": PROTOCOL_VERSION, "type": "telemetry", "data": snapshot}
                )
        self.channel.flush()

    def _handle(self, message: dict[str, object], now: float) -> None:
        if message.get("type") != "command":
            return
        command_id = message.get("id")
        command = message.get("command")
        deadline_ms = message.get("deadline_ms")
        deadline_monotonic = message.get("deadline_monotonic")
        if not isinstance(command_id, str) or not COMMAND_ID.fullmatch(command_id):
            return
        self.commands_received += 1
        if command not in VALID_COMMANDS:
            result = "rejected_not_allowed"
        elif (
            not isinstance(deadline_ms, int)
            or isinstance(deadline_ms, bool)
            or not 0 < deadline_ms <= 60_000
        ) or (
            not isinstance(deadline_monotonic, (int, float))
            or isinstance(deadline_monotonic, bool)
            or not math.isfinite(deadline_monotonic)
            or deadline_monotonic <= now
        ):
            result = "expired"
        elif self.executor.submit(
            command_id, command, min(now + deadline_ms / 1000, deadline_monotonic)
        ):
            return
        else:
            result = "busy"
        self.channel.send(
            {
                "v": PROTOCOL_VERSION,
                "type": "result",
                "id": command_id,
                "result": result,
            }
        )

    def close(self) -> None:
        if self.channel is not None:
            self.channel.close()
