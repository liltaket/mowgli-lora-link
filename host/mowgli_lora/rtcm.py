"""Incremental, self-healing RTCM3 stream parser."""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass

from tools.lora_usb.application import rtcm_type, valid_rtcm3

MAX_RTCM3_PAYLOAD = 1023


@dataclass(frozen=True)
class RtcmFrame:
    raw: bytes
    message_type: int
    received_at: float


class RtcmStreamParser:
    """Resynchronises at every D3 byte; invalid candidates never poison later input."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.stats: Counter[str] = Counter()
        self.message_types: Counter[int] = Counter()

    def reset(self) -> None:
        """Discard a partial stream after its underlying source changed.

        A TCP/USB reconnect is a stream boundary.  Keeping a partial RTCM
        frame from before that boundary could splice two unrelated sessions
        together, so retain the cumulative observability counters but never
        retain buffered bytes.
        """
        self.buffer.clear()
        self.stats["stream_resets"] += 1

    def feed(self, chunk: bytes, received_at: float | None = None) -> list[RtcmFrame]:
        now = time.monotonic() if received_at is None else received_at
        self.stats["input_bytes"] += len(chunk)
        self.buffer.extend(chunk)
        output: list[RtcmFrame] = []
        while self.buffer:
            start = self.buffer.find(0xD3)
            if start < 0:
                self.stats["garbage_bytes"] += len(self.buffer)
                self.buffer.clear()
                break
            if start:
                self.stats["garbage_bytes"] += start
                del self.buffer[:start]
            if len(self.buffer) < 3:
                break
            if self.buffer[1] & 0xFC:
                self.stats["header_failures"] += 1
                del self.buffer[0]
                continue
            length = ((self.buffer[1] & 3) << 8) | self.buffer[2]
            if length > MAX_RTCM3_PAYLOAD:
                self.stats["length_failures"] += 1
                del self.buffer[0]
                continue
            total = length + 6
            if len(self.buffer) < total:
                break
            raw = bytes(self.buffer[:total])
            del self.buffer[:total]
            if not valid_rtcm3(raw):
                self.stats["crc_failures"] += 1
                # Preserve potential D3 bytes inside a corrupt candidate.
                self.buffer[:0] = raw[1:]
                continue
            typ = rtcm_type(raw)
            self.stats["frames"] += 1
            self.stats["frame_bytes"] += len(raw)
            self.message_types[typ] += 1
            output.append(RtcmFrame(raw, typ, now))
        return output


# ---------------------------------------------------------------------------
# MSM header parsing and end-of-epoch detection
# ---------------------------------------------------------------------------
#
# Field layout: RTCM 10403.x (3 and later), Multiple Signal Messages.  Every
# MSM1..MSM7 payload starts with the same 169-bit header:
#
#   DF002 message number            12 bits
#   DF003 reference station ID      12 bits
#   epoch time                      30 bits  (DF004 GPS TOW ms, DF248 Galileo
#                                   TOW ms, DF427 BeiDou TOW ms, DF428 QZSS
#                                   TOW ms; GLONASS DF034 = 3-bit day of week
#                                   + 27-bit time of day in ms)
#   DF393 multiple message bit       1 bit   (1 = more MSMs follow for the same
#                                   epoch and station, 0 = last of the epoch)
#   DF409 IODS                       3 bits
#   reserved                         7 bits
#   DF411 clock steering             2 bits
#   DF412 external clock             2 bits
#   DF417 divergence-free smoothing  1 bit
#   DF418 smoothing interval         3 bits
#   DF394 satellite mask            64 bits
#   DF395 signal mask               32 bits
#
# The standard itself is not freely available.  The layout above is the one
# used by the open-source RTKLIB decoder (``decode_msm_head`` in rtcm3.c) and
# agrees with the 169-bit header size that ``tools.lora_usb.rf_budget`` uses to
# reproduce the frame sizes of a live receiver.

MSM_HEADER_BITS = 169
MSM_HEADER_BYTES = (MSM_HEADER_BITS + 7) // 8

#: First message number of each constellation's MSM block minus one, i.e. MSM1
#: is ``base + 1`` and MSM7 is ``base + 7``.
MSM_CONSTELLATION_BASE = {
    1070: "GPS",
    1080: "GLONASS",
    1090: "Galileo",
    1100: "SBAS",
    1110: "QZSS",
    1120: "BeiDou",
    1130: "NavIC",
}


def msm_constellation_level(message_type: int) -> tuple[str, int] | None:
    """Return ``(constellation, MSM level)`` for an MSM message number."""
    base, level = message_type - message_type % 10, message_type % 10
    if base in MSM_CONSTELLATION_BASE and 1 <= level <= 7:
        return MSM_CONSTELLATION_BASE[base], level
    return None


@dataclass(frozen=True)
class MsmHeader:
    message_type: int
    constellation: str
    level: int
    station_id: int
    #: Raw 30-bit epoch field.  For GLONASS it holds day-of-week and time of
    #: day; use ``epoch_ms`` for the 27-bit time of day.
    epoch_raw: int
    #: Milliseconds in the constellation's own time scale: time of week for
    #: GPS/Galileo/BeiDou/QZSS/SBAS/NavIC, time of day for GLONASS.
    epoch_ms: int
    glonass_day_of_week: int | None
    multiple_message: bool
    iods: int
    satellites: int
    signals: int


def parse_msm_header(raw: bytes) -> MsmHeader | None:
    """Parse a complete, already CRC-validated RTCM3 frame's MSM header.

    Returns ``None`` for non-MSM messages and for frames too short to carry a
    header.  It never raises on arbitrary payload bits.
    """
    if len(raw) < 3 + MSM_HEADER_BYTES + 3:
        return None
    payload = raw[3:-3]
    if len(payload) < MSM_HEADER_BYTES:
        return None
    word = int.from_bytes(payload[:MSM_HEADER_BYTES], "big")
    total = MSM_HEADER_BYTES * 8

    def field(offset: int, width: int) -> int:
        return (word >> (total - offset - width)) & ((1 << width) - 1)

    message_type = field(0, 12)
    kind = msm_constellation_level(message_type)
    if kind is None:
        return None
    constellation, level = kind
    epoch_raw = field(24, 30)
    is_glonass = constellation == "GLONASS"
    return MsmHeader(
        message_type=message_type,
        constellation=constellation,
        level=level,
        station_id=field(12, 12),
        epoch_raw=epoch_raw,
        epoch_ms=epoch_raw & 0x7FFFFFF if is_glonass else epoch_raw,
        glonass_day_of_week=(epoch_raw >> 27) if is_glonass else None,
        multiple_message=bool(field(54, 1)),
        iods=field(55, 3),
        satellites=field(73, 64).bit_count(),
        signals=field(137, 32).bit_count(),
    )


#: GPS time minus UTC, to place GLONASS epochs (GLONASS time is UTC + 3 h) on
#: the GPS grid.  18 s since 2017; a new leap second would need it changed.
GPS_UTC_LEAP_SECONDS = 18
_DAY_MS = 86_400_000
#: What to add to a constellation's epoch time to get GPS time.  BeiDou time is
#: 14 s behind GPS; the others not listed use GPS time.
_TO_GPS_MS = {
    "BeiDou": 14_000,
    "GLONASS": -3 * 3_600_000 + GPS_UTC_LEAP_SECONDS * 1000,
}


def gps_time_of_day_ms(header: MsmHeader) -> int:
    """The header's epoch as milliseconds into the GPS day.

    One receiver epoch gives the same value for every constellation.
    """
    return (header.epoch_ms + _TO_GPS_MS.get(header.constellation, 0)) % _DAY_MS


@dataclass(frozen=True)
class EpochBurst:
    """One receiver epoch's MSM burst as seen on the source stream."""

    station_id: int
    first_at: float
    last_at: float
    message_types: tuple[int, ...]
    #: ``mmb`` (last MSM had the multiple-message bit clear), ``next_epoch``
    #: (a constellation repeated, or the station changed, before any clear
    #: bit), or ``timeout`` (``poll`` found the stream idle).
    closed_by: str

    @property
    def duration_s(self) -> float:
        return self.last_at - self.first_at


class EpochTracker:
    """Detect when an epoch's MSM burst is complete.

    Primary rule: an MSM whose multiple-message bit is clear ends the burst.
    Receivers that never clear the bit (or whose last message was removed
    before this point) are handled by two fallbacks: a repeated constellation or
    a station change starts a new burst and closes the old one, and ``poll``
    closes a burst that has been silent for ``idle_timeout_s``.  Epoch times are
    not compared across constellations: GPS, BeiDou and GLONASS use different
    time scales and offsets.  Feed it the unfiltered source stream.
    """

    def __init__(self, idle_timeout_s: float = 0.3) -> None:
        self.idle_timeout_s = idle_timeout_s
        self._station: int | None = None
        self._first_at = 0.0
        self._last_at = 0.0
        self._types: list[int] = []
        self._constellations: set[str] = set()

    @property
    def open(self) -> bool:
        return bool(self._types)

    def _close(self, reason: str) -> EpochBurst:
        burst = EpochBurst(
            self._station if self._station is not None else 0,
            self._first_at,
            self._last_at,
            tuple(self._types),
            reason,
        )
        self._station = None
        self._types = []
        self._constellations = set()
        return burst

    def observe(self, frame: RtcmFrame) -> list[EpochBurst]:
        """Account for one source frame; return any bursts that just ended."""
        header = parse_msm_header(frame.raw)
        if header is None:
            return []
        done: list[EpochBurst] = []
        if self._types and (
            header.constellation in self._constellations
            or header.station_id != self._station
        ):
            done.append(self._close("next_epoch"))
        if not self._types:
            self._station = header.station_id
            self._first_at = frame.received_at
        self._last_at = frame.received_at
        self._types.append(header.message_type)
        self._constellations.add(header.constellation)
        if not header.multiple_message:
            done.append(self._close("mmb"))
        return done

    def poll(self, now: float) -> EpochBurst | None:
        if self._types and now - self._last_at >= self.idle_timeout_s:
            return self._close("timeout")
        return None
