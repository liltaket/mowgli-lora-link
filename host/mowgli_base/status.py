"""Base-station status derived from receiver output.

Sources, in order of trust:

- RTCM 1005/1006: the antenna reference point the base is broadcasting.
  This is the position rovers use, so it is reported whatever the receiver.
- UBX-NAV-SVIN (u-blox): survey-in progress, if the receiver outputs it.
- NMEA GGA/GSA/GSV/RMC: fix quality, satellites, DOP and the receiver's own
  position solution.

Everything is cached with its monotonic receive time and reported with an age.
"""

from __future__ import annotations

import math
import struct
import threading
import time
from collections import deque
from typing import Any

from host.mowgli_base.stream import NmeaSentence, UbxMessage, UnicoreLine
from host.mowgli_lora.rtcm import RtcmFrame
from tools.lora_usb.application import crc24q

GGA_QUALITY = {
    0: "no fix",
    1: "single",
    2: "dgps",
    3: "pps",
    4: "rtk fixed",
    5: "rtk float",
    6: "dead reckoning",
    7: "manual",
    8: "simulation",
}
GSA_FIX = {1: "none", 2: "2d", 3: "3d"}

# Types the recommended base configuration sends (docs/BASE_STATION.md).
RECOMMENDED_TYPES = frozenset({1005, 1006, 1033, 1074, 1084, 1094, 1124, 1230})
EPHEMERIS_TYPES = frozenset({1019, 1020, 1041, 1042, 1044, 1045, 1046})
NOT_RECOMMENDED_TYPES = EPHEMERIS_TYPES | frozenset({1104, 1107, 1114, 1117})

WGS84_A = 6378137.0
WGS84_F = 1 / 298.257223563
WGS84_E2 = WGS84_F * (2 - WGS84_F)


def ecef_to_lla(x: float, y: float, z: float) -> tuple[float, float, float]:
    """WGS84 ECEF metres to latitude/longitude degrees and ellipsoidal height.

    Fixed-point iteration on latitude and a height formula without division
    by cos(latitude), so the poles (x = y = 0) and the origin are well defined.
    """
    lon = math.atan2(y, x)
    p = math.hypot(x, y)
    lat = math.atan2(z, p * (1 - WGS84_E2))
    for _ in range(10):
        sin_lat = math.sin(lat)
        n = WGS84_A / math.sqrt(1 - WGS84_E2 * sin_lat * sin_lat)
        lat = math.atan2(z + WGS84_E2 * n * sin_lat, p)
    sin_lat, cos_lat = math.sin(lat), math.cos(lat)
    n = WGS84_A / math.sqrt(1 - WGS84_E2 * sin_lat * sin_lat)
    height = p * cos_lat + z * sin_lat - n * (1 - WGS84_E2 * sin_lat * sin_lat)
    return math.degrees(lat), math.degrees(lon), height


def lla_to_ecef(lat: float, lon: float, height: float) -> tuple[float, float, float]:
    lat_r, lon_r = math.radians(lat), math.radians(lon)
    n = WGS84_A / math.sqrt(1 - WGS84_E2 * math.sin(lat_r) ** 2)
    x = (n + height) * math.cos(lat_r) * math.cos(lon_r)
    y = (n + height) * math.cos(lat_r) * math.sin(lon_r)
    z = (n * (1 - WGS84_E2) + height) * math.sin(lat_r)
    return x, y, z


def _bits(data: bytes, start: int, length: int, *, signed: bool = False) -> int:
    value = int.from_bytes(data, "big")
    total = len(data) * 8
    result = (value >> (total - start - length)) & ((1 << length) - 1)
    if signed and result & (1 << (length - 1)):
        result -= 1 << length
    return result


def encode_rtcm_1005(station_id: int, x: float, y: float, z: float) -> bytes:
    """Build an RTCM 1005 frame (GPS+GLO+GAL flags set) for tests and simulation."""

    def signed(value: float) -> int:
        return round(value * 10000) & ((1 << 38) - 1)

    fields = [
        (1005, 12), (station_id, 12), (0, 6), (1, 1), (1, 1), (1, 1), (0, 1),
        (signed(x), 38), (0, 1), (0, 1), (signed(y), 38), (0, 2), (signed(z), 38),
    ]  # fmt: skip
    value = 0
    for field_value, width in fields:
        value = (value << width) | field_value
    payload = value.to_bytes(19, "big")
    head = bytes((0xD3, 0, len(payload))) + payload
    return head + crc24q(head).to_bytes(3, "big")


def decode_rtcm_1005(raw: bytes) -> dict[str, Any] | None:
    """Decode the station ARP from RTCM 1005/1006 (RTCM 10403.x, DF002-DF028)."""
    payload = raw[3:-3]
    if len(payload) < 19:
        return None
    message_type = _bits(payload, 0, 12)
    if message_type not in (1005, 1006):
        return None
    station_id = _bits(payload, 12, 12)
    x = _bits(payload, 34, 38, signed=True) * 0.0001
    y = _bits(payload, 74, 38, signed=True) * 0.0001
    z = _bits(payload, 114, 38, signed=True) * 0.0001
    antenna_height = None
    if message_type == 1006 and len(payload) >= 21:
        antenna_height = _bits(payload, 152, 16) * 0.0001
    lat, lon, height = ecef_to_lla(x, y, z)
    return {
        "message_type": message_type,
        "station_id": station_id,
        "ecef_m": [round(x, 4), round(y, 4), round(z, 4)],
        "latitude": round(lat, 9),
        "longitude": round(lon, 9),
        "ellipsoidal_height_m": round(height, 4),
        "antenna_height_m": antenna_height,
    }


def decode_nav_svin(payload: bytes) -> dict[str, Any] | None:
    """UBX-NAV-SVIN (0x01 0x3B), u-blox F9 HPG 1.32 interface description."""
    if len(payload) != 40:
        return None
    (_, _, itow, duration, mx, my, mz, mxh, myh, mzh, _, acc, obs, valid, active) = (
        struct.unpack("<B3sIIiiibbbBIIBB", payload[:38])
    )
    x = mx * 0.01 + mxh * 0.0001
    y = my * 0.01 + myh * 0.0001
    z = mz * 0.01 + mzh * 0.0001
    return {
        "source": "ubx-nav-svin",
        "active": bool(active),
        "valid": bool(valid),
        "duration_s": duration,
        "mean_accuracy_m": round(acc * 0.0001, 4),
        "observations": obs,
        "mean_ecef_m": [round(x, 4), round(y, 4), round(z, 4)] if obs else None,
        "itow_ms": itow,
    }


def _number(text: str, cast=float):  # type: ignore[no-untyped-def]
    """Parse an NMEA field; None if empty, malformed or not finite (nan, inf)."""
    try:
        value = cast(text) if text else None
    except ValueError:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _nmea_degrees(value: str, hemisphere: str) -> float | None:
    if not value or "." not in value:
        return None
    head = value.index(".") - 2
    try:
        degrees = int(value[:head]) + float(value[head:]) / 60
    except ValueError:
        return None
    if not math.isfinite(degrees) or abs(degrees) > 180:
        return None
    return round(-degrees if hemisphere in ("S", "W") else degrees, 9)


def _age(now: float, then: float | None) -> float | None:
    return None if then is None else round(max(0.0, now - then), 2)


class BaseStatus:
    """Thread-safe aggregate of receiver status and RTCM statistics."""

    WINDOW_S = 10.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gga: dict[str, Any] | None = None
        self._gga_at: float | None = None
        self._rmc: dict[str, Any] | None = None
        self._rmc_at: float | None = None
        self._gsa: dict[str, dict[str, Any]] = {}
        self._gsa_at: float | None = None
        self._gsv: dict[str, int] = {}
        self._gsv_at: float | None = None
        self._svin: dict[str, Any] | None = None
        self._svin_at: float | None = None
        self._arp: dict[str, Any] | None = None
        self._arp_at: float | None = None
        self._unicore_at: float | None = None
        self._types: dict[int, dict[str, Any]] = {}
        self._recent: deque[tuple[float, int]] = deque()
        self._frames = 0
        self._bytes = 0
        self._last_frame_at: float | None = None

    # --- ingest -----------------------------------------------------------
    def on_rtcm(self, frame: RtcmFrame) -> None:
        arp = None
        if frame.message_type in (1005, 1006):
            try:
                arp = decode_rtcm_1005(frame.raw)
            except (ValueError, ArithmeticError):  # status only; never fatal
                arp = None
        with self._lock:
            entry = self._types.setdefault(
                frame.message_type,
                {"count": 0, "bytes": 0, "last": None, "gaps": deque(maxlen=8)},
            )
            if entry["last"] is not None:
                entry["gaps"].append(frame.received_at - entry["last"])
            entry["count"] += 1
            entry["bytes"] += len(frame.raw)
            entry["last"] = frame.received_at
            self._frames += 1
            self._bytes += len(frame.raw)
            self._last_frame_at = frame.received_at
            self._recent.append((frame.received_at, len(frame.raw)))
            self._trim(frame.received_at)
            if arp is not None:
                self._arp, self._arp_at = arp, frame.received_at

    def _trim(self, now: float) -> None:
        while self._recent and now - self._recent[0][0] > self.WINDOW_S:
            self._recent.popleft()

    def on_nmea(self, sentence: NmeaSentence) -> None:
        kind, fields, now = sentence.talker_type, sentence.fields, sentence.received_at
        talker = fields[0][:2] if fields and len(fields[0]) >= 5 else ""
        with self._lock:
            if kind == "GGA" and len(fields) >= 15:
                quality = _number(fields[6], int)
                altitude = _number(fields[9])
                separation = _number(fields[11])
                self._gga = {
                    "utc": fields[1] or None,
                    "latitude": _nmea_degrees(fields[2], fields[3]),
                    "longitude": _nmea_degrees(fields[4], fields[5]),
                    "quality": quality,
                    "quality_name": GGA_QUALITY.get(quality)
                    if quality is not None
                    else None,
                    "satellites_used": _number(fields[7], int),
                    "hdop": _number(fields[8]),
                    "altitude_msl_m": altitude,
                    "geoid_separation_m": separation,
                    "ellipsoidal_height_m": (
                        round(altitude + separation, 4)
                        if altitude is not None
                        and separation is not None
                        and math.isfinite(altitude + separation)
                        else None
                    ),
                    "correction_age_s": _number(fields[13]),
                }
                self._gga_at = now
            elif kind == "RMC" and len(fields) >= 10:
                self._rmc = {
                    "utc": fields[1] or None,
                    "valid": fields[2] == "A",
                    "date": fields[9] or None,
                }
                self._rmc_at = now
            elif kind == "GSA" and len(fields) >= 18:
                # NMEA 4.10+ appends a system id; group by it, else by talker.
                system = fields[18] if len(fields) >= 19 and fields[18] else talker
                fix = _number(fields[2], int)
                self._gsa[system] = {
                    "fix": GSA_FIX.get(fix) if fix is not None else None,
                    "used": sum(1 for value in fields[3:15] if value),
                    "pdop": _number(fields[15]),
                    "hdop": _number(fields[16]),
                    "vdop": _number(fields[17]),
                }
                self._gsa_at = now
            elif kind == "GSV" and len(fields) >= 4:
                in_view = _number(fields[3], int)
                if in_view is not None and talker:
                    # Several signal ids may repeat a talker; keep the largest count.
                    if self._gsv_at is not None and now - self._gsv_at > 0.5:
                        self._gsv = {}
                    self._gsv[talker] = max(in_view, self._gsv.get(talker, 0))
                    self._gsv_at = now

    def on_ubx(self, message: UbxMessage) -> None:
        if (message.msg_class, message.msg_id) == (0x01, 0x3B):
            svin = decode_nav_svin(message.payload)
            if svin is not None:
                with self._lock:
                    self._svin, self._svin_at = svin, message.received_at

    def on_unicore(self, line: UnicoreLine) -> None:
        with self._lock:
            self._unicore_at = line.received_at

    # --- snapshots -------------------------------------------------------
    def gnss(self, now: float | None = None) -> dict[str, Any]:
        now = time.monotonic() if now is None else now
        with self._lock:
            gsa = dict(self._gsa)
            first_gsa = next(iter(gsa.values()), {})
            return {
                "fix": dict(self._gga) if self._gga else None,
                "fix_age_s": _age(now, self._gga_at),
                "rmc": dict(self._rmc) if self._rmc else None,
                "rmc_age_s": _age(now, self._rmc_at),
                "dop": {
                    "pdop": first_gsa.get("pdop"),
                    "hdop": first_gsa.get("hdop"),
                    "vdop": first_gsa.get("vdop"),
                    "fix": first_gsa.get("fix"),
                }
                if gsa
                else None,
                "satellites_used_by_system": {
                    key: value["used"] for key, value in gsa.items()
                },
                "satellites_in_view": sum(self._gsv.values()) if self._gsv else None,
                "satellites_in_view_by_talker": dict(self._gsv),
                "survey_in": (
                    {**self._svin, "age_s": _age(now, self._svin_at)}
                    if self._svin
                    else None
                ),
                "base_position": (
                    {**self._arp, "age_s": _age(now, self._arp_at)}
                    if self._arp
                    else None
                ),
                "vendor_text_age_s": _age(now, self._unicore_at),
            }

    def rtcm(self, now: float | None = None) -> dict[str, Any]:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._trim(now)
            window = (
                min(self.WINDOW_S, max(1.0, now - self._recent[0][0]))
                if self._recent
                else self.WINDOW_S
            )
            types = []
            for message_type, entry in sorted(self._types.items()):
                gaps = list(entry["gaps"])
                types.append(
                    {
                        "type": message_type,
                        "count": entry["count"],
                        "bytes": entry["bytes"],
                        "last_age_s": _age(now, entry["last"]),
                        "interval_s": round(sorted(gaps)[len(gaps) // 2], 2)
                        if gaps
                        else None,
                        "recommended": message_type in RECOMMENDED_TYPES,
                        "not_recommended": message_type in NOT_RECOMMENDED_TYPES,
                    }
                )
            return {
                "frames": self._frames,
                "bytes": self._bytes,
                "bytes_per_s": round(sum(size for _, size in self._recent) / window, 1),
                "frames_per_s": round(len(self._recent) / window, 2),
                "last_frame_age_s": _age(now, self._last_frame_at),
                "types": types,
            }

    def last_frame_age(self, now: float | None = None) -> float | None:
        now = time.monotonic() if now is None else now
        with self._lock:
            return _age(now, self._last_frame_at)
