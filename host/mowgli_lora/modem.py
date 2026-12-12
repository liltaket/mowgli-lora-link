"""Resilient host transport with explicit stage counters and boot-id recovery."""

from __future__ import annotations

import logging
import random
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable

from tools.lora_usb import protocol
from tools.lora_usb.protocol import StreamDecoder

from .metrics import Metrics

LOG = logging.getLogger(__name__)


class ModemTransport:
    MAX_LATE_RADIO_RESULTS = 32
    LATE_RADIO_RESULT_TTL_S = 30.0
    #: Seconds between GET_AIRTIME polls on an idle link (governed modems).
    AIRTIME_POLL_S = 5.0
    #: Longest pause after the modem refused a send for airtime. The modem
    #: reports how long that packet must wait; a smaller packet may fit
    #: sooner, so the host asks again after at most this long.
    AIRTIME_HOLD_MAX_S = 5.0

    def __init__(
        self,
        device: str,
        metrics: Metrics,
        baudrate: int = 115200,
        reconnect_seconds: float = 1.0,
        serial_factory: Callable[..., object] | None = None,
        allowed_profiles: Iterable[int] | None = None,
    ) -> None:
        self.device, self.metrics = device, metrics
        self.baudrate, self.reconnect_seconds = baudrate, reconnect_seconds
        self._serial_factory = serial_factory
        self.serial: object | None = None
        self.decoder = StreamDecoder()
        self.session = random.randrange(1, 2**32)
        self.sequence = 0
        self.boot_id: int | None = None
        self.handshake_complete = False
        self.radio_ready = False
        #: Radio profile ids the host may transmit on. ``None`` disables the
        #: guard (tests and tools); the services always set it from
        #: ``radio.allowed_profiles``.
        self.allowed_profiles: frozenset[int] | None = (
            None if allowed_profiles is None else frozenset(allowed_profiles)
        )
        #: INFO ``profile_id`` / ``capabilities`` of the current session, and
        #: the RADIO_CONFIG fetched once after HELLO (``None`` until known).
        self.profile_id: int | None = None
        self.capabilities = 0
        self.radio_config: protocol.RadioConfig | None = None
        #: Latest AIRTIME report of a governed modem (``None`` until known).
        self.airtime: protocol.AirtimeStatus | None = None
        self._airtime_hold_until = 0.0
        self._last_airtime = 0.0
        self.pending: dict[int, tuple[int, float]] = {}
        self.received: deque[bytes] = deque()
        self._received_metadata: deque[tuple[float, float]] = deque()
        #: ``(rssi_dbm, snr_db)`` for each payload of the latest ``tick()``.
        self.last_rx_metadata: list[tuple[float, float]] = []
        self._tx_outcomes: deque[tuple[int, bool | None]] = deque()
        self._timed_out_radio: OrderedDict[int, float] = OrderedDict()
        self._next_attempt = 0.0
        self._last_diagnostics = 0.0
        self._last_radio_rx = 0.0
        self.metrics.set("modem_connected", 0)
        self.metrics.set("modem_handshake_complete", 0)
        self.metrics.set("modem_ready_for_send", 0)
        self.metrics.set("modem_radio_ready", 0)
        self.metrics.set("modem_profile_id", 0)
        self.metrics.set("modem_profile_blocked", 0)

    @property
    def profile_name(self) -> str | None:
        """Name of the profile INFO reported, or ``None`` before INFO."""
        if self.profile_id is None:
            return None
        return protocol.PROFILE_NAMES.get(self.profile_id, "unknown")

    @property
    def airtime_governed(self) -> bool:
        """The modem enforces a duty-cycle budget (CAP_AIRTIME_GOVERNOR)."""
        return bool(self.capabilities & protocol.CAP_AIRTIME_GOVERNOR)

    @property
    def governor_missing(self) -> bool:
        """INFO reported a duty-cycle-limited profile without a governor."""
        return (
            self.profile_id in protocol.DUTY_LIMITED_PROFILES
            and not self.airtime_governed
        )

    @property
    def profile_allowed(self) -> bool:
        """False once INFO reported a profile this host may not transmit on.

        That is a profile outside ``allowed_profiles``, or a duty-cycle-limited
        profile whose modem does not advertise an airtime governor. Before
        INFO the profile is unknown; ``ready_for_send`` is already false then
        because the handshake is incomplete.
        """
        if self.profile_id is None:
            return True
        if self.governor_missing:
            return False
        return self.allowed_profiles is None or self.profile_id in self.allowed_profiles

    @property
    def airtime_hold(self) -> bool:
        """The modem recently refused a send for airtime; wait before the next."""
        return time.monotonic() < self._airtime_hold_until

    @property
    def connected(self) -> bool:
        return self.serial is not None

    def _open(self) -> None:
        if self.serial is not None or time.monotonic() < self._next_attempt:
            return
        try:
            if self._serial_factory is None:
                import serial

                self.serial = serial.Serial(self.device, self.baudrate, timeout=0)
            else:
                self.serial = self._serial_factory(
                    self.device, self.baudrate, timeout=0
                )
            self.decoder = StreamDecoder()
            self.pending.clear()
            # Firmware keeps its last host session across a USB re-open. A
            # fresh host session avoids a stale firmware BUSY/pending window
            # wedging this new physical connection.
            self._begin_fresh_session()
            self.metrics.add("usb_reconnects")
            self.metrics.set("modem_connected", 1)
            self.metrics.set("modem_handshake_complete", 0)
            self._write(b"\0")
            self._send_hello()
        except (OSError, RuntimeError) as exc:
            self.metrics.add("usb_connect_failures")
            LOG.warning("modem open failed for %s: %s", self.device, exc)
            self._disconnect()

    def _disconnect(self) -> None:
        for sequence, (typ, _) in self.pending.items():
            if typ == protocol.RADIO_SEND:
                # A completed USB write only proves firmware accepted the
                # request bytes. If the device disappears before its terminal
                # response, the RF outcome is unknown and must never be
                # reported as a definite failure or retried automatically.
                self._tx_outcomes.append((sequence, None))
                self.metrics.add("radio_send_disconnect_uncertain")
        if self.serial is not None:
            try:
                self.serial.close()
            except OSError as exc:
                LOG.debug("modem close failed: %s", exc)
        self.serial = None
        self.pending.clear()
        self.received.clear()
        self._received_metadata.clear()
        self._timed_out_radio.clear()
        self.handshake_complete = False
        self.radio_ready = False
        self._forget_radio_identity()
        # These must change synchronously with a USB error: /healthz is often
        # the only signal systemd/supervisors have before the next reconnect.
        self.metrics.set("modem_connected", 0)
        self.metrics.set("modem_handshake_complete", 0)
        self.metrics.set("modem_ready_for_send", 0)
        self.metrics.set("modem_radio_ready", 0)
        self._next_attempt = time.monotonic() + self.reconnect_seconds

    def _write(self, raw: bytes) -> None:
        if self.serial is None:
            raise OSError("modem disconnected")
        try:
            offset = 0
            while offset < len(raw):
                written = self.serial.write(raw[offset:])
                if not written:
                    raise OSError("partial USB serial write")
                offset += written
                self.metrics.add("usb_bytes_written", written)
        except OSError:
            self.metrics.add("usb_write_failures")
            self._disconnect()
            raise

    def _next(self) -> int:
        self.sequence = 1 if self.sequence == 0xFFFFFFFF else self.sequence + 1
        return self.sequence

    def _begin_fresh_session(self) -> None:
        previous = self.session
        self.session = random.randrange(1, 2**32)
        if self.session == previous:
            self.session = 1 if previous == 0xFFFFFFFF else previous + 1
        self.sequence = 0
        self._timed_out_radio.clear()
        self.handshake_complete = False
        self.radio_ready = False
        self._last_radio_rx = 0.0
        self._forget_radio_identity()
        self.metrics.set("modem_handshake_complete", 0)
        self.metrics.set("modem_ready_for_send", 0)
        self.metrics.set("modem_radio_ready", 0)

    def _forget_radio_identity(self) -> None:
        self.profile_id = None
        self.capabilities = 0
        self.radio_config = None
        self.airtime = None
        self._airtime_hold_until = 0.0
        self._last_airtime = 0.0
        self.metrics.set("modem_profile_id", 0)
        self.metrics.set("modem_profile_blocked", 0)

    def _rotate_before_sequence_wrap(self) -> bool:
        if self.sequence != 0xFFFFFFFF:
            return False
        self.metrics.add("usb_session_rotations_sequence_wrap")
        self._restart_host_session("USB sequence wrapped")
        return True

    def _request(self, typ: int, payload: bytes = b"") -> int:
        if self.sequence == 0xFFFFFFFF:
            raise RuntimeError("rotate host session before issuing a request")
        sequence = self._next()
        self.metrics.add("usb_send_requests")
        self._write(protocol.encode_frame(typ, self.session, sequence, payload))
        self.pending[sequence] = (typ, time.monotonic())
        self.metrics.add("usb_send_accepted")
        return sequence

    def _send_hello(self) -> None:
        self._request(protocol.HELLO)

    def send_air(self, payload: bytes) -> int | None:
        if not self.profile_allowed:
            self.metrics.add("radio_send_blocked_profile_not_allowed")
            return None
        if self.airtime_hold:
            self.metrics.add("radio_send_airtime_hold")
            return None
        if not self.ready_for_send:
            self.metrics.add("radio_send_disconnected")
            return None
        if self._rotate_before_sequence_wrap():
            self.metrics.add("radio_send_session_rotated")
            return None
        self.metrics.add("application_frames_generated")
        self.metrics.add("lora_bytes_queued", len(payload))
        try:
            return self._request(protocol.RADIO_SEND, payload)
        except OSError:
            # _write already reset the USB state and queued outcomes for any
            # older request. This new request was never accepted by firmware.
            self.metrics.add("radio_send_usb_write_failures")
            return None

    @property
    def ready_for_send(self) -> bool:
        """Firmware accepts one command window; never overlap host requests."""
        return (
            self.connected
            and self.handshake_complete
            and self.radio_ready
            and self.profile_allowed
            and not self.pending
            and not self.airtime_hold
        )

    def take_tx_outcomes(self) -> list[tuple[int, bool | None]]:
        outcomes = list(self._tx_outcomes)
        self._tx_outcomes.clear()
        return outcomes

    def tick(self, *, diagnostics_idle: bool = True) -> list[bytes]:
        self.last_rx_metadata = []
        self._open()
        if self.serial is None:
            self.metrics.set("modem_ready_for_send", 0)
            return []
        try:
            raw = self.serial.read(4096)
        except OSError:
            self.metrics.add("usb_read_failures")
            self._disconnect()
            return []
        if raw:
            self.metrics.add("host_usb_bytes_received", len(raw))
        for frame in self.decoder.feed(raw):
            self.metrics.add("host_usb_frames_received")
            if frame.session != self.session:
                self.metrics.add("usb_wrong_session")
                continue
            if frame.msg_type == protocol.INFO:
                request = self.pending.get(frame.sequence)
                if request is None or request[0] != protocol.HELLO:
                    self.metrics.add("usb_unexpected_info")
                    continue
                if not self._handle_info(frame.payload):
                    self.metrics.add("hello_invalid_info")
                    self._restart_host_session("malformed INFO during HELLO")
                    continue
                self.pending.pop(frame.sequence)
                if not self._request_radio_config_if_advertised():
                    self._request_airtime_if_advertised()
            elif frame.msg_type == protocol.RADIO_CONFIG:
                request = self.pending.get(frame.sequence)
                if request is None or request[0] != protocol.GET_RADIO_CONFIG:
                    self.metrics.add("usb_unexpected_radio_config")
                    continue
                self.pending.pop(frame.sequence)
                self._handle_radio_config(frame.payload)
                self._request_airtime_if_advertised()
            elif frame.msg_type == protocol.AIRTIME:
                request = self.pending.get(frame.sequence)
                if request is None or request[0] != protocol.GET_AIRTIME:
                    self.metrics.add("usb_unexpected_airtime")
                    continue
                self.pending.pop(frame.sequence)
                self._handle_airtime(frame.payload)
            elif frame.msg_type == protocol.RADIO_TX_RESULT:
                request = self.pending.get(frame.sequence)
                if request is None and frame.sequence in self._timed_out_radio:
                    self._timed_out_radio.pop(frame.sequence)
                    try:
                        protocol.parse_tx_result(frame.payload)
                    except protocol.ProtocolError:
                        self.metrics.add("radio_tx_late_result_decode_failures")
                    else:
                        self.metrics.add("radio_tx_late_completed")
                    continue
                if request is None or request[0] != protocol.RADIO_SEND:
                    self.metrics.add("usb_unexpected_radio_tx_result")
                    continue
                try:
                    protocol.parse_tx_result(frame.payload)
                except protocol.ProtocolError:
                    self.pending.pop(frame.sequence)
                    self._tx_outcomes.append((frame.sequence, False))
                    self.metrics.add("radio_tx_result_decode_failures")
                    continue
                self.pending.pop(frame.sequence)
                self._tx_outcomes.append((frame.sequence, True))
                self.metrics.add("radio_tx_completed")
            elif frame.msg_type == protocol.RADIO_RX:
                self.metrics.add("radio_rx_received")
                self._last_radio_rx = time.monotonic()
                try:
                    _, _, rssi, snr, _, payload = protocol.parse_radio_rx(frame.payload)
                    self.received.append(payload)
                    self._received_metadata.append((rssi, snr))
                    self.metrics.add("rx_event_queued")
                    self.metrics.add("application_frames_decoded")
                except protocol.ProtocolError:
                    self.metrics.add("radio_rx_decode_failures")
            elif frame.msg_type == protocol.DIAGNOSTICS:
                request = self.pending.get(frame.sequence)
                if request is None or request[0] != protocol.GET_DIAGNOSTICS:
                    self.metrics.add("usb_unexpected_diagnostics")
                    continue
                self.pending.pop(frame.sequence)
                self._handle_diagnostics(frame.payload)
            elif frame.msg_type == protocol.ERROR:
                self._handle_error(frame.sequence, frame.payload)
        now = time.monotonic()
        self._expire_timed_out_radio(now)
        for sequence, (typ, started) in list(self.pending.items()):
            if now - started > 3.0:
                if typ == protocol.RADIO_SEND:
                    # The payload may already have gone over the air. Release
                    # the command window without retrying it and retain a
                    # bounded correlation tombstone for a late terminal
                    # response. A late result is observability only and must
                    # never complete a newer in-flight send.
                    self.pending.pop(sequence)
                    self._remember_timed_out_radio(sequence, now)
                    self._tx_outcomes.append((sequence, None))
                    self.metrics.add("radio_send_timeouts")
                    self.metrics.add("usb_response_timeouts")
                    continue
                self.pending.pop(sequence)
                if typ == protocol.GET_RADIO_CONFIG:
                    self.metrics.add("radio_config_timeouts")
                if typ == protocol.GET_AIRTIME:
                    self.metrics.add("airtime_timeouts")
                if typ == protocol.HELLO:
                    self.metrics.add("hello_timeouts")
                    self._restart_host_session("HELLO response timed out")
                    break
                self.metrics.add("usb_response_timeouts")
        if (
            self.handshake_complete
            and not self.pending
            and diagnostics_idle
            and now - self._last_radio_rx >= 1.0
        ):
            poll = None
            if (
                self.airtime_governed
                and now - self._last_airtime >= self.AIRTIME_POLL_S
            ):
                poll = protocol.GET_AIRTIME
            elif now - self._last_diagnostics >= 1.0:
                poll = protocol.GET_DIAGNOSTICS
            if poll is not None and not self._rotate_before_sequence_wrap():
                if poll == protocol.GET_AIRTIME:
                    self._last_airtime = now
                else:
                    self._last_diagnostics = now
                try:
                    self._request(poll)
                except OSError:
                    pass
        self.metrics.set("modem_connected", int(self.connected))
        self.metrics.set("modem_handshake_complete", int(self.handshake_complete))
        self.metrics.set("modem_ready_for_send", int(self.ready_for_send))
        if self.airtime_governed:
            self.metrics.set("modem_airtime_hold", int(self.airtime_hold))
        events = list(self.received)
        self.received.clear()
        self.last_rx_metadata = list(self._received_metadata)
        self._received_metadata.clear()
        return events

    def _remember_timed_out_radio(self, sequence: int, now: float) -> None:
        self._timed_out_radio[sequence] = now
        while len(self._timed_out_radio) > self.MAX_LATE_RADIO_RESULTS:
            self._timed_out_radio.popitem(last=False)
            self.metrics.add("radio_tx_timeout_tombstones_evicted")

    def _expire_timed_out_radio(self, now: float) -> None:
        while self._timed_out_radio:
            sequence, started = next(iter(self._timed_out_radio.items()))
            if now - started <= self.LATE_RADIO_RESULT_TTL_S:
                break
            self._timed_out_radio.pop(sequence)
            self.metrics.add("radio_tx_timeout_tombstones_expired")

    def _handle_error(self, sequence: int, payload: bytes) -> None:
        request = self.pending.get(sequence)
        if request is None:
            if sequence in self._timed_out_radio:
                try:
                    _, _, failed_type = protocol.parse_error(payload)
                except protocol.ProtocolError:
                    self.metrics.add("radio_tx_late_error_decode_failures")
                    return
                self._timed_out_radio.pop(sequence)
                if failed_type == protocol.RADIO_SEND:
                    self.metrics.add("radio_tx_late_errors")
                else:
                    self.metrics.add("radio_tx_late_error_type_mismatch")
                return
            self.metrics.add("usb_unexpected_error")
            return
        try:
            code, detail, failed_type = protocol.parse_error(payload)
        except protocol.ProtocolError:
            self.metrics.add("modem_error_decode_failures")
            return
        request_type = request[0]
        if failed_type != request_type:
            self.metrics.add("modem_error_type_mismatch")
            return
        self.pending.pop(sequence)
        if (
            request_type == protocol.RADIO_SEND
            and code == protocol.ERROR_CODE_AIRTIME_EXHAUSTED
        ):
            # The governor refused the send: nothing went on air and the modem
            # is healthy. Report a definite failure, keep the session and
            # pause sends for a while instead of hammering the modem.
            self._tx_outcomes.append((sequence, False))
            self.metrics.add("radio_send_airtime_refused")
            self._hold_for_airtime(detail)
            return
        self.metrics.add("modem_errors")
        if request_type == protocol.RADIO_SEND:
            self._tx_outcomes.append((sequence, False))
        if request_type == protocol.HELLO:
            self.metrics.add("hello_errors")
            self._restart_host_session("firmware rejected HELLO")
        elif code == protocol.ERROR_CODE_WRONG_SESSION and request_type in {
            protocol.GET_DIAGNOSTICS,
            protocol.GET_RADIO_CONFIG,
            protocol.GET_AIRTIME,
            protocol.RADIO_SEND,
        }:
            self.metrics.add("modem_wrong_session_recoveries")
            self._restart_host_session("modem rejected request for wrong session")

    def _restart_host_session(self, reason: str) -> None:
        for sequence, (typ, _) in self.pending.items():
            if typ == protocol.RADIO_SEND:
                self._tx_outcomes.append((sequence, False))
        self.pending.clear()
        self.received.clear()
        self._received_metadata.clear()
        self._begin_fresh_session()
        self.metrics.set("modem_handshake_complete", 0)
        self.metrics.set("modem_ready_for_send", 0)
        LOG.warning("host session reset: %s", reason)
        try:
            self._send_hello()
        except OSError:
            # A concurrent USB disappearance must leave the caller in its
            # normal reconnect loop rather than terminating the service.
            self.metrics.add("usb_session_reset_write_failures")

    def _handle_info(self, payload: bytes) -> bool:
        try:
            (
                _,
                boot_id,
                capabilities,
                _,
                radio_ready,
                profile_id,
                _,
            ) = protocol.parse_info(payload)
        except protocol.ProtocolError:
            self.metrics.add("info_decode_failures")
            return False
        if self.boot_id is not None and boot_id != self.boot_id:
            self.metrics.add("modem_boot_id_changes")
        self.boot_id = boot_id
        self.handshake_complete = True
        self.radio_ready = bool(radio_ready)
        self.profile_id = profile_id
        self.capabilities = capabilities
        self.radio_config = None
        blocked = not self.profile_allowed
        self.metrics.set("modem_profile_id", profile_id)
        self.metrics.set("modem_capabilities", capabilities)
        self.metrics.set("modem_profile_blocked", int(blocked))
        self.metrics.set("modem_airtime_governed", int(self.airtime_governed))
        if self.governor_missing:
            self.metrics.add("radio_profile_governor_missing")
            LOG.error(
                "modem radio profile %d has a duty-cycle limit but the modem does "
                "not advertise an airtime governor; this host will not transmit",
                profile_id,
            )
        elif blocked:
            self.metrics.add("radio_profile_not_allowed")
            LOG.error(
                "modem radio profile %d is not in radio.allowed_profiles %s; "
                "this host will not transmit",
                profile_id,
                sorted(self.allowed_profiles or ()),
            )
        self.metrics.set("modem_boot_id", boot_id)
        self.metrics.set("modem_radio_ready", int(self.radio_ready))
        self.metrics.set("modem_connected", 1)
        self.metrics.set("modem_handshake_complete", 1)
        return True

    def _request_radio_config_if_advertised(self) -> bool:
        """Fetch RADIO_CONFIG once per session, inside the one-command window."""
        if not self.capabilities & protocol.CAP_RADIO_CONFIG:
            return False
        try:
            self._request(protocol.GET_RADIO_CONFIG)
        except OSError:
            self.metrics.add("radio_config_request_write_failures")
        return True

    def _request_airtime_if_advertised(self) -> None:
        """Fetch AIRTIME after the session handshake of a governed modem."""
        if not self.airtime_governed or self.pending or self.serial is None:
            return
        self._last_airtime = time.monotonic()
        try:
            self._request(protocol.GET_AIRTIME)
        except OSError:
            self.metrics.add("airtime_request_write_failures")

    def _hold_for_airtime(self, retry_after_s: int) -> None:
        hold = min(max(retry_after_s, 1), self.AIRTIME_HOLD_MAX_S)
        self._airtime_hold_until = time.monotonic() + hold
        self.metrics.set("modem_airtime_retry_after_s", max(retry_after_s, 0))
        self.metrics.set("modem_airtime_hold", 1)
        # Refresh the budget report at the next idle tick.
        self._last_airtime = 0.0

    def _handle_airtime(self, payload: bytes) -> None:
        try:
            status = protocol.parse_airtime(payload)
        except protocol.ProtocolError:
            self.metrics.add("airtime_decode_failures")
            return
        self.airtime = status
        for name, value in (
            ("modem_airtime_limit_ms", status.limit_ms),
            ("modem_airtime_budget_ms", status.budget_ms),
            ("modem_airtime_used_ms", status.used_ms),
            ("modem_airtime_remaining_ms", status.remaining_ms),
            ("modem_airtime_warmup_remaining_ms", status.warmup_remaining_ms),
            ("modem_airtime_refused", status.refused),
            ("modem_airtime_overruns", status.overruns),
            ("modem_airtime_charged_total_ms", status.charged_total_ms),
        ):
            self.metrics.set(name, value)
        if status.ledger_state is not None:
            for name, value in (
                ("modem_airtime_ledger_state", status.ledger_state),
                ("modem_airtime_ledger_reservation_ms", status.ledger_reservation_ms),
                ("modem_airtime_ledger_writes", status.ledger_writes),
                ("modem_airtime_ledger_write_failures", status.ledger_write_failures),
            ):
                self.metrics.set(name, value)

    def _handle_radio_config(self, payload: bytes) -> None:
        try:
            config = protocol.parse_radio_config(payload)
        except protocol.ProtocolError:
            self.metrics.add("radio_config_decode_failures")
            return
        self.radio_config = config
        self.metrics.set("radio_frequency_hz", config.frequency_hz)
        self.metrics.set("radio_bandwidth_hz", config.bandwidth_hz)
        self.metrics.set("radio_spreading_factor", config.spreading_factor)
        self.metrics.set("radio_tx_power_dbm", config.tx_power_dbm)
        self.metrics.set("radio_antenna_gain_cdbi", config.antenna_gain_cdbi)
        self.metrics.set("radio_cable_loss_cdb", config.cable_loss_cdb)
        self.metrics.set("radio_erp_cdbm", config.erp_cdbm)

    def _handle_diagnostics(self, payload: bytes) -> None:
        try:
            values = protocol.parse_diagnostics(payload)
        except protocol.ProtocolError:
            self.metrics.add("diagnostics_decode_failures")
            return
        for name, value in zip(
            (
                "modem_usb_frames",
                "modem_usb_accepted",
                "modem_send_accepted",
                "modem_tx_started",
                "modem_tx_completed",
                "modem_radio_rx_received",
                "modem_rx_event_queued",
                "modem_rx_event_written_usb",
                "modem_event_drops",
                "modem_event_queue_depth",
            ),
            values,
            strict=True,
        ):
            self.metrics.set(name, value)

    def close(self) -> None:
        self._disconnect()
        self.metrics.set("modem_connected", 0)
