"""Link/range probe: sequenced probe packets, per-packet RSSI/SNR, optional track.

``tx`` mode sends probe payloads at a fixed rate and size (default: the size of
a full RTCM fragment, 200 application bytes, 218 bytes on air).  ``rx`` mode
logs every received probe with its sequence, RSSI, SNR and size, computes
rolling packet error rate, RSSI/SNR percentiles and the longest loss burst, and
can attach an NMEA position (serial port or TCP) to each packet so a walk test
produces a track with link quality per position.  ``both`` runs one modem on
each side from a single host.

Safety: the tool transmits only while the modem reports INFO profile_id 2 or 3
(band P).  Profile 1, the legacy 868.3 MHz bench profile, needs
``--allow-legacy-profile`` and is then limited to 60 s.  A duration is always
required for transmission.  Probe traffic is not a compliance test; it measures
the link, not e.r.p.  See docs/HIL_RUNBOOK.md and docs/ANTENNA_AND_RANGE.md.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import csv
import json
import math
import socket
import struct
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import profiles
from .airtime import RADIO_OVERHEAD_BYTES
from .protocol import RADIO_RX, crc16, parse_radio_rx

PROBE_MAGIC = b"MRP"
PROBE_VERSION = 1
#: ``magic[3], version:u8, run_id:u32, seq:u32, planned:u32, interval_ms:u16``.
_HEADER = struct.Struct(">3sBIIIH")
MIN_PROBE_SIZE = _HEADER.size + 2
#: Application payload of a full RTCM fragment (174 data bytes + 26 framing).
DEFAULT_PROBE_SIZE = 200
MAX_PROBE_SIZE = 200
LEGACY_MAX_DURATION_S = 60.0
#: Total transmit time one legacy run may use: well inside the 36 s per hour
#: that a 1 % duty cycle at 868.3 MHz allows (PTSFS 2025:1 section 141).
LEGACY_MAX_AIRTIME_S = 10.0
#: Host transaction time per packet beyond airtime (docs/TEST_RESULTS.md).
HOST_OVERHEAD_S = 0.013


class ProbeError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Probe payloads
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    run_id: int
    sequence: int
    planned: int
    interval_ms: int
    size: int


def encode_probe(
    run_id: int, sequence: int, planned: int, interval_ms: int, size: int
) -> bytes:
    """Deterministic payload of exactly ``size`` bytes, CRC16 protected."""
    if not MIN_PROBE_SIZE <= size <= MAX_PROBE_SIZE:
        raise ProbeError(f"probe size must be {MIN_PROBE_SIZE}..{MAX_PROBE_SIZE}")
    if not 0 <= interval_ms <= 0xFFFF:
        raise ProbeError("interval does not fit 16 bits")
    head = _HEADER.pack(
        PROBE_MAGIC, PROBE_VERSION, run_id, sequence, planned, interval_ms
    )
    filler = bytes((sequence * 31 + i * 7) & 0xFF for i in range(size - len(head) - 2))
    body = head + filler
    return body + struct.pack(">H", crc16(body))


def decode_probe(payload: bytes) -> Probe | None:
    """Return the probe, or ``None`` for foreign or corrupted payloads."""
    if len(payload) < MIN_PROBE_SIZE or payload[:3] != PROBE_MAGIC:
        return None
    if crc16(payload[:-2]) != struct.unpack(">H", payload[-2:])[0]:
        return None
    _, version, run_id, sequence, planned, interval_ms = _HEADER.unpack_from(payload)
    if version != PROBE_VERSION:
        return None
    return Probe(run_id, sequence, planned, interval_ms, len(payload))


# ---------------------------------------------------------------------------
# Statistics (pure)
# ---------------------------------------------------------------------------


def percentile(values: Iterable[float], q: float) -> float | None:
    """Linear-interpolated percentile, ``q`` in 0..100; ``None`` if empty."""
    data = sorted(values)
    if not data:
        return None
    if len(data) == 1:
        return data[0]
    rank = (len(data) - 1) * q / 100.0
    low = math.floor(rank)
    high = min(low + 1, len(data) - 1)
    return data[low] + (data[high] - data[low]) * (rank - low)


def summarize(values: Iterable[float]) -> dict[str, float | None]:
    data = list(values)
    return {
        "min": min(data) if data else None,
        "p5": percentile(data, 5),
        "p50": percentile(data, 50),
        "p95": percentile(data, 95),
        "max": max(data) if data else None,
    }


@dataclass(frozen=True)
class RxRecord:
    time_s: float
    sequence: int
    rssi_dbm: float
    snr_db: float
    size: int


@dataclass
class ProbeStats:
    """Per-run receive statistics keyed on probe sequence numbers."""

    window: int = 100
    run_id: int | None = None
    planned: int = 0
    interval_ms: int = 0
    records: list[RxRecord] = field(default_factory=list)
    duplicates: int = 0
    foreign: int = 0
    other_runs: int = 0
    #: Count losses from this sequence on (set to 1 when this process also
    #: transmits, otherwise the first received packet is the origin).
    first_sequence: int | None = None
    _seen: set[int] = field(default_factory=set)

    def add_foreign(self) -> None:
        self.foreign += 1

    def add(self, probe: Probe, time_s: float, rssi: float, snr: float) -> bool:
        """Account for a decoded probe.  Returns False if it was not counted."""
        if self.run_id is None:
            self.run_id, self.planned = probe.run_id, probe.planned
            self.interval_ms = probe.interval_ms
        elif probe.run_id != self.run_id:
            self.other_runs += 1
            return False
        if probe.sequence in self._seen:
            self.duplicates += 1
            return False
        self._seen.add(probe.sequence)
        self.records.append(RxRecord(time_s, probe.sequence, rssi, snr, probe.size))
        return True

    @property
    def received(self) -> int:
        return len(self.records)

    @property
    def highest(self) -> int | None:
        return max(self._seen) if self._seen else None

    @property
    def lowest(self) -> int | None:
        return min(self._seen) if self._seen else None

    def _origin(self) -> int | None:
        if self.first_sequence is not None:
            return self.first_sequence
        return self.lowest

    def _top(self, final: bool) -> int | None:
        top = self.highest
        if top is not None and final and self.planned:
            top = max(top, self.planned)
        return top

    def expected(self, final: bool = False) -> int:
        """Packets expected so far; ``final`` also counts losses after the last
        received packet, up to the sender's planned count."""
        if not self._seen:
            return 0
        return self._top(final) - self._origin() + 1

    def per(self, final: bool = False) -> float | None:
        expected = self.expected(final)
        if not expected:
            return None
        return 1.0 - self.received / expected

    def rolling_per(self, window: int | None = None) -> float | None:
        """PER over the most recent ``window`` sequence numbers."""
        window = window or self.window
        top = self.highest
        if top is None:
            return None
        low = max(self._origin(), top - window + 1)
        got = sum(1 for s in self._seen if low <= s <= top)
        return 1.0 - got / (top - low + 1)

    def missing_sequences(self, final: bool = False) -> list[int]:
        if not self._seen:
            return []
        return [
            s
            for s in range(self._origin(), self._top(final) + 1)
            if s not in self._seen
        ]

    def longest_loss_burst(self, final: bool = False) -> int:
        longest = run = 0
        previous = None
        for sequence in self.missing_sequences(final):
            run = run + 1 if previous is not None and sequence == previous + 1 else 1
            longest = max(longest, run)
            previous = sequence
        return longest

    def summary(self, final: bool = False) -> dict:
        return {
            "run_id": self.run_id,
            "received": self.received,
            "expected": self.expected(final),
            "planned": self.planned,
            "per": self.per(final),
            "rolling_per": self.rolling_per(),
            "rolling_window": self.window,
            "longest_loss_burst": self.longest_loss_burst(final),
            "duplicates": self.duplicates,
            "foreign_packets": self.foreign,
            "other_run_packets": self.other_runs,
            "rssi_dbm": summarize(r.rssi_dbm for r in self.records),
            "snr_db": summarize(r.snr_db for r in self.records),
            "noise_floor_dbm": summarize(r.rssi_dbm - r.snr_db for r in self.records),
        }


# ---------------------------------------------------------------------------
# NMEA position input
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Position:
    latitude: float
    longitude: float
    fix_quality: int = 0
    satellites: int | None = None
    hdop: float | None = None
    altitude_m: float | None = None
    sentence: str = ""


def nmea_checksum_ok(sentence: str) -> bool:
    if not sentence.startswith("$") or "*" not in sentence:
        return False
    body, _, given = sentence[1:].partition("*")
    value = 0
    for char in body:
        value ^= ord(char)
    try:
        return value == int(given.strip()[:2], 16)
    except ValueError:
        return False


def _degrees(value: str, hemisphere: str, digits: int) -> float | None:
    if len(value) < digits + 2:
        return None
    try:
        result = int(value[:digits]) + float(value[digits:]) / 60.0
    except ValueError:
        return None
    if hemisphere in ("S", "W"):
        result = -result
    elif hemisphere not in ("N", "E"):
        return None
    return result


def parse_nmea(sentence: str) -> Position | None:
    """Parse a checksummed GGA or RMC sentence; ``None`` for anything else."""
    sentence = sentence.strip()
    if not nmea_checksum_ok(sentence):
        return None
    fields = sentence[1 : sentence.index("*")].split(",")
    kind = fields[0][-3:]
    try:
        if kind == "GGA" and len(fields) >= 10:
            quality = int(fields[6] or 0)
            if quality == 0:
                return None
            lat = _degrees(fields[2], fields[3], 2)
            lon = _degrees(fields[4], fields[5], 3)
            if lat is None or lon is None:
                return None
            return Position(
                lat,
                lon,
                quality,
                int(fields[7]) if fields[7] else None,
                float(fields[8]) if fields[8] else None,
                float(fields[9]) if fields[9] else None,
                "GGA",
            )
        if kind == "RMC" and len(fields) >= 7:
            if fields[2] != "A":
                return None
            lat = _degrees(fields[3], fields[4], 2)
            lon = _degrees(fields[5], fields[6], 3)
            if lat is None or lon is None:
                return None
            return Position(lat, lon, 1, sentence="RMC")
    except ValueError:
        return None
    return None


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6_371_008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


class NmeaLines:
    """Split a byte stream into lines and keep the latest valid position."""

    def __init__(self, max_line: int = 256) -> None:
        self.buffer = bytearray()
        self.max_line = max_line
        self.latest: Position | None = None
        self.latest_at: float | None = None

    def feed(self, data: bytes, now: float) -> None:
        self.buffer.extend(data)
        while (end := self.buffer.find(b"\n")) >= 0:
            line = bytes(self.buffer[:end]).decode("ascii", "replace")
            del self.buffer[: end + 1]
            position = parse_nmea(line)
            if position is not None:
                self.latest, self.latest_at = position, now
        if len(self.buffer) > self.max_line * 4:
            self.buffer.clear()

    def position_at(
        self, now: float, max_age_s: float
    ) -> tuple[Position, float] | None:
        if self.latest is None or self.latest_at is None:
            return None
        age = now - self.latest_at
        return (self.latest, age) if 0 <= age <= max_age_s else None


class NmeaSource:
    """Nonblocking NMEA reader over a serial port or TCP connection."""

    def __init__(self, spec: str, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.lines = NmeaLines()
        self._read: Callable[[], bytes]
        self._close: Callable[[], None]
        if spec.startswith("tcp:"):
            host, _, port = spec[4:].rpartition(":")
            sock = socket.create_connection((host or "127.0.0.1", int(port)), 5.0)
            sock.setblocking(False)

            def read() -> bytes:
                try:
                    return sock.recv(1024)
                except BlockingIOError:
                    return b""

            self._read, self._close = read, sock.close
        else:
            import serial

            device, _, baud = spec.partition("@")
            port = serial.Serial(device, int(baud or 9600), timeout=0)
            self._read = lambda: port.read(1024)
            self._close = port.close

    def poll(self) -> None:
        if data := self._read():
            self.lines.feed(data, self.clock())

    def position(self, max_age_s: float):
        return self.lines.position_at(self.clock(), max_age_s)

    def close(self) -> None:
        self._close()


# ---------------------------------------------------------------------------
# Track aggregation (pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrackPoint:
    record: RxRecord
    position: Position | None
    position_age_s: float | None
    distance_m: float | None


def distance_bins(
    points: list[TrackPoint], missing: list[int], bin_m: float
) -> list[dict]:
    """Per-distance link quality.  A lost packet is attributed to the bin of the
    nearest earlier received packet that had a position (approximation: the
    receiver was at or beyond that distance when it was lost)."""
    by_sequence = {p.record.sequence: p for p in points}
    bins: dict[int, dict] = {}

    def entry(index: int) -> dict:
        return bins.setdefault(index, {"received": 0, "lost": 0, "rssi": [], "snr": []})

    ordered = sorted(
        (p for p in points if p.distance_m is not None),
        key=lambda p: p.record.sequence,
    )
    for point in ordered:
        item = entry(int(point.distance_m // bin_m))
        item["received"] += 1
        item["rssi"].append(point.record.rssi_dbm)
        item["snr"].append(point.record.snr_db)
    positioned = [p.record.sequence for p in ordered]
    for sequence in missing:
        index = bisect.bisect_left(positioned, sequence)
        if index:
            neighbour = by_sequence[positioned[index - 1]]
            entry(int(neighbour.distance_m // bin_m))["lost"] += 1
    rows = []
    for index in sorted(bins):
        item = bins[index]
        total = item["received"] + item["lost"]
        rows.append(
            {
                "distance_from_m": index * bin_m,
                "distance_to_m": (index + 1) * bin_m,
                "received": item["received"],
                "lost_attributed": item["lost"],
                "per": item["lost"] / total if total else None,
                "rssi_dbm_p50": percentile(item["rssi"], 50),
                "snr_db_p50": percentile(item["snr"], 50),
            }
        )
    return rows


CSV_FIELDS = (
    "time_utc",
    "elapsed_s",
    "sequence",
    "rssi_dbm",
    "snr_db",
    "size",
    "latitude",
    "longitude",
    "fix_quality",
    "position_age_s",
    "distance_m",
)


def csv_rows(points: list[TrackPoint], start_wall: float, start_s: float) -> list[dict]:
    rows = []
    for point in points:
        record, position = point.record, point.position
        stamp = datetime.fromtimestamp(
            start_wall + record.time_s - start_s, timezone.utc
        )
        rows.append(
            {
                "time_utc": stamp.isoformat(timespec="milliseconds"),
                "elapsed_s": round(record.time_s - start_s, 3),
                "sequence": record.sequence,
                "rssi_dbm": record.rssi_dbm,
                "snr_db": record.snr_db,
                "size": record.size,
                "latitude": None if position is None else round(position.latitude, 7),
                "longitude": (
                    None if position is None else round(position.longitude, 7)
                ),
                "fix_quality": None if position is None else position.fix_quality,
                "position_age_s": (
                    None
                    if point.position_age_s is None
                    else round(point.position_age_s, 2)
                ),
                "distance_m": (
                    None if point.distance_m is None else round(point.distance_m, 1)
                ),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Safety gates and planning (pure)
# ---------------------------------------------------------------------------


def check_transmit_allowed(
    profile_id: int, duration_s: float, allow_legacy: bool
) -> None:
    """Raise ``ProbeError`` unless transmitting is allowed for this profile."""
    if not math.isfinite(duration_s) or duration_s <= 0:
        raise ProbeError("an explicit positive --duration-s is required to transmit")
    if profile_id in profiles.UNLIMITED_PROFILE_IDS:
        return
    if profile_id == profiles.LEGACY_PROFILE_ID:
        if not allow_legacy:
            raise ProbeError(
                "modem reports legacy profile 1 (868.3 MHz bench profile); "
                "flash the band-P image, or pass --allow-legacy-profile for a "
                f"short bench run (limit {LEGACY_MAX_DURATION_S:g} s)"
            )
        if duration_s > LEGACY_MAX_DURATION_S:
            raise ProbeError(
                f"legacy profile 1 runs are limited to {LEGACY_MAX_DURATION_S:g} s"
            )
        return
    raise ProbeError(f"refusing to transmit on unknown profile_id {profile_id}")


def check_legacy_airtime(profile_id: int, plan: dict[str, float]) -> None:
    """Bound the total airtime of a legacy-profile run, not just its length."""
    if profile_id != profiles.LEGACY_PROFILE_ID:
        return
    total_s = plan["planned"] * plan["airtime_ms"] / 1000
    if total_s > LEGACY_MAX_AIRTIME_S:
        raise ProbeError(
            f"legacy profile 1: this run would transmit for {total_s:.1f} s; "
            f"the limit is {LEGACY_MAX_AIRTIME_S:g} s per run (lower --rate-hz, "
            "--size or --duration-s, or flash the band-P image)"
        )


def plan_tx(
    profile_id: int, duration_s: float, rate_hz: float, size: int
) -> dict[str, float]:
    """Packet count and load the chosen rate puts on the link."""
    if not math.isfinite(rate_hz) or rate_hz <= 0:
        raise ProbeError("--rate-hz must be positive")
    phy = profiles.PROFILE_PHY[profile_id]
    airtime = phy.time_on_air_s(size + RADIO_OVERHEAD_BYTES)
    return {
        "planned": max(1, math.floor(duration_s * rate_hz)),
        "interval_s": 1.0 / rate_hz,
        "airtime_ms": airtime * 1000,
        "airtime_fraction": rate_hz * airtime,
        "transaction_fraction": rate_hz * (airtime + HOST_OVERHEAD_S),
    }


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


@dataclass
class TxStats:
    sent: int = 0
    failed: int = 0
    timeouts: int = 0
    late_s_max: float = 0.0


def run_probe(
    *,
    tx=None,
    rx=None,
    duration_s: float | None,
    rate_hz: float = 1.0,
    size: int = DEFAULT_PROBE_SIZE,
    run_id: int = 1,
    profile_id: int = profiles.BAND_P_PROFILE_ID,
    nmea=None,
    max_position_age_s: float = 2.0,
    reference: tuple[float, float] | None = None,
    window: int = 100,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    status: Callable[[str], None] | None = None,
    status_interval_s: float = 10.0,
    settle_s: float = 1.0,
    stop: Callable[[], bool] = lambda: False,
) -> dict:
    """Drive ``tx`` and/or ``rx`` modem clients.  Everything time related is
    injected, so the loop is deterministic under test."""
    stats = ProbeStats(window=window, first_sequence=1 if tx and rx else None)
    tx_stats = TxStats()
    points: list[TrackPoint] = []
    start = clock()
    plan = plan_tx(profile_id, duration_s or 1.0, rate_hz, size) if tx else None
    planned = int(plan["planned"]) if plan else 0
    interval = 1.0 / rate_hz
    next_tx, sequence = start, 0
    next_status = start + status_interval_s
    end = None if duration_s is None else start + duration_s
    draining_until = None

    def pump_rx(now: float) -> None:
        if rx is None:
            return
        if nmea is not None:
            nmea.poll()
        for event in rx.events():
            if event.msg_type != RADIO_RX:
                continue
            try:
                _, _, rssi, snr, _, payload = parse_radio_rx(event.payload)
            except Exception:  # noqa: BLE001 - malformed event: count and go on
                stats.add_foreign()
                continue
            probe = decode_probe(payload)
            if probe is None:
                stats.add_foreign()
                continue
            if not stats.add(probe, now, rssi, snr):
                continue
            record = stats.records[-1]
            position, age, distance = None, None, None
            if nmea is not None and (found := nmea.position(max_position_age_s)):
                position, age = found
                if reference is not None:
                    distance = haversine_m(
                        reference[0],
                        reference[1],
                        position.latitude,
                        position.longitude,
                    )
            points.append(TrackPoint(record, position, age, distance))

    while not stop():
        now = clock()
        if (
            tx is not None
            and sequence < planned
            and now >= next_tx
            and (end is None or now < end)
        ):
            sequence += 1
            payload = encode_probe(
                run_id, sequence, planned, round(interval * 1000), size
            )
            try:
                tx.send(payload)
                tx_stats.sent += 1
            except TimeoutError:
                tx_stats.timeouts += 1
            except Exception:  # noqa: BLE001 - modem error: count, keep going
                tx_stats.failed += 1
            tx_stats.late_s_max = max(tx_stats.late_s_max, clock() - next_tx)
            next_tx += interval
        pump_rx(clock())
        now = clock()
        if status is not None and now >= next_status:
            next_status = now + status_interval_s
            status(
                f"t={now - start:7.1f}s tx={tx_stats.sent} rx={stats.received} "
                f"per={_fmt(stats.per())} rolling={_fmt(stats.rolling_per())} "
                f"burst={stats.longest_loss_burst()}"
            )
        if end is not None and now >= end and draining_until is None:
            draining_until = now + settle_s if rx is not None else now
        if draining_until is not None and now >= draining_until:
            break
        if tx is not None and sequence >= planned and rx is None:
            break
        sleep(0.002)
    final = tx is not None and rx is not None
    ordered = sorted(points, key=lambda p: p.record.sequence)
    report: dict = {
        "mode": "both" if tx and rx else "tx" if tx else "rx",
        "profile_id": profile_id,
        "profile": profiles.describe(profile_id),
        "size": size,
        "rate_hz": rate_hz,
        "elapsed_s": round(clock() - start, 3),
        "tx": None
        if tx is None
        else {
            "sent": tx_stats.sent,
            "failed": tx_stats.failed,
            "timeouts": tx_stats.timeouts,
            "max_schedule_lateness_s": round(tx_stats.late_s_max, 4),
            "plan": plan,
        },
        "rx": None if rx is None else stats.summary(final),
    }
    if rx is not None and nmea is not None:
        report["positioned_packets"] = sum(1 for p in ordered if p.position)
        report["track"] = [
            {
                "sequence": p.record.sequence,
                "latitude": p.position.latitude if p.position else None,
                "longitude": p.position.longitude if p.position else None,
                "rssi_dbm": p.record.rssi_dbm,
                "snr_db": p.record.snr_db,
                "distance_m": p.distance_m,
            }
            for p in ordered
        ]
    report["_points"] = ordered
    report["_stats"] = stats
    report["_start"] = start
    report["_final"] = final
    return report


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{100 * value:5.1f}%"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _open_client(port: str):
    from .client import ModemClient

    client = ModemClient(port)
    client.hello()
    return client


def _client_profile(client) -> int:
    return profiles.profile_id_from_info(client.info)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="LoRa link probe: sequenced packets with RSSI/SNR, PER and track"
    )
    parser.add_argument("mode", choices=("tx", "rx", "both"))
    parser.add_argument("--port", help="modem port for tx or rx mode")
    parser.add_argument("--tx-port", help="transmitting modem (mode both)")
    parser.add_argument("--rx-port", help="receiving modem (mode both)")
    parser.add_argument(
        "--duration-s", type=float, help="required for tx/both; optional for rx"
    )
    parser.add_argument("--rate-hz", type=float, default=2.0)
    parser.add_argument("--size", type=int, default=DEFAULT_PROBE_SIZE)
    parser.add_argument("--run-id", type=int, help="default: derived from the clock")
    parser.add_argument("--allow-legacy-profile", action="store_true")
    parser.add_argument("--window", type=int, default=100, help="rolling PER window")
    parser.add_argument(
        "--nmea", help="rx: serial 'DEVICE[@BAUD]' or 'tcp:HOST:PORT' NMEA input"
    )
    parser.add_argument("--max-position-age-s", type=float, default=2.0)
    parser.add_argument(
        "--reference",
        metavar="LAT,LON",
        help="base antenna position, enables distance in the track",
    )
    parser.add_argument("--bin-m", type=float, default=25.0)
    parser.add_argument("--csv", type=Path, help="per-packet CSV (rx/both)")
    parser.add_argument("--report", type=Path, help="JSON report")
    parser.add_argument("--status-interval-s", type=float, default=10.0)
    return parser


def _check_args(parser: argparse.ArgumentParser, args) -> None:
    if args.mode == "both":
        if not (args.tx_port and args.rx_port):
            parser.error("mode both needs --tx-port and --rx-port")
    elif not args.port:
        parser.error(f"mode {args.mode} needs --port")
    if args.mode in ("tx", "both") and args.duration_s is None:
        parser.error("--duration-s is required when transmitting")
    if args.duration_s is not None and not (
        math.isfinite(args.duration_s) and args.duration_s > 0
    ):
        parser.error("--duration-s must be positive and finite")
    if not MIN_PROBE_SIZE <= args.size <= MAX_PROBE_SIZE:
        parser.error(f"--size must be {MIN_PROBE_SIZE}..{MAX_PROBE_SIZE}")
    if args.nmea and args.mode == "tx":
        parser.error("--nmea belongs to the receiving side")
    if args.bin_m <= 0 or args.window < 1:
        parser.error("--bin-m and --window must be positive")


def write_outputs(report: dict, args) -> dict:
    points = report.pop("_points")
    stats = report.pop("_stats")
    start = report.pop("_start")
    final = report.pop("_final")
    if args.csv and report["rx"] is not None:
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        with args.csv.open("w", newline="") as sink:
            writer = csv.DictWriter(sink, CSV_FIELDS)
            writer.writeheader()
            writer.writerows(csv_rows(points, time.time(), start))
    if report.get("track") is not None:
        report["distance_bins"] = (
            distance_bins(points, stats.missing_sequences(final), args.bin_m)
            if any(p.distance_m is not None for p in points)
            else []
        )
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _check_args(parser, args)
    reference = None
    if args.reference:
        try:
            lat, lon = (float(x) for x in args.reference.split(","))
        except ValueError:
            parser.error("--reference must be LAT,LON")
        reference = (lat, lon)
    tx = rx = nmea = None
    try:
        tx_port = args.port if args.mode == "tx" else args.tx_port
        rx_port = args.port if args.mode == "rx" else args.rx_port
        profile_id = profiles.BAND_P_PROFILE_ID
        if args.mode in ("tx", "both"):
            tx = _open_client(tx_port)
            profile_id = _client_profile(tx)
            try:
                check_transmit_allowed(
                    profile_id, args.duration_s, args.allow_legacy_profile
                )
                check_legacy_airtime(
                    profile_id,
                    plan_tx(profile_id, args.duration_s, args.rate_hz, args.size),
                )
            except ProbeError as exc:
                print(f"refusing to transmit: {exc}", file=sys.stderr)
                return 2
        if args.mode in ("rx", "both"):
            rx = _open_client(rx_port)
            if args.mode == "rx":
                profile_id = _client_profile(rx)
        if args.nmea:
            nmea = NmeaSource(args.nmea)
        if tx is not None:
            plan = plan_tx(profile_id, args.duration_s, args.rate_hz, args.size)
            print(
                f"profile {profile_id} ({profiles.describe(profile_id)}); "
                f"{plan['planned']} packets of {args.size} B, airtime "
                f"{plan['airtime_ms']:.1f} ms each, "
                f"{100 * plan['airtime_fraction']:.1f} % airtime, "
                f"{100 * plan['transaction_fraction']:.1f} % transactions",
                file=sys.stderr,
            )
            if plan["transaction_fraction"] > 0.7:
                print("warning: transaction load above 70 %", file=sys.stderr)
        run_id = args.run_id or (int(time.time()) & 0xFFFFFFFF) or 1
        report = run_probe(
            tx=tx,
            rx=rx,
            duration_s=args.duration_s,
            rate_hz=args.rate_hz,
            size=args.size,
            run_id=run_id,
            profile_id=profile_id,
            nmea=nmea,
            max_position_age_s=args.max_position_age_s,
            reference=reference,
            window=args.window,
            status=lambda line: print(line, file=sys.stderr),
            status_interval_s=args.status_interval_s,
        )
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    finally:
        for resource in (tx, rx, nmea):
            if resource is not None:
                with contextlib.suppress(Exception):
                    resource.close()
    report = write_outputs(report, args)
    print(json.dumps({k: v for k, v in report.items() if k != "track"}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
