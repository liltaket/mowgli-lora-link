"""Modem RF profile identifiers reported in ``INFO.profile_id``.

Profile 1 is the legacy 868.3 MHz bench profile (not lawful for continuous
operation, see docs/RF_COMPLIANCE_ASSESSMENT.md).  Profiles 2 and 3 are
PTSFS 2025:1 band P (869.85 MHz, <= 5 mW e.r.p., no duty-cycle limit).
Profile 4 is the opt-in band O lane (869.525 MHz, <= 500 mW e.r.p., <= 10 %
airtime, enforced by the modem's airtime governor).  Profile 5 is the opt-in
2.4 GHz lane (2482.3 MHz, <= 25 mW e.i.r.p., no duty-cycle limit, other
hardware).

The identifiers and PHY parameters are defined once in ``protocol`` and
``airtime``; this module only groups them for the tools.
"""

from __future__ import annotations

from dataclasses import dataclass

from .airtime import (
    FIRMWARE_PHY,
    FIRMWARE_PHY_2G4,
    FIRMWARE_PHY_BAND_O,
    FIRMWARE_PHY_RANGE,
    LEGACY_BENCH_PHY,
    RADIO_OVERHEAD_BYTES,
    LoRaPhy,
)
from .protocol import (
    BENCH_ALLOWED_PROFILES,
    DUTY_LIMITED_PROFILES,
    MAX_AIR_PAYLOAD,
    PROFILE_G_SF9_BW812,
    PROFILE_LEGACY_BENCH,
    PROFILE_O_SF5_BW125,
    PROFILE_P_SF5_BW250,
    PROFILE_P_SF6_BW250,
)

LEGACY_PROFILE_ID = PROFILE_LEGACY_BENCH
BAND_P_PROFILE_ID = PROFILE_P_SF5_BW250
BAND_P_SF6_PROFILE_ID = PROFILE_P_SF6_BW250
BAND_O_PROFILE_ID = PROFILE_O_SF5_BW125
BAND_2G4_PROFILE_ID = PROFILE_G_SF9_BW812
#: Profiles lawful for continuous use without an airtime budget.
UNLIMITED_PROFILE_IDS = tuple(sorted(BENCH_ALLOWED_PROFILES))
#: Profiles whose modem refuses sends beyond a duty-cycle budget.
DUTY_LIMITED_PROFILE_IDS = tuple(sorted(DUTY_LIMITED_PROFILES))

#: PHY used by each profile, for airtime estimates only.
PROFILE_PHY = {
    LEGACY_PROFILE_ID: LEGACY_BENCH_PHY,
    BAND_P_PROFILE_ID: FIRMWARE_PHY,
    BAND_P_SF6_PROFILE_ID: FIRMWARE_PHY_RANGE,
    BAND_O_PROFILE_ID: FIRMWARE_PHY_BAND_O,
    BAND_2G4_PROFILE_ID: FIRMWARE_PHY_2G4,
}


@dataclass(frozen=True)
class LinkTiming:
    """Host timing that must follow how long one packet occupies the channel."""

    phy: LoRaPhy
    #: The robot takes the base's burst as over after this long without a packet.
    uplink_quiet_s: float
    #: When the base sends each attempt of a command, from the first one.
    command_offsets_s: tuple[float, ...]
    #: The base holds commands this long after its burst and after each robot
    #: packet, so that the robot can start its next packet and be heard.
    uplink_turn_s: float

    def airtime_s(self, application_size: int) -> float:
        return self.phy.time_on_air_s(application_size + RADIO_OVERHEAD_BYTES)


_MIN_QUIET_S = 0.120
#: From the end of one base packet to the start of the next, with margin: the
#: USB transaction overhead (13 ms at p95, ``rf_budget.HOST_OVERHEAD_S``),
#: service scheduling at both ends and reception.
_QUIET_MARGIN_S = 0.055
_COMMAND_OFFSETS_S = (0.0, 0.3, 0.7)
#: Upper size of a robot packet (telemetry, challenge or ACK), application bytes.
_UPLINK_BYTES = 64


def link_timing(phy: LoRaPhy) -> LinkTiming:
    """Timing for a PHY.

    The robot hears nothing until a packet has ended, so the quiet time must
    exceed the longest packet; otherwise it transmits over the base's next one.
    An ACK waits for that quiet time, so command retries scale with it, or a
    retry would collide with the ACK of the attempt before.
    """
    longest = phy.time_on_air_s(MAX_AIR_PAYLOAD + RADIO_OVERHEAD_BYTES)
    quiet = max(_MIN_QUIET_S, longest + _QUIET_MARGIN_S)
    scale = quiet / _MIN_QUIET_S
    uplink = phy.time_on_air_s(_UPLINK_BYTES + RADIO_OVERHEAD_BYTES)
    return LinkTiming(
        phy=phy,
        uplink_quiet_s=quiet,
        command_offsets_s=tuple(scale * t for t in _COMMAND_OFFSETS_S),
        uplink_turn_s=uplink + _QUIET_MARGIN_S,
    )


#: Used until the modem has reported a known profile.
DEFAULT_LINK_TIMING = link_timing(FIRMWARE_PHY)
_PROFILE_TIMING = {key: link_timing(phy) for key, phy in PROFILE_PHY.items()}


def link_timing_for(profile_id: int | None) -> LinkTiming:
    return _PROFILE_TIMING.get(profile_id, DEFAULT_LINK_TIMING)


#: ``struct`` index of ``profile_id`` in ``protocol.parse_info``.
_INFO_PROFILE_INDEX = 5


def profile_id_from_info(payload: bytes) -> int:
    from .protocol import parse_info

    return int(parse_info(payload)[_INFO_PROFILE_INDEX])


def describe(profile_id: int) -> str:
    names = {
        LEGACY_PROFILE_ID: "legacy 868.3 MHz SF5/BW500 bench profile",
        BAND_P_PROFILE_ID: "band P 869.85 MHz SF5/BW250",
        BAND_P_SF6_PROFILE_ID: "band P 869.85 MHz SF6/BW250",
        BAND_O_PROFILE_ID: "band O 869.525 MHz SF5/BW125 (10 % airtime)",
        BAND_2G4_PROFILE_ID: "2.4 GHz 2482.3 MHz SF9/BW812",
    }
    return names.get(profile_id, f"unknown profile {profile_id}")
