"""Own the GNSS receiver port: read, split, fan out RTCM3, feed status.

The service only ever reads from the receiver. It never writes, so it never
reconfigures a receiver; ``mowgli-base-station receiver apply`` does that on
explicit request while the service is stopped.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from host.mowgli_base.config import GnssSourceConfig
from host.mowgli_base.status import BaseStatus
from host.mowgli_base.stream import (
    GnssStreamSplitter,
    NmeaSentence,
    UbxMessage,
    UnicoreLine,
)
from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.rtcm import RtcmFrame

LOG = logging.getLogger(__name__)
READ_TIMEOUT_S = 0.05
READ_SIZE = 4096


class RtcmSink(Protocol):
    def publish(self, raw: bytes, now: float | None = None) -> int: ...
    def flush(self, now: float | None = None) -> None: ...
    def close(self) -> None: ...


class _Reader(Protocol):
    def read(self) -> bytes: ...
    def close(self) -> None: ...


class _SerialReader:
    def __init__(
        self, device: str, baudrate: int, serial_factory: Callable[..., Any]
    ) -> None:
        self.port = serial_factory(
            device, baudrate=baudrate, timeout=READ_TIMEOUT_S, exclusive=True
        )

    def read(self) -> bytes:
        waiting = getattr(self.port, "in_waiting", 0) or 1
        return self.port.read(min(max(waiting, 1), READ_SIZE)) or b""

    def close(self) -> None:
        self.port.close()


class _TcpReader:
    def __init__(self, host: str, port: int) -> None:
        self.socket = socket.create_connection((host, port), timeout=3.0)
        self.socket.settimeout(READ_TIMEOUT_S)

    def read(self) -> bytes:
        try:
            data = self.socket.recv(READ_SIZE)
        except TimeoutError:
            return b""
        if not data:
            raise ConnectionError("GNSS TCP source closed the connection")
        return data

    def close(self) -> None:
        self.socket.close()


def _default_serial_factory(*args: Any, **kwargs: Any) -> Any:
    import serial

    return serial.Serial(*args, **kwargs)


class GnssSource:
    def __init__(
        self,
        config: GnssSourceConfig,
        status: BaseStatus,
        sinks: Sequence[RtcmSink],
        metrics: Metrics,
        *,
        serial_factory: Callable[..., Any] = _default_serial_factory,
    ) -> None:
        self.config, self.status, self.sinks, self.metrics = (
            config,
            status,
            sinks,
            metrics,
        )
        self.serial_factory = serial_factory
        self.splitter = GnssStreamSplitter()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.connected = False
        self.last_error: str | None = None
        self.connects = 0
        self.heartbeat = time.monotonic()
        self._status_error_logged = False
        self._thread = threading.Thread(
            target=self._run, name="gnss-source", daemon=True
        )

    def describe(self) -> str:
        if self.config.type == "serial":
            return f"serial {self.config.device} @ {self.config.baudrate}"
        return f"tcp {self.config.host}:{self.config.port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def _open(self) -> _Reader:
        if self.config.type == "serial":
            return _SerialReader(
                self.config.device, self.config.baudrate, self.serial_factory
            )
        return _TcpReader(self.config.host, self.config.port)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "source": self.describe(),
                "connected": self.connected,
                "connects": self.connects,
                "last_error": self.last_error,
                "splitter": dict(self.splitter.stats),
            }

    def _set(self, connected: bool, error: str | None = None) -> None:
        with self._lock:
            self.connected = connected
            if error is not None:
                self.last_error = error
            if connected:
                self.connects += 1
        self.metrics.set("gnss_connected", int(connected))

    def _flush(self, now: float) -> None:
        for sink in self.sinks:
            sink.flush(now)

    def _status(self, update: Callable[[Any], None], message: Any) -> None:
        """Feed the status page; a decoding bug must never stop RTCM forwarding."""
        try:
            update(message)
        except Exception:
            self.metrics.add("status_update_errors")
            if not self._status_error_logged:
                LOG.exception("status update failed for %s", type(message).__name__)
                self._status_error_logged = True

    def _dispatch(self, messages: list[Any]) -> None:
        for message in messages:
            if isinstance(message, RtcmFrame):
                for sink in self.sinks:
                    sink.publish(message.raw, message.received_at)
                self._status(self.status.on_rtcm, message)
                self.metrics.add("rtcm_frames_in")
                self.metrics.add("rtcm_bytes_in", len(message.raw))
            elif isinstance(message, NmeaSentence):
                self._status(self.status.on_nmea, message)
                self.metrics.add("nmea_sentences_in")
            elif isinstance(message, UbxMessage):
                self._status(self.status.on_ubx, message)
                self.metrics.add("ubx_messages_in")
            elif isinstance(message, UnicoreLine):
                self._status(self.status.on_unicore, message)
                self.metrics.add("vendor_lines_in")

    def _run(self) -> None:
        while not self._stop.is_set():
            self.heartbeat = time.monotonic()
            try:
                reader = self._open()
            except (OSError, ValueError) as exc:  # SerialException is an OSError
                error = f"open failed: {exc}"
                if error != self.last_error:  # log each new failure once, not per retry
                    LOG.warning("GNSS source %s: %s", self.describe(), exc)
                self._set(False, error)
                self._idle(self.config.reconnect_seconds)
                continue
            LOG.info("GNSS source connected: %s", self.describe())
            self.splitter.reset()
            self._set(True)
            try:
                while not self._stop.is_set():
                    chunk = reader.read()
                    now = time.monotonic()
                    self.heartbeat = now
                    self._dispatch(self.splitter.feed(chunk, now))
                    self._flush(now)
            except (OSError, ValueError) as exc:
                self._set(False, f"read failed: {exc}")
                LOG.warning("GNSS source %s lost: %s", self.describe(), exc)
            finally:
                try:
                    reader.close()
                except OSError:
                    pass
            self._set(False)
            self._idle(self.config.reconnect_seconds)

    def _idle(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self._stop.is_set() and time.monotonic() < deadline:
            now = time.monotonic()
            self.heartbeat = now
            self._flush(now)  # keep accepting and draining fan-out clients
            self._stop.wait(0.05)
