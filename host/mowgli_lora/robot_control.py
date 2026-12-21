"""Robot-side uplink: ACKs, freshness challenges and telemetry v2.

The link is half-duplex. The robot therefore transmits only in the quiet
window after the base's RTCM burst: once a received fragment completes an MSM
frame whose multiple-message bit is 0, or once no base packet has arrived for
longer than one packet takes on the modem's radio profile
(``profiles.LinkTiming``, 120 ms at SF5/BW250). It also keeps clear of the next
burst, whose start it predicts from the previous ones, because it cannot hear a
packet that has only begun. ACKs go first, then a due challenge, then the
latest telemetry sample.
"""

from __future__ import annotations

import math
import statistics
from collections import deque

from tools.lora_usb import application
from tools.lora_usb.profiles import (
    DEFAULT_LINK_TIMING,
    LinkTiming,
    link_timing_for,
)

from .metrics import Metrics
from .rtcm import parse_msm_header


def msm_multiple_message_bit(raw: bytes) -> int | None:
    """Return RTCM DF393 for a structurally complete MSM frame, else ``None``.

    The length check guards against a truncated frame; the header itself is
    parsed by :func:`rtcm.parse_msm_header`, the base-side epoch tracker's
    parser, so both ends read the multiple-message bit the same way.
    """
    if len(raw) < 13 or raw[0] != 0xD3 or raw[1] & 0xFC:
        return None
    payload_length = ((raw[1] & 0x03) << 8) | raw[2]
    if len(raw) != payload_length + 6:
        return None
    header = parse_msm_header(raw)
    return None if header is None else int(header.multiple_message)


class UplinkWindow:
    #: Allowance for jitter in the base's burst start: receiver output and hosts.
    GUARD_S = 0.050
    #: Burst starts are trusted for this many epochs after the last complete one.
    PREDICT_EPOCHS = 5

    def __init__(self, timing: LinkTiming = DEFAULT_LINK_TIMING) -> None:
        self.timing = timing
        self.last_rx_at: float | None = None
        self.burst_end_at: float | None = None
        self._burst_start: float | None = None
        self._epoch_start: float | None = None
        # The median of five ignores an epoch whose first packet was lost.
        self._intervals: deque[float] = deque(maxlen=5)

    def on_base_packet(self, now: float, size: int) -> None:
        """A base packet of ``size`` application bytes has just been received."""
        start = now - self.timing.airtime_s(size)
        if self._burst_over(start):
            self._burst_start = start
        self.last_rx_at = now

    def on_rtcm_frame(self, raw: bytes, now: float) -> None:
        if msm_multiple_message_bit(raw) != 0:
            return
        self.burst_end_at = now
        if self._burst_start is not None:
            if self._epoch_start is not None:
                self._intervals.append(self._burst_start - self._epoch_start)
            self._epoch_start, self._burst_start = self._burst_start, None

    def _burst_over(self, now: float) -> bool:
        if self.last_rx_at is None:
            return True
        if self.burst_end_at is not None and self.burst_end_at >= self.last_rx_at:
            return True
        return now - self.last_rx_at >= self.timing.uplink_quiet_s

    def _next_burst_near(self, now: float, size: int) -> bool:
        if len(self._intervals) < 3:
            return False
        interval = statistics.median(self._intervals)
        since = now - self._epoch_start
        if since > self.PREDICT_EPOCHS * interval:
            return False
        phase = since % interval
        if phase > interval - self.timing.airtime_s(size) - self.GUARD_S:
            return True
        # An expected burst has begun but its first packet has not been heard.
        return self.last_rx_at < now - phase and (
            phase < self.timing.uplink_quiet_s + self.GUARD_S
        )

    def is_open(self, now: float, size: int) -> bool:
        """Whether a packet of ``size`` application bytes may start now."""
        if not self._burst_over(now):
            return False
        # Right after a burst there is always room, however long bursts are.
        if self.burst_end_at is not None and (
            self.burst_end_at >= self.last_rx_at
            and now - self.burst_end_at < self.timing.uplink_quiet_s
        ):
            return True
        return not self._next_burst_near(now, size)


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
        self._profile_id: int | None = None

    def _follow_profile(self) -> None:
        profile_id = getattr(self.transport, "profile_id", None)
        if profile_id is not None and profile_id != self._profile_id:
            self._profile_id = profile_id
            self.window.timing = link_timing_for(profile_id)

    def on_radio_packet(self, now: float, size: int) -> None:
        self.window.on_base_packet(now, size)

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
        self._follow_profile()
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
        typ, body, kind, age_ms = packet
        size = application.HEADER_SIZE + len(body) + application.CRC_SIZE
        if not self.window.is_open(now, size):
            if not self._deferring:
                self._deferring = True
                self.metrics.add("uplink_window_deferrals")
            return
        self._deferring = False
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
