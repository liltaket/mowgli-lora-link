"""Radio options compared by the simulator (docs/research/RANGE_OPTIONS.md).

Each option fixes band, PHY, correction interval, diet and both ends' e.r.p.
and antennas.  Construction checks the e.r.p. and bandwidth against the
Swedish band table in ``rf_budget`` so a scenario cannot simulate an
unlawful configuration by accident.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from tools.lora_usb.airtime import FIRMWARE_PHY_2G4, LoRaPhy
from tools.lora_usb.rf_budget import BANDS_SE, Emission, bands_for, mw_to_dbm

from .propagation import DIPOLE_GAIN_DBI, Antenna, collinear_elements
from .receiver import RADIOS
from .traffic import DIETS, mean_airtime_fraction

BAND_P_HZ = 869.85e6
BAND_O_HZ = 869.525e6
BAND_2G4_HZ = 2482.3e6
#: Assumed feed loss of a base antenna on a short mast (dipole options).
BASE_CABLE_DB = 0.5
#: Collinear of 5.9 dBd with 1 dB of cable, as in RANGE_OPTIONS.md.
COLLINEAR_DBI = 5.9 + DIPOLE_GAIN_DBI
COLLINEAR_CABLE_DB = 1.0


@dataclass(frozen=True)
class RadioOption:
    name: str
    description: str
    band: str
    frequency_hz: float
    phy: LoRaPhy
    interval_s: float
    diet: str
    base_erp_dbm: float
    base_antenna: Antenna
    robot_erp_dbm: float
    robot_antenna: Antenna
    #: Hard duty-cycle limit (fraction per rolling hour) or None.
    duty_limit: float | None = None
    #: Governor budget as a fraction; at most ``duty_limit``.
    governor_target: float | None = None
    static_interval_s: float = 10.0
    telemetry_interval_s: float = 2.0
    #: Transceiver at both ends, a key of ``receiver.RADIOS``.
    radio: str = "sx1262"

    def __post_init__(self) -> None:
        if self.diet not in DIETS:
            raise ValueError(f"unknown diet {self.diet!r}; choose {sorted(DIETS)}")
        if self.interval_s <= 0 or self.static_interval_s <= 0:
            raise ValueError("intervals must be positive")
        if self.telemetry_interval_s < 0:
            raise ValueError("telemetry interval must be non-negative (0 = off)")
        if self.radio not in RADIOS:
            raise ValueError(f"unknown radio {self.radio!r}; choose {sorted(RADIOS)}")
        max_conducted = RADIOS[self.radio].max_conducted_dbm
        band = next((b for b in BANDS_SE if b.key == self.band), None)
        if band is None:
            raise ValueError(f"unknown band {self.band!r}")
        for side, erp, antenna in (
            ("base", self.base_erp_dbm, self.base_antenna),
            ("robot", self.robot_erp_dbm, self.robot_antenna),
        ):
            conducted = erp - antenna.gain_dbi + DIPOLE_GAIN_DBI + antenna.cable_loss_db
            emission = Emission(
                self.frequency_hz,
                self.phy,
                conducted,
                antenna.gain_dbi,
                antenna.cable_loss_db,
            )
            if band not in bands_for(emission):
                raise ValueError(
                    f"option {self.name}: {self.phy.describe()} at "
                    f"{self.frequency_hz / 1e6:.3f} MHz does not fit band {self.band}"
                )
            if erp > mw_to_dbm(band.max_erp_mw) + 1e-6:
                raise ValueError(
                    f"option {self.name}: {side} e.r.p. {erp:.2f} dBm exceeds band "
                    f"{self.band}'s {band.max_erp_mw:g} mW"
                )
            if conducted > max_conducted + 1e-6:
                raise ValueError(
                    f"option {self.name}: {side} needs {conducted:.1f} dBm "
                    f"conducted; {self.radio} delivers at most "
                    f"{max_conducted:+g} dBm"
                )
        if band.duty_cycle is not None and (
            self.duty_limit is None or self.duty_limit > band.duty_cycle
        ):
            raise ValueError(
                f"option {self.name}: band {self.band} needs duty_limit <= "
                f"{band.duty_cycle}"
            )
        if self.duty_limit is not None:
            target = self.governor_target or self.duty_limit
            if target > self.duty_limit:
                raise ValueError("governor target exceeds the duty-cycle limit")

    @property
    def radio_noise_figure_db(self) -> float:
        return RADIOS[self.radio].noise_figure_db(self.phy)

    @property
    def base_airtime_fraction(self) -> float:
        return mean_airtime_fraction(
            self.phy, self.diet, self.interval_s, self.static_interval_s
        )


def _dipole(cable_db: float = 0.0) -> Antenna:
    return Antenna(DIPOLE_GAIN_DBI, 1, cable_db)


_COLLINEAR = Antenna(
    COLLINEAR_DBI, collinear_elements(COLLINEAR_DBI), COLLINEAR_CABLE_DB
)
#: Antennas a scenario can name (``base_antenna: kit_fpc``).  Gains are
#: manufacturer figures or idealised; none was measured here.
ANTENNAS: dict[str, Antenna] = {
    "dipole": Antenna(DIPOLE_GAIN_DBI, 1, 0.0),
    # Seeed XIAO ESP32S3 & Wio-SX1262 kit: FPC strip 40 x 7 x 1 mm on a 50 mm
    # U.FL lead, "max gain 0.04 dBi" (Seeed wiki).  A tenth of a wavelength
    # long, so modelled as a short dipole.
    "kit_fpc": Antenna(0.04, 1, 0.0, "short"),
    # Seeed 113070002 rod, "868-915 MHz 2 dBi", 195 mm, on the 120 mm
    # SMA-to-U.FL cable 321990397 (cable and connectors assumed 0.3 dB).
    "rod_2dbi": Antenna(2.0, 1, 0.3),
    "collinear": _COLLINEAR,
}

_P_ERP = mw_to_dbm(5)
_O_DIPOLE_ERP = mw_to_dbm(141)
#: 25 mW e.i.r.p.
_G_ERP = mw_to_dbm(25) - DIPOLE_GAIN_DBI
#: +22 dBm conducted - 1 dB cable + 5.9 dBd = 26.9 dBm (490 mW), within 500 mW.
_O_MAX_ERP = min(mw_to_dbm(500), 22.0 - COLLINEAR_CABLE_DB + 5.9)


def _p(name, description, sf, bw, interval, diet) -> RadioOption:
    return RadioOption(
        name,
        description,
        "P",
        BAND_P_HZ,
        LoRaPhy(sf, bw),
        interval,
        diet,
        _P_ERP,
        _dipole(BASE_CABLE_DB),
        _P_ERP,
        _dipole(),
    )


def _o(name, description, collinear, interval, diet) -> RadioOption:
    return RadioOption(
        name,
        description,
        "O",
        BAND_O_HZ,
        LoRaPhy(5, 125_000),
        interval,
        diet,
        _O_MAX_ERP if collinear else _O_DIPOLE_ERP,
        _COLLINEAR if collinear else _dipole(BASE_CABLE_DB),
        _O_DIPOLE_ERP,
        _dipole(),
        duty_limit=0.10,
        governor_target=0.09,
    )


def _g(name, description, interval, diet) -> RadioOption:
    return RadioOption(
        name,
        description,
        "2G4",
        BAND_2G4_HZ,
        FIRMWARE_PHY_2G4,
        interval,
        diet,
        _G_ERP,
        _dipole(BASE_CABLE_DB),
        _G_ERP,
        _dipole(),
        radio="sx1280_fem",
    )


_BUILTIN = (
    _p("p-today", "band P 5 mW, SF5/BW250, full MSM4 every 1 s", 5, 250_000, 1, "full"),
    _p("p-sf7-d2", "band P 5 mW, SF7/BW125, D2 every 2 s", 7, 125_000, 2, "D2"),
    _p("p-sf7-d3", "band P 5 mW, SF7/BW125, D3 every 2 s", 7, 125_000, 2, "D3"),
    _p("p-sf8-d0", "band P 5 mW, SF8/BW125, D0 every 5 s", 8, 125_000, 5, "D0"),
    _o("o141-d1-5s", "band O 141 mW dipole, SF5/BW125, D1 every 5 s", False, 5, "D1"),
    _o("o141-d2-5s", "band O 141 mW dipole, SF5/BW125, D2 every 5 s", False, 5, "D2"),
    _o("o141-d3-3s", "band O 141 mW dipole, SF5/BW125, D3 every 3 s", False, 3, "D3"),
    _o("o141-d4-3s", "band O 141 mW dipole, SF5/BW125, D4 every 3 s", False, 3, "D4"),
    _o("o500-d1-5s", "band O 500 mW collinear, SF5/BW125, D1 every 5 s", True, 5, "D1"),
    _o("o500-d2-5s", "band O 500 mW collinear, SF5/BW125, D2 every 5 s", True, 5, "D2"),
    _o("o500-d3-3s", "band O 500 mW collinear, SF5/BW125, D3 every 3 s", True, 3, "D3"),
    _o("o500-d4-3s", "band O 500 mW collinear, SF5/BW125, D4 every 3 s", True, 3, "D4"),
    _g("g25-d3-1s", "2.4 GHz 25 mW e.i.r.p., SF9/BW812, D3 every 1 s", 1, "D3"),
    _g("g25-d1-2s", "2.4 GHz 25 mW e.i.r.p., SF9/BW812, D1 every 2 s", 2, "D1"),
)

OPTIONS: dict[str, RadioOption] = {option.name: option for option in _BUILTIN}

#: Keys a scenario may override on a built-in option (``use: <name>``).
OVERRIDABLE = {
    "name": str,
    "description": str,
    "interval_s": float,
    "diet": str,
    "spreading_factor": int,
    "bandwidth_hz": float,
    "coding_rate": int,
    "base_erp_dbm": float,
    "base_antenna": str,
    "base_antenna_gain_dbi": float,
    "base_cable_loss_db": float,
    "robot_erp_dbm": float,
    "robot_antenna": str,
    "robot_antenna_gain_dbi": float,
    "robot_cable_loss_db": float,
    "governor_target": float,
    "static_interval_s": float,
    "telemetry_interval_s": float,
}


def derive(base: RadioOption, overrides: dict) -> RadioOption:
    """A built-in option with scenario overrides applied (validated again)."""
    phy = base.phy
    if {"spreading_factor", "bandwidth_hz", "coding_rate"} & overrides.keys():
        phy = LoRaPhy(
            int(overrides.get("spreading_factor", phy.spreading_factor)),
            float(overrides.get("bandwidth_hz", phy.bandwidth_hz)),
            int(overrides.get("coding_rate", phy.coding_rate)),
        )

    def antenna(old: Antenna, prefix: str) -> Antenna:
        preset = overrides.get(f"{prefix}_antenna")
        if preset is not None:
            if preset not in ANTENNAS:
                raise ValueError(
                    f"unknown {prefix}_antenna {preset!r}; choose {sorted(ANTENNAS)}"
                )
            old = ANTENNAS[preset]
        gain = overrides.get(f"{prefix}_antenna_gain_dbi", old.gain_dbi)
        cable = overrides.get(f"{prefix}_cable_loss_db", old.cable_loss_db)
        if old.element == "short":
            return Antenna(gain, 1, cable, "short")
        return Antenna(gain, collinear_elements(gain), cable)

    simple = {
        key: overrides[key]
        for key in (
            "name",
            "description",
            "interval_s",
            "diet",
            "base_erp_dbm",
            "robot_erp_dbm",
            "governor_target",
            "static_interval_s",
            "telemetry_interval_s",
        )
        if key in overrides
    }
    return replace(
        base,
        phy=phy,
        base_antenna=antenna(base.base_antenna, "base"),
        robot_antenna=antenna(base.robot_antenna, "robot"),
        **simple,
    )
