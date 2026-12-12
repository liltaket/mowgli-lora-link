"""Modem RF profile identifiers reported in ``INFO.profile_id``.

Profile 1 is the legacy 868.3 MHz bench profile (not lawful for continuous
operation, see docs/RF_COMPLIANCE_ASSESSMENT.md).  Profiles 2 and 3 are
PTSFS 2025:1 band P (869.85 MHz, <= 5 mW e.r.p., no duty-cycle limit).
Profile 4 is the opt-in band O lane (869.525 MHz, <= 500 mW e.r.p., <= 10 %
airtime, enforced by the modem's airtime governor).

The identifiers and PHY parameters are defined once in ``protocol`` and
``airtime``; this module only groups them for the tools.
"""

from __future__ import annotations

from .airtime import (
    FIRMWARE_PHY,
    FIRMWARE_PHY_BAND_O,
    FIRMWARE_PHY_RANGE,
    LEGACY_BENCH_PHY,
)
from .protocol import (
    DUTY_LIMITED_PROFILES,
    PROFILE_LEGACY_BENCH,
    PROFILE_O_SF5_BW125,
    PROFILE_P_SF5_BW250,
    PROFILE_P_SF6_BW250,
)

LEGACY_PROFILE_ID = PROFILE_LEGACY_BENCH
BAND_P_PROFILE_ID = PROFILE_P_SF5_BW250
BAND_P_SF6_PROFILE_ID = PROFILE_P_SF6_BW250
BAND_P_PROFILE_IDS = (BAND_P_PROFILE_ID, BAND_P_SF6_PROFILE_ID)
BAND_O_PROFILE_ID = PROFILE_O_SF5_BW125
#: Profiles whose modem refuses sends beyond a duty-cycle budget.
DUTY_LIMITED_PROFILE_IDS = tuple(sorted(DUTY_LIMITED_PROFILES))

#: PHY used by each profile, for airtime estimates only.
PROFILE_PHY = {
    LEGACY_PROFILE_ID: LEGACY_BENCH_PHY,
    BAND_P_PROFILE_ID: FIRMWARE_PHY,
    BAND_P_SF6_PROFILE_ID: FIRMWARE_PHY_RANGE,
    BAND_O_PROFILE_ID: FIRMWARE_PHY_BAND_O,
}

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
    }
    return names.get(profile_id, f"unknown profile {profile_id}")
