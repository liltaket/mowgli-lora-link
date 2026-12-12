"""Robot-side uplink: ACKs, freshness challenges and telemetry v2.

The link is half-duplex. The robot therefore transmits only in the quiet
window after the base's RTCM burst: once a received fragment completes an MSM
frame whose multiple-message bit is 0, or once no base packet has arrived for
120 ms. ACKs go first, then a due challenge, then the latest telemetry sample.
"""

from __future__ import annotations

import math

from tools.lora_usb import application

from .metrics import Metrics

MSM_FIRST_TYPE, MSM_LAST_TYPE = 1071, 1137


def msm_multiple_message_bit(raw: bytes) -> int | None:
    """Return RTCM DF393 for a structurally complete MSM frame, else ``None``.

    The MSM header is DF002 (12 bits), DF003 (12), a 30-bit epoch time
    (GLONASS: 3-bit day plus 27-bit time) and then DF393, i.e. payload bit 54.
    Deliberately self-contained; ``rtcm.py`` gains an equivalent helper in a
    parallel change and the two should be deduplicated.
    """
    if len(raw) < 13 or raw[0] != 0xD3 or raw[1] & 0xFC:
        return None
    payload_length = ((raw[1] & 0x03) << 8) | raw[2]
    if payload_length < 7 or len(raw) != payload_length + 6:
        return None
    message_type = int.from_bytes(raw[3:5], "big") >> 4
    if not MSM_FIRST_TYPE <= message_type <= MSM_LAST_TYPE:
        return None
    if not 1 <= message_type % 10 <= 7:
        return None
    return (raw[9] >> 1) & 1


class UplinkWindow:
    QUIET_S = 0.120

    def __init__(self, quiet_s: float = QUIET_S) -> None:
        self.quiet_s = quiet_s
        self.last_rx_at: float | None = None
        self.burst_end_at: float | None = None

    def on_base_packet(self, now: float) -> None:
        self.last_rx_at = now

    def on_rtcm_frame(self, raw: bytes, now: float) -> None:
        if msm_multiple_message_bit(raw) == 0:
            self.burst_end_at = now

    def is_open(self, now: float) -> bool:
        if self.last_rx_at is None:
            return True
        if self.burst_end_at is not None and self.burst_end_at >= self.last_rx_at:
            return True
        return now - self.last_rx_at >= self.quiet_s


class RobotControl:
    """Optional robot-service extension; RTCM handling never depends on it."""

    def __init__(
        self,
        transport,
        metrics: Metrics,
        *,
        handler=None,
        local=None,
        telemetry_interval_s: float | None = None,
        window: UplinkWindow | None = None,
    ) -> None:
        self.transport, self.metrics = transport, metrics
        self.handler, self.local = handler, local
        self.telemetry_interval_s = telemetry_interval_s
        self.window = window or UplinkWindow()
        self.session = transport.session
        self.message_id = 0
        self.in_flight: tuple[int, str] | None = None
        self._next_telemetry = -math.inf
        self._deferring = False

    def on_radio_packet(self, now: float) -> None:
        self.window.on_base_packet(now)

    def on_rtcm_frame(self, raw: bytes, now: float) -> None:
        self.window.on_rtcm_frame(raw, now)

    def on_frame(self, frame: application.Frame, now: float) -> bool:
        if frame.typ != application.SECURE_REQUEST:
            return False
        if self.handler is None:
            self.metrics.add("command_requests_ignored_disabled")
        else:
            self.handler.handle_request(frame.body, now)
        return True

    @property
    def idle(self) -> bool:
        return self.in_flight is None and not (
            self.handler is not None and self.handler.responses
        )

    def _telemetry_due(self, now: float):
        if (
            self.telemetry_interval_s is None
            or self.local is None
            or now < self._next_telemetry
        ):
            return None
        return self.local.telemetry(now)

    def _next_packet(self, now: float):
        if self.handler is not None and self.handler.responses:
            return application.SECURE_RESPONSE, self.handler.responses[0][1], "ack", 0
        if self.handler is not None:
            challenge = self.handler.challenge_body(now)
            if challenge is not None:
                value, body = challenge
                return application.CHALLENGE, body, ("challenge", value), 0
        telemetry = self._telemetry_due(now)
        if telemetry is not None:
            sample, age_s = telemetry
            body = application.encode_telemetry_v2(sample)
            return application.TELEMETRY_V2, body, "telemetry", int(age_s * 1000)
        return None

    def poll(self, now: float) -> None:
        if self.local is not None:
            self.local.poll(now)
        if self.handler is not None:
            self.handler.poll(now)
        for sequence, completed in self.transport.take_tx_outcomes():
            if self.in_flight is not None and sequence == self.in_flight[0]:
                kind = self.in_flight[1]
                state = {True: "completed", False: "failed"}.get(completed, "uncertain")
                self.metrics.add(f"uplink_{kind}_tx_{state}")
                self.in_flight = None
            else:
                self.metrics.add("uplink_tx_unexpected_outcomes")
        if self.transport.session != self.session:
            self.session, self.message_id = self.transport.session, 0
            self.in_flight = None
        if self.in_flight is not None or not self.transport.ready_for_send:
            return
        packet = self._next_packet(now)
        if packet is None:
            return
        if not self.window.is_open(now):
            if not self._deferring:
                self._deferring = True
                self.metrics.add("uplink_window_deferrals")
            return
        self._deferring = False
        typ, body, kind, age_ms = packet
        self.message_id = 1 if self.message_id == 0xFFFFFFFF else self.message_id + 1
        encoded = application.encode(
            application.Frame(typ, self.session, self.message_id, age_ms, body)
        )
        sequence = self.transport.send_air(encoded)
        if sequence is None:
            self.metrics.add("uplink_send_rejected")
            return
        if kind == "ack":
            self.handler.responses.popleft()
        elif kind == "telemetry":
            self._next_telemetry = now + self.telemetry_interval_s
        else:
            kind, value = kind
            self.handler.challenge_sent(value, now)
        self.in_flight = (sequence, kind)
        self.metrics.add(f"uplink_{kind}_sent")
