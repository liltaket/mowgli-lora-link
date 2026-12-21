"""Telemetry v2 conversions and a ROS-free aggregator of typed Mowgli state.

Field sources (MowgliNext 888cd0ba5):

* battery voltage: ``/hardware_bridge/power`` ``Power.v_battery``
* battery percent: ``/behavior_tree_node/high_level_status``
  ``HighLevelStatus.battery_percent`` (0-100, derived from voltage by the
  behaviour tree; ``/battery_state.percentage`` is NaN at that revision)
* position: ``/gps/fix`` ``NavSatFix`` (unknown when ``status.status < 0``)
* speed: ``/wheel_odom`` ``Odometry.twist.twist.linear.x``
* fix type, satellites, correction age: ``/gps/status`` ``GnssStatus``; the
  optional values are used only when their ``value_flags`` bit is present
* high-level state: ``HighLevelStatus.state`` and ``state_name``
* emergency: ``/hardware_bridge/emergency`` (active or latched), otherwise
  ``HighLevelStatus.emergency``

Telemetry is unauthenticated radio data. It is for display only and must not
drive automation or safety decisions.
"""

from __future__ import annotations

import math
import time

from tools.lora_usb import application
from tools.lora_usb.application import (
    UNKNOWN_I16,
    UNKNOWN_I32,
    UNKNOWN_U8,
    UNKNOWN_U16,
    TelemetryV2,
)

FIX_TYPE_NAMES = {
    0: "no_fix",
    1: "gps_fix",
    2: "rtk_float",
    3: "rtk_fixed",
    4: "dead_reckoning",
    5: "2d_fix",
    6: "3d_fix",
    7: "dgps",
}
HIGH_LEVEL_STATE_NAMES = {
    0: "NULL",
    1: "IDLE",
    2: "AUTONOMOUS",
    3: "RECORDING",
    4: "MANUAL_MOWING",
}
GNSS_CAP_SATELLITES_USED = 128
GNSS_CAP_CORRECTION_AGE = 4096
TELEMETRY_FIELDS = (
    "battery_mv",
    "battery_percent",
    "latitude",
    "longitude",
    "speed_m_s",
    "fix_type",
    "satellites",
    "rtcm_age_ms",
    "high_level_state",
    "state_name",
    "emergency",
)


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _bounded_int(value: object, low: int, high: int, unknown: int) -> int:
    number = _finite(value)
    if number is None:
        return unknown
    return round(min(max(number, low), high))


def sample_from_fields(fields: dict[str, object]) -> TelemetryV2:
    """Build a wire sample from loosely typed local fields; invalid -> unknown."""
    latitude = _finite(fields.get("latitude"))
    longitude = _finite(fields.get("longitude"))
    if latitude is None or longitude is None or abs(latitude) > 90:
        latitude = longitude = None
    if longitude is not None and abs(longitude) > 180:
        latitude = longitude = None
    speed = _finite(fields.get("speed_m_s"))
    fix_type = fields.get("fix_type")
    state = fields.get("high_level_state")
    name = fields.get("state_name")
    if not isinstance(name, str):
        name = ""
    name = name[: application.MAX_STATE_NAME_SIZE]
    if not set(name.encode("ascii", "replace")) <= application.STATE_NAME_ALPHABET:
        name = ""
    emergency = fields.get("emergency")
    return TelemetryV2(
        battery_mv=_bounded_int(fields.get("battery_mv"), 0, 0xFFFE, UNKNOWN_U16),
        battery_percent=_bounded_int(fields.get("battery_percent"), 0, 100, UNKNOWN_U8),
        latitude_e7=UNKNOWN_I32 if latitude is None else round(latitude * 1e7),
        longitude_e7=UNKNOWN_I32 if longitude is None else round(longitude * 1e7),
        speed_mm_s=UNKNOWN_I16
        if speed is None
        else round(min(max(speed * 1000, -32767), 32767)),
        fix_type=fix_type
        if isinstance(fix_type, int)
        and not isinstance(fix_type, bool)
        and fix_type in FIX_TYPE_NAMES
        else UNKNOWN_U8,
        satellites=_bounded_int(fields.get("satellites"), 0, 254, UNKNOWN_U8),
        rtcm_age_ms=_bounded_int(fields.get("rtcm_age_ms"), 0, 0xFFFE, UNKNOWN_U16),
        high_level_state=state
        if isinstance(state, int) and not isinstance(state, bool) and 0 <= state < 255
        else UNKNOWN_U8,
        emergency=UNKNOWN_U8 if not isinstance(emergency, bool) else int(emergency),
        state_name=name,
    )


def sample_to_api(sample: TelemetryV2) -> dict[str, object]:
    """Render the HTTP API telemetry object; every unknown value is null."""
    state = sample.state_name or HIGH_LEVEL_STATE_NAMES.get(sample.high_level_state)
    known_position = UNKNOWN_I32 not in (sample.latitude_e7, sample.longitude_e7)
    return {
        "battery_mv": None if sample.battery_mv == UNKNOWN_U16 else sample.battery_mv,
        "battery_percent": None
        if sample.battery_percent == UNKNOWN_U8
        else sample.battery_percent,
        "latitude": sample.latitude_e7 / 1e7 if known_position else None,
        "longitude": sample.longitude_e7 / 1e7 if known_position else None,
        "speed_m_s": None
        if sample.speed_mm_s == UNKNOWN_I16
        else sample.speed_mm_s / 1000,
        "fix_type": FIX_TYPE_NAMES.get(sample.fix_type),
        "satellites": None if sample.satellites == UNKNOWN_U8 else sample.satellites,
        "rtcm_age_ms": None
        if sample.rtcm_age_ms == UNKNOWN_U16
        else sample.rtcm_age_ms,
        "state": state or None,
        "emergency": None if sample.emergency == UNKNOWN_U8 else bool(sample.emergency),
    }


class TelemetryCollector:
    """Latest value per typed source; stale sources become unknown."""

    STALE_S = 5.0

    def __init__(self, monotonic=time.monotonic) -> None:
        self._monotonic = monotonic
        self._values: dict[str, tuple[float, dict[str, object]]] = {}

    def _put(self, source: str, **values: object) -> None:
        self._values[source] = (self._monotonic(), values)

    def on_power(self, v_battery: float) -> None:
        volts = _finite(v_battery)
        self._put("power", battery_mv=None if volts is None else volts * 1000)

    def on_fix(self, status: int, latitude: float, longitude: float) -> None:
        if status < 0:
            self._put("fix", latitude=None, longitude=None)
        else:
            self._put("fix", latitude=latitude, longitude=longitude)

    def on_odometry(self, linear_x: float) -> None:
        self._put("odometry", speed_m_s=linear_x)

    def on_gnss_status(
        self,
        fix_type: int,
        value_flags: int,
        satellites_used: int,
        correction_age_s: float,
    ) -> None:
        age = _finite(correction_age_s)
        self._put(
            "gnss",
            fix_type=fix_type,
            satellites=satellites_used
            if value_flags & GNSS_CAP_SATELLITES_USED
            else None,
            rtcm_age_ms=age * 1000
            if value_flags & GNSS_CAP_CORRECTION_AGE and age is not None
            else None,
        )

    def on_high_level_status(
        self, state: int, state_name: str, battery_percent: float, emergency: bool
    ) -> None:
        self._put(
            "high_level",
            high_level_state=state,
            state_name=state_name,
            battery_percent=battery_percent,
            status_emergency=bool(emergency),
        )

    def on_emergency(self, active: bool, latched: bool) -> None:
        self._put("emergency", emergency=bool(active or latched))

    def snapshot(self, now: float | None = None) -> dict[str, object] | None:
        now = self._monotonic() if now is None else now
        merged: dict[str, object] = {}
        for stamp, values in self._values.values():
            if now - stamp <= self.STALE_S:
                merged.update(values)
        if not merged:
            return None
        fallback = merged.pop("status_emergency", None)
        if merged.get("emergency") is None:
            merged["emergency"] = fallback
        return {name: merged.get(name) for name in TELEMETRY_FIELDS}
