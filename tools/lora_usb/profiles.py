"""Modem RF profile identifiers reported in ``INFO.profile_id``.

Profile 1 is the legacy 868.3 MHz bench profile (not lawful for continuous
operation, see docs/RF_COMPLIANCE_ASSESSMENT.md).  Profiles 2 and 3 are
PTSFS 2025:1 band P (869.85 MHz, <= 5 mW e.r.p., no duty-cycle limit).
"""

from __future__ import annotations

from .airtime import LoRaPhy

LEGACY_PROFILE_ID = 1
BAND_P_PROFILE_ID = 2
BAND_P_SF6_PROFILE_ID = 3
BAND_P_PROFILE_IDS = (BAND_P_PROFILE_ID, BAND_P_SF6_PROFILE_ID)

#: PHY used by each profile, for airtime estimates only.
PROFILE_PHY = {
    LEGACY_PROFILE_ID: LoRaPhy(5, 500_000),
    BAND_P_PROFILE_ID: LoRaPhy(5, 250_000),
    BAND_P_SF6_PROFILE_ID: LoRaPhy(6, 250_000),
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
    }
    return names.get(profile_id, f"unknown profile {profile_id}")
