"""Base and robot service loops.

RTCM transport is unconditional. Authenticated high-level commands, the
freshness challenge and telemetry v2 are optional extensions that stay off
unless configured; RTCM delivery never depends on them.
"""

from __future__ import annotations

import argparse
import logging
import math
import signal
import socket
import sys
import time
from collections import deque
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Lock, Thread

from tools.lora_usb import application
from tools.lora_usb.profiles import link_timing_for

from .config import ServiceConfig, load
from .control_api import (
    BaseApi,
    RobotLinkState,
    is_loopback_bind,
    load_or_create_api_token,
)
from .epoch_gate import EpochGate
from .metrics import Metrics, serve_metrics
from .modem import ModemTransport
from .rtcm import RtcmFrame, RtcmStreamParser
from .rtcm_filter import IngressProcessor

LOG = logging.getLogger(__name__)


class BaseService:
    MAX_QUEUED_RTCM_FRAMES = 128

    def __init__(
        self,
        config: ServiceConfig,
        transport: ModemTransport,
        metrics: Metrics,
        controller=None,
    ) -> None:
        self.config, self.transport, self.metrics = config, transport, metrics
        self.controller = controller
        self.link = RobotLinkState()
        self.in_flight_command = None
        self.in_flight_final = False
        self.last_rtcm_frame_sent_at: float | None = None
        self.robot_turn_until = -math.inf
        self.parser = RtcmStreamParser()
        self.ingress = IngressProcessor(config.rtcm_filter, metrics)
        self.queue: deque[RtcmFrame] = deque()
        self.fragments: deque[tuple[application.Frame, float]] = deque()
        self.input_rate: deque[tuple[float, int, int]] = deque()
        self.lora_rate: deque[tuple[float, int]] = deque()
        self.in_flight: int | None = None
        self.session, self.message_id = transport.session, 0

    def ingest(self, chunk: bytes, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        frames = self.parser.feed(chunk, now)
        self.input_rate.append((now, len(chunk), len(frames)))
        self.metrics.add("rtcm_input_bytes", len(chunk))
        for frame in frames:
            self.metrics.add("rtcm_frames_ingested")
            self.metrics.add(f"rtcm_type_{frame.message_type}")
            admitted = self.ingress.admit(frame, self.queue)
            if admitted is None:
                continue
            self.queue.append(admitted)
            if len(self.queue) > self.MAX_QUEUED_RTCM_FRAMES:
                self.queue.popleft()
                self.metrics.add("rtcm_frames_dropped_queue_full")
        self._update_queue_metrics(now)
        self.metrics.set("rtcm_crc_failures", self.parser.stats["crc_failures"])
        self._update_rates(now)
        return len(frames)

    def reset_source(self) -> None:
        """Start a clean ingress epoch without reviving queued old corrections."""
        self.parser.reset()
        self.ingress.reset()
        if self.queue:
            self.metrics.add("rtcm_frames_dropped_source_reset", len(self.queue))
            self.queue.clear()
        if self.fragments:
            self.metrics.add("rtcm_fragments_dropped_source_reset", len(self.fragments))
            self.fragments.clear()

    def _update_rates(self, now: float) -> None:
        while self.input_rate and now - self.input_rate[0][0] >= 1.0:
            self.input_rate.popleft()
        while self.lora_rate and now - self.lora_rate[0][0] >= 1.0:
            self.lora_rate.popleft()
        self.metrics.set(
            "rtcm_input_bytes_per_second", sum(item[1] for item in self.input_rate)
        )
        self.metrics.set(
            "rtcm_input_frames_per_second", sum(item[2] for item in self.input_rate)
        )
        self.metrics.set(
            "lora_application_bytes_per_second", sum(item[1] for item in self.lora_rate)
        )

    def _update_queue_metrics(self, now: float) -> None:
        source_times = []
        if self.queue:
            source_times.append(self.queue[0].received_at)
        if self.fragments:
            source_times.append(self.fragments[0][1])
        self.metrics.set("rtcm_queue_depth", len(self.queue))
        self.metrics.set("rtcm_fragment_queue_depth", len(self.fragments))
        self.metrics.set("rtcm_fragment_in_flight", int(self.in_flight is not None))
        self.metrics.set(
            "rtcm_oldest_queued_age_ms",
            int(1000 * (now - min(source_times))) if source_times else 0,
        )

    def step(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        # Firmware diagnostics use the same single-command USB window as a
        # fragment. Poll only when no application work was pending before this
        # tick; a diagnostic must not add latency to RTCM.
        payloads = self.transport.tick(diagnostics_idle=self.idle)
        timing = link_timing_for(getattr(self.transport, "profile_id", None))
        if payloads:
            self._handle_robot_packets(payloads, now)
            self.robot_turn_until = now + timing.uplink_turn_s
        self.ingress.tick(now)
        for sequence, completed in self.transport.take_tx_outcomes():
            if sequence != self.in_flight:
                self.metrics.add("radio_tx_unexpected_outcomes")
                continue
            self.in_flight = None
            if self.in_flight_command is not None:
                attempt, self.in_flight_command = self.in_flight_command, None
                self.controller.on_tx_outcome(attempt, completed)
                continue
            if completed is True:
                self.metrics.add("rtcm_fragments_tx_completed")
                if self.in_flight_final:
                    self.metrics.add("rtcm_frames_sent")
                    self.last_rtcm_frame_sent_at = now
                    self.robot_turn_until = now + timing.uplink_turn_s
            elif completed is False:
                self.fragments.clear()
                self.metrics.add("rtcm_fragments_tx_failed")
            else:
                self.fragments.clear()
                self.metrics.add("rtcm_fragments_tx_uncertain")
        if self.transport.session != self.session:
            # A modem restart invalidates modem-side state. Re-fragment only
            # source frames that remain fresh under a new app sender session.
            # Consume any explicit failed outcome first so the loss remains
            # observable rather than being mislabeled as unexpected.
            self.session, self.message_id = self.transport.session, 0
            self.fragments.clear()
            self.in_flight = None
            if self.in_flight_command is not None:
                attempt, self.in_flight_command = self.in_flight_command, None
                self.controller.on_tx_outcome(attempt, None)
            self.metrics.add("app_sender_session_resets")
        while self.queue and now - self.queue[0].received_at > 0.8:
            self.queue.popleft()
            self.metrics.add("rtcm_frames_dropped_stale")
        if self.controller is not None:
            self.controller.retry_offsets_s = timing.command_offsets_s
            self.controller.tick(now)
        if not self.transport.connected:
            self._update_queue_metrics(now)
            return
        if not self.fragments and self.queue:
            frame = self.queue.popleft()
            self.message_id = (
                1 if self.message_id == 0xFFFFFFFF else self.message_id + 1
            )
            try:
                fragments = application.fragment(
                    frame.raw, self.session, self.message_id
                )
            except application.ApplicationError:
                self.metrics.add("rtcm_fragment_failures")
            else:
                for fragment in fragments:
                    self.fragments.append((fragment, frame.received_at))
        if (
            self.controller is not None
            and self.in_flight is None
            and self.transport.ready_for_send
            and (self.fragments or now >= self.robot_turn_until)
        ):
            # A due command goes ahead of the next RTCM fragment but never
            # preempts a fragment that is already in flight. Between bursts it
            # waits for the robot's turn, or it would collide with an ACK that
            # the robot starts as soon as the burst ends.
            self._send_command(now)
        if self.in_flight is None and self.fragments and self.transport.ready_for_send:
            fragment, received_at = self.fragments[0]
            source_age_ms = int((now - received_at) * 1000)
            if source_age_ms >= application.RTCM_TRANSPORT_TTL_MS:
                self.fragments.clear()
                self.metrics.add("rtcm_fragments_dropped_stale")
            else:
                self.fragments.popleft()
                encoded = application.encode(
                    replace(fragment, source_age_ms=source_age_ms)
                )
                sequence = self.transport.send_air(encoded)
                if sequence is None:
                    self.fragments.appendleft((fragment, received_at))
                    self.metrics.add("rtcm_fragments_dropped_disconnected")
                else:
                    self.in_flight = sequence
                    self.in_flight_final = fragment.body[4] == fragment.body[5] - 1
                    self.metrics.add("rtcm_fragments_usb_accepted")
                    self.metrics.add("lora_bytes_sent", len(encoded))
                    self.lora_rate.append((now, len(encoded)))
        self._update_rates(now)
        self._update_queue_metrics(now)

    def _next_message_id(self) -> int:
        self.message_id = 1 if self.message_id == 0xFFFFFFFF else self.message_id + 1
        return self.message_id

    def _send_command(self, now: float) -> None:
        # The command path must never take RTCM down with it.
        try:
            packet = self.controller.next_packet(now)
        except Exception:
            LOG.exception("command scheduling failed; continuing with RTCM")
            self.metrics.add("command_scheduler_errors")
            return
        if packet is None:
            return
        body, attempt = packet
        encoded = application.encode(
            application.Frame(
                application.SECURE_REQUEST,
                self.session,
                self._next_message_id(),
                0,
                body,
            )
        )
        sequence = self.transport.send_air(encoded)
        self.controller.sent(attempt, sequence is not None)
        if sequence is not None:
            self.in_flight, self.in_flight_command = sequence, attempt
            self.metrics.add("lora_command_bytes_sent", len(encoded))

    def _handle_robot_packets(self, payloads: list[bytes], now: float) -> None:
        metadata = getattr(self.transport, "last_rx_metadata", None) or []
        for index, payload in enumerate(payloads):
            try:
                frame = application.decode(payload)
                if frame.typ == application.TELEMETRY_V2:
                    sample = application.decode_telemetry_v2(frame.body)
                    self.link.on_telemetry(sample, now, frame.source_age_ms)
                    self.metrics.add("robot_telemetry_received")
                elif frame.typ == application.CHALLENGE:
                    challenge = application.decode_challenge(frame.body)
                    if self.controller is not None:
                        self.controller.on_challenge(challenge, now)
                    self.metrics.add("robot_challenges_received")
                elif frame.typ == application.SECURE_RESPONSE:
                    if self.controller is not None:
                        self.controller.on_response(frame.body, now)
                    self.metrics.add("robot_responses_received")
                else:
                    self.metrics.add("robot_rx_unexpected_type")
                    continue
            except application.ApplicationError:
                self.metrics.add("robot_rx_decode_failures")
                continue
            rssi, snr = metadata[index] if index < len(metadata) else (None, None)
            self.link.on_packet(now, rssi, snr)

    def status_document(self, now: float) -> dict[str, object]:
        """``/v1/status`` without ``robot_link``; unknown values are null."""
        values = self.metrics.snapshot()

        def flag(name: str) -> bool | None:
            return bool(values[name]) if name in values else None

        sent_at = self.last_rtcm_frame_sent_at
        # Only a modem with an airtime governor (band O) reports these.
        airtime = getattr(self.transport, "airtime", None)
        return {
            "modem": {
                "connected": bool(self.transport.connected),
                "radio_ready": flag("modem_radio_ready"),
                "profile_id": getattr(self.transport, "profile_id", None),
                "profile_name": getattr(self.transport, "profile_name", None),
                "airtime_budget_ms": None if airtime is None else airtime.budget_ms,
                "airtime_used_ms": None if airtime is None else airtime.used_ms,
                "airtime_remaining_ms": (
                    None if airtime is None else airtime.remaining_ms
                ),
                "airtime_warmup_remaining_ms": (
                    None if airtime is None else airtime.warmup_remaining_ms
                ),
            },
            "rtcm": {
                "source_connected": flag("rtcm_source_connected"),
                "frames_sent": int(values.get("rtcm_frames_sent", 0)),
                "bytes_per_s": values.get("lora_application_bytes_per_second", 0),
                "last_frame_age_s": None
                if sent_at is None
                else round(max(0.0, now - sent_at), 3),
            },
        }

    @property
    def idle(self) -> bool:
        return (
            not self.queue
            and not self.fragments
            and self.in_flight is None
            and (self.controller is None or self.controller.idle)
        )


class TcpRtcmOutput:
    """Nonblocking broadcast with frame-aware, freshness-bounded queues."""

    MAX_CLIENTS = 16
    MAX_CLIENT_QUEUE_BYTES = 64 * application.MAX_RTCM_FRAME_SIZE
    MAX_CLIENT_QUEUE_FRAMES = 64
    CLIENT_QUEUE_TTL_S = application.RTCM_TRANSPORT_TTL_MS / 1000

    def __init__(self, bind: str, port: int, metrics: Metrics | None = None) -> None:
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind((bind, port))
        self.socket.listen(self.MAX_CLIENTS)
        self.socket.setblocking(False)
        self.metrics = metrics or Metrics()
        self.clients: dict[socket.socket, deque[_QueuedRtcmOutput]] = {}

    def _accept(self) -> None:
        try:
            while True:
                client, _ = self.socket.accept()
                if len(self.clients) >= self.MAX_CLIENTS:
                    client.close()
                    self.metrics.add("rtcm_tcp_clients_rejected_limit")
                    continue
                client.setblocking(False)
                self.clients[client] = deque()
                self.metrics.add("rtcm_tcp_clients_connected")
        except BlockingIOError:
            return

    def _drop(self, client: socket.socket, reason: str) -> None:
        frames = self.clients.pop(client, ())
        pending = sum(frame.remaining for frame in frames)
        try:
            client.close()
        except OSError:
            pass
        self.metrics.add(f"rtcm_tcp_client_dropped_{reason}")
        self.metrics.add("rtcm_tcp_client_bytes_abandoned", pending)

    def _queued_bytes(self, frames: deque[_QueuedRtcmOutput]) -> int:
        return sum(frame.remaining for frame in frames)

    def flush(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._accept()
        for client, frames in list(self.clients.items()):
            if not frames:
                continue
            if now - frames[0].enqueued_at >= self.CLIENT_QUEUE_TTL_S:
                self._drop(client, "stale")
                continue
            pending = frames[0]
            try:
                sent = client.send(pending.raw[pending.offset :])
            except BlockingIOError:
                continue
            except OSError:
                self._drop(client, "socket_error")
                continue
            if sent <= 0:
                self._drop(client, "closed")
            else:
                pending.offset += sent
                if pending.offset == len(pending.raw):
                    frames.popleft()
                self.metrics.add("rtcm_tcp_bytes_sent", sent)
        self.metrics.set(
            "rtcm_tcp_client_queue_bytes",
            sum(self._queued_bytes(frames) for frames in self.clients.values()),
        )

    def publish(self, raw: bytes, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        self._accept()
        delivered = 0
        for client, frames in list(self.clients.items()):
            if frames and now - frames[0].enqueued_at >= self.CLIENT_QUEUE_TTL_S:
                self._drop(client, "stale")
                continue
            if (
                len(frames) >= self.MAX_CLIENT_QUEUE_FRAMES
                or self._queued_bytes(frames) + len(raw) > self.MAX_CLIENT_QUEUE_BYTES
            ):
                self._drop(client, "slow")
                continue
            frames.append(_QueuedRtcmOutput(raw, now))
            delivered += 1
            self.metrics.add("rtcm_tcp_bytes_queued", len(raw))
        self.flush(now)
        return delivered

    def close(self) -> None:
        for client in self.clients:
            client.close()
        self.socket.close()


class RobotService:
    """Reassemble RTCM from the radio and publish it to the output.

    With ``epoch_gate`` every output sees only complete MSM epochs (see
    :mod:`.epoch_gate`); without it each frame is published as it completes.
    The uplink window always sees every completed frame on arrival, because it
    tracks the base's bursts on air, not what reaches the receiver.
    """

    def __init__(
        self,
        transport: ModemTransport,
        output: TcpRtcmOutput,
        metrics: Metrics,
        control=None,
        epoch_gate: EpochGate | None = None,
    ) -> None:
        self.transport, self.output, self.metrics = transport, output, metrics
        self.control = control
        self.epoch_gate = epoch_gate
        self.reassembler = application.Reassembler()
        metrics.set("rtcm_epoch_gate_enabled", int(epoch_gate is not None))

    def step(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self.control is None:
            payloads = self.transport.tick()
        else:
            payloads = self.transport.tick(diagnostics_idle=self.control.idle)
            for payload in payloads:
                self.control.on_radio_packet(now, len(payload))
        for payload in payloads:
            try:
                frame = application.decode(payload)
            except application.ApplicationError:
                self.metrics.add("application_decode_failures")
                continue
            if frame.typ != application.RTCM_FRAGMENT:
                if self.epoch_gate is not None:
                    self.epoch_gate.note_frame(frame.sender_session, frame.message_id)
                if self.control is None or not self.control.on_frame(frame, now):
                    self.metrics.add("application_non_rtcm_frames")
                continue
            try:
                raw = self.reassembler.add(frame, now)
                self.metrics.add("rtcm_fragments_accepted")
            except application.ApplicationError:
                self.metrics.add("rtcm_fragments_rejected")
                continue
            if raw is not None:
                self.metrics.add("rtcm_frames_completed")
                if self.epoch_gate is None:
                    released = [raw]
                else:
                    released = self.epoch_gate.push(
                        raw,
                        now,
                        source_age_ms=frame.source_age_ms,
                        session=frame.sender_session,
                        message_id=frame.message_id,
                    )
                for item in released:
                    self._deliver(item)
                if self.control is not None:
                    self.control.on_rtcm_frame(raw, now)
        self.reassembler.expire(now)
        if self.epoch_gate is not None:
            self.epoch_gate.poll(now)
        self.output.flush()
        self.metrics.set("rtcm_reassembly_timeouts", self.reassembler.timeout_count)
        self.metrics.set("rtcm_reassembly_conflicts", self.reassembler.conflict_count)
        if self.control is not None:
            self.control.poll(now)

    def _deliver(self, raw: bytes) -> None:
        self.metrics.add("rtcm_frames_delivered")
        self.metrics.add("rtcm_output_bytes", len(raw))
        self.metrics.add("rtcm_tcp_clients_delivered", self.output.publish(raw))


@dataclass
class _QueuedRtcmOutput:
    raw: bytes
    enqueued_at: float
    offset: int = 0

    @property
    def remaining(self) -> int:
        return len(self.raw) - self.offset


@dataclass(frozen=True)
class _InputChunk:
    raw: bytes
    received_at: float
    generation: int = 0


def _input_chunks(config: dict[str, object], stopped: list[bool]):
    """Yield one ingress stream session.

    Reconnection deliberately lives in :class:`_InputPump`; this helper's EOF
    is a session boundary, not a process-lifetime boundary.
    """
    typ = config.get("type", "stdin")
    if typ == "stdin":
        while not stopped[0]:
            chunk = sys.stdin.buffer.read1(4096)
            if not chunk:
                return
            yield chunk
    if typ == "tcp":
        with closing(
            socket.create_connection((str(config["host"]), int(config["port"])))
        ) as source:
            source.settimeout(0.2)
            while not stopped[0]:
                try:
                    chunk = source.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    return
                yield chunk
        return
    if typ == "serial":
        import serial

        with serial.Serial(
            str(config["device"]), int(config.get("baudrate", 115200)), timeout=1
        ) as source:
            while not stopped[0]:
                if chunk := source.read(4096):
                    yield chunk
        return
    raise ValueError("rtcm.input.type must be stdin, tcp, or serial")


def _open_input_source(
    config: dict[str, object],
) -> tuple[object | None, Callable[[], bytes]]:
    """Open exactly one source session and return its non-buffering reader."""
    typ = config.get("type", "stdin")
    if typ == "stdin":
        return None, lambda: sys.stdin.buffer.read1(4096)
    if typ == "tcp":
        source = socket.create_connection((str(config["host"]), int(config["port"])))
        source.settimeout(0.2)
        return source, lambda: source.recv(4096)
    if typ == "serial":
        import serial

        source = serial.Serial(
            str(config["device"]), int(config.get("baudrate", 115200)), timeout=1
        )
        return source, lambda: source.read(4096)
    raise ValueError("rtcm.input.type must be stdin, tcp, or serial")


@dataclass(frozen=True)
class _InputSessionStarted:
    """Queue marker ensuring parser state cannot cross an ingress reconnect."""

    generation: int = 0


class _InputPump:
    """Reconnect blocking RTCM ingress while the modem loop stays responsive."""

    INITIAL_BACKOFF_SECONDS = 0.25
    MAX_BACKOFF_SECONDS = 5.0

    def __init__(
        self,
        config: dict[str, object],
        stopped: list[bool],
        metrics: Metrics | None = None,
        *,
        sleep=time.sleep,
        monotonic=time.monotonic,
    ) -> None:
        self.queue: Queue[_InputChunk | _InputSessionStarted | Exception | None] = (
            Queue(maxsize=64)
        )
        self.config, self.stopped = config, stopped
        self.metrics = metrics or Metrics()
        self._sleep, self._monotonic = sleep, monotonic
        self._lock = Lock()
        self._connected = False
        self._last_data_at: float | None = None
        self._generation = 0
        self.thread = Thread(target=self._read, daemon=True)
        self.metrics.set("rtcm_source_connected", 0)
        self.metrics.set("rtcm_source_last_data_age_ms", -1)

    def _set_connected(self, connected: bool) -> None:
        with self._lock:
            self._connected = connected
        self.metrics.set("rtcm_source_connected", int(connected))

    def tick_metrics(self, now: float | None = None) -> None:
        now = self._monotonic() if now is None else now
        with self._lock:
            last_data_at = self._last_data_at
        self.metrics.set(
            "rtcm_source_last_data_age_ms",
            -1 if last_data_at is None else max(0, int((now - last_data_at) * 1000)),
        )

    @property
    def current_generation(self) -> int:
        with self._lock:
            return self._generation

    def _next_generation(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    @contextmanager
    def generation_guard(self):
        """Linearize all queued work and sends against a session change."""
        with self._lock:
            yield self._generation

    def _put(self, item: _InputChunk | _InputSessionStarted | Exception | None) -> bool:
        """Do not let a full hand-off queue prevent a prompt shutdown."""
        while not self.stopped[0]:
            try:
                self.queue.put(item, timeout=0.1)
                return True
            except Full:
                continue
        return False

    def _discard_queued_input(self) -> tuple[int, int]:
        dropped_chunks = 0
        dropped_bytes = 0
        while True:
            try:
                dropped = self.queue.get_nowait()
            except Empty:
                break
            if isinstance(dropped, _InputChunk):
                dropped_chunks += 1
                dropped_bytes += len(dropped.raw)
        if dropped_chunks:
            self.metrics.add("rtcm_source_handoff_chunks_dropped", dropped_chunks)
            self.metrics.add("rtcm_source_handoff_bytes_dropped", dropped_bytes)
        return dropped_chunks, dropped_bytes

    def _start_input_session(self) -> bool:
        """Put the parser boundary ahead of any pending prior-session bytes."""
        generation = self._next_generation()
        dropped_chunks, _ = self._discard_queued_input()
        if dropped_chunks:
            self.metrics.add("rtcm_source_handoff_resets")
        return self._put(_InputSessionStarted(generation))

    def _put_fresh(self, chunk: bytes, received_at: float) -> bool:
        """Prefer current bytes and force a parser boundary after overflow."""
        generation = self.current_generation
        item = _InputChunk(chunk, received_at, generation)
        try:
            self.queue.put_nowait(item)
            return True
        except Full:
            pass

        generation = self._next_generation()
        item = _InputChunk(chunk, received_at, generation)
        self._discard_queued_input()
        self.metrics.add("rtcm_source_handoff_resets")
        # The reset marker must precede retained bytes. If a consumer already
        # took an old chunk, it will still encounter this boundary before the
        # new chunk, so bytes from the two stream regions cannot be spliced.
        self.queue.put_nowait(_InputSessionStarted(generation))
        self.queue.put_nowait(item)
        return True

    def _read(self) -> None:
        typ = self.config.get("type", "stdin")
        backoff = self.INITIAL_BACKOFF_SECONDS
        had_connection = False
        while not self.stopped[0]:
            source: object | None = None
            connected = False
            try:
                source, read = _open_input_source(self.config)
                connected = True
                self._set_connected(True)
                self.metrics.add("rtcm_source_connects")
                if had_connection:
                    self.metrics.add("rtcm_source_reconnects")
                had_connection = True
                if not self._start_input_session():
                    return
                while not self.stopped[0]:
                    try:
                        chunk = read()
                    except TimeoutError:
                        continue
                    if not chunk and typ == "serial":
                        # pyserial timeout is represented by b""; it is not a
                        # device disconnect and must not churn the USB port.
                        continue
                    if not chunk:
                        break
                    if self.stopped[0]:
                        return
                    received_at = self._monotonic()
                    with self._lock:
                        self._last_data_at = received_at
                    backoff = self.INITIAL_BACKOFF_SECONDS
                    if not self._put_fresh(chunk, received_at):
                        return
                # A clean EOF is a disconnect for reconnectable sources.
            except (OSError, RuntimeError) as exc:
                self.metrics.add(
                    "rtcm_source_read_failures"
                    if connected
                    else "rtcm_source_connect_failures"
                )
                LOG.warning("RTCM source unavailable: %s", exc)
            except ValueError as exc:
                # Bad static config cannot become healthy through reconnecting.
                self._put(exc)
                return
            finally:
                if connected:
                    self.metrics.add("rtcm_source_disconnects")
                self._set_connected(False)
                if source is not None:
                    try:
                        source.close()  # type: ignore[attr-defined]
                    except OSError:
                        pass

            if typ == "stdin":
                self._put(None)
                return
            if self.stopped[0]:
                return
            self._sleep(backoff)
            backoff = min(self.MAX_BACKOFF_SECONDS, backoff * 2)
        self._put(None)

    def start(self) -> None:
        self.thread.start()


def _load_secure_context(config: ServiceConfig, metrics: Metrics):
    """Load the OSCORE context; any doubt leaves commands disabled."""
    from .secure import ContextUnavailable, SecureContext

    try:
        context = SecureContext(config.commands.context_dir, config.role)
    except ContextUnavailable as exc:
        LOG.error("authenticated commands disabled: %s", exc)
        metrics.set("command_context_loaded", 0)
        return None
    metrics.set("command_context_loaded", 1)
    return context


def _run_base(
    config: ServiceConfig,
    metrics: Metrics,
    stopped: list[bool],
    transport_factory=ModemTransport,
    input_pump_factory=_InputPump,
    api: BaseApi | None = None,
) -> None:
    modem = transport_factory(
        config.modem.device,
        metrics,
        config.modem.baudrate,
        config.modem.reconnect_seconds,
    )
    modem.allowed_profiles = frozenset(config.radio_allowed_profiles)
    controller = None
    if config.commands.enabled:
        from .commands import BaseCommandController

        controller = BaseCommandController(
            _load_secure_context(config, metrics),
            config.commands.allow,
            config.commands.expiry_ms,
            metrics,
        )
    service = BaseService(config, modem, metrics, controller=controller)
    if api is not None:
        api.attach(service.status_document, service.link, controller)
    pump = input_pump_factory(config.rtcm_input, stopped, metrics)
    pump.start()
    source_done = False
    active_generation = pump.current_generation
    try:
        while not stopped[0]:
            try:
                item = pump.queue.get(timeout=0.02)
            except Empty:
                item = b""
            if isinstance(item, Exception):
                raise item
            if item is None:
                source_done = True
            # Every service step shares the producer's generation lock. A
            # reconnect therefore resets parser, queued frames, and unsent
            # fragments before any later idle iteration can send old work,
            # even if its reset marker is still waiting in the handoff queue.
            with pump.generation_guard() as current_generation:
                if current_generation != active_generation:
                    active_generation = current_generation
                    service.reset_source()
                    metrics.add("rtcm_source_parser_resets")
                if isinstance(item, _InputSessionStarted):
                    if item.generation != current_generation:
                        metrics.add("rtcm_source_handoff_markers_superseded")
                elif isinstance(item, _InputChunk):
                    if item.generation != current_generation:
                        metrics.add("rtcm_source_handoff_chunks_superseded")
                        metrics.add(
                            "rtcm_source_handoff_bytes_superseded", len(item.raw)
                        )
                    else:
                        service.ingest(item.raw, now=item.received_at)
                service.step()
            pump.tick_metrics()
            # stdin has finite input; reconnectable TCP/serial sources keep
            # their process alive across clean EOF and temporary outages.
            if (
                source_done
                and config.rtcm_input.get("type", "stdin") == "stdin"
                and service.idle
            ):
                break
    finally:
        modem.close()
        if controller is not None and controller.context is not None:
            controller.context.close()


def _run_robot(config: ServiceConfig, metrics: Metrics, stopped: list[bool]) -> None:
    output = config.rtcm_output
    if output.get("type", "tcp") != "tcp":
        raise ValueError("only rtcm.output.type=tcp is currently supported")
    publisher = TcpRtcmOutput(
        str(output.get("bind", "127.0.0.1")), int(output["port"]), metrics
    )
    modem = ModemTransport(
        config.modem.device,
        metrics,
        config.modem.baudrate,
        config.modem.reconnect_seconds,
    )
    modem.allowed_profiles = frozenset(config.radio_allowed_profiles)
    control, local, context = _robot_control(config, modem, metrics)
    epoch_gate = None
    if config.epoch_gate:
        epoch_gate = EpochGate(metrics)
    else:
        LOG.warning(
            "rtcm.epoch_gate disabled: epochs with missing constellations "
            "reach the GNSS receiver"
        )
    service = RobotService(
        modem, publisher, metrics, control=control, epoch_gate=epoch_gate
    )
    try:
        while not stopped[0]:
            service.step()
            time.sleep(0.002)
    finally:
        publisher.close()
        modem.close()
        if local is not None:
            local.close()
        if context is not None:
            context.close()


def _robot_control(config: ServiceConfig, transport, metrics: Metrics):
    """Build optional command/telemetry handling; failures leave RTCM intact."""
    if not (config.commands.enabled or config.telemetry.enabled):
        return None, None, None
    from .control_ipc import LocalControlServer
    from .robot_control import RobotControl

    try:
        local = LocalControlServer(config.control_socket, metrics)
    except (OSError, ValueError) as exc:
        LOG.error("robot control socket unavailable; RTCM only: %s", exc)
        return None, None, None
    handler = context = None
    if config.commands.enabled:
        from .commands import RobotCommandHandler

        context = _load_secure_context(config, metrics)
        handler = RobotCommandHandler(context, config.commands.allow, local, metrics)
    control = RobotControl(
        transport,
        metrics,
        handler=handler,
        local=local,
        telemetry_interval_s=config.telemetry.interval_s
        if config.telemetry.enabled
        else None,
    )
    return control, local, context


def _main(role: str) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    config = load(args.config)
    if config.role != role:
        raise SystemExit(f"config role is {config.role}, expected {role}")
    logging.basicConfig(
        level=config.logging_level, format="%(asctime)s %(levelname)s %(message)s"
    )
    metrics = Metrics()
    api = None
    if role == "base":
        api_enabled = (
            is_loopback_bind(config.metrics_bind) or config.api_allow_non_loopback
        )
        if not api_enabled:
            LOG.warning(
                "/v1 API disabled: metrics.bind %s is not loopback and "
                "api.allow_non_loopback is false",
                config.metrics_bind,
            )
        token = None
        if config.commands.enabled:
            token = load_or_create_api_token(config.api_token_file)
            if token is None:
                LOG.error("robot commands refused: no usable command API token")
        api = BaseApi(
            enabled=api_enabled,
            allow_any_host=config.api_allow_non_loopback,
            token=token,
        )
    server = serve_metrics(
        metrics, config.metrics_bind, config.metrics_port, role=config.role, api=api
    )
    stopped = [False]
    signal.signal(signal.SIGTERM, lambda *_: stopped.__setitem__(0, True))
    signal.signal(signal.SIGINT, lambda *_: stopped.__setitem__(0, True))
    try:
        if role == "base":
            _run_base(config, metrics, stopped, api=api)
        else:
            _run_robot(config, metrics, stopped)
    finally:
        server.shutdown()


def main_base() -> None:
    _main("base")


def main_robot() -> None:
    _main("robot")
