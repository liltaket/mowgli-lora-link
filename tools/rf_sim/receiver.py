"""Receiver noise, external noise and co-channel interference.

Noise is referred to the antenna terminals:

``N = -174 dBm/Hz + 10 log10(B) + 10 log10(f_sys + f_a)``

* ``f_sys`` is the cascade noise factor of feed cable, optional LNA and radio
  by the Friis formula ``F = F1 + (F2 - 1)/G1 + (F3 - 1)/(G1 G2) + ...``
  (Friis, Proc. IRE 32, 1944).  A passive loss L at 290 K has F = L.
* The SX1262 noise figure, 6.5 dB, is the value that makes
  ``-174 + 10 log10(B) + NF + SNR_limit`` reproduce the datasheet
  sensitivity (``tools/lora_usb/rf_budget.py``).  The datasheet figures are
  for Rx boosted gain.  The power-saving gain (the chip's reset default) is
  modelled as a noise-figure penalty, 3 dB by default: an assumption inside
  the up-to-4 dB difference between the datasheet's two sensitivity rows,
  which also differ in RF path.
* ``f_a`` is external (man-made) noise above kT0B.  ITU-R P.372 gives the
  median ``Fam = c - d log10(f_MHz)`` for the environment categories below.
  P.372 states these fits for 0.3-250 MHz; using them at 869 MHz is an
  extrapolation and gives values below kT0B, i.e. negligible.  Adding f_a to
  the receiver's own factor (instead of replacing the 290 K antenna
  temperature) slightly overstates the noise; it keeps the "none" case equal
  to the datasheet's conducted measurement.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable
from dataclasses import dataclass

from tools.lora_usb.airtime import LoRaPhy
from tools.lora_usb.rf_budget import SX1262_NOISE_FIGURE_DB, sx1280_noise_figure_db

#: Assumed noise-figure penalty of Rx power-saving gain against boosted gain.
POWER_SAVING_PENALTY_DB = 3.0

#: ITU-R P.372 man-made noise, ``Fam = c - d log10(f_MHz)`` (c, d).
MAN_MADE_NOISE = {
    "city": (76.8, 27.7),
    "residential": (72.5, 27.7),
    "rural": (67.2, 27.7),
    "quiet_rural": (53.6, 28.6),
}


def db_to_lin(db: float) -> float:
    return 10 ** (db / 10)


def lin_to_db(lin: float) -> float:
    return 10 * math.log10(lin) if lin > 0 else -math.inf


def friis_noise_figure_db(stages) -> float:
    """Cascade noise figure of ``[(noise_figure_db, gain_db), ...]``."""
    total, gain = 0.0, 1.0
    for index, (nf_db, gain_db) in enumerate(stages):
        f = db_to_lin(nf_db)
        total += f if index == 0 else (f - 1) / gain
        gain *= db_to_lin(gain_db)
    return lin_to_db(total)


def man_made_noise_fa_db(category: str, frequency_hz: float) -> float:
    try:
        c, d = MAN_MADE_NOISE[category]
    except KeyError:
        raise ValueError(
            f"unknown man-made noise category {category!r}; "
            f"choose {sorted(MAN_MADE_NOISE)} or none"
        ) from None
    return c - d * math.log10(frequency_hz / 1e6)


@dataclass(frozen=True)
class Radio:
    """A modem's transceiver with any amplifiers on its own board."""

    name: str
    #: Highest power at the board's antenna connector.
    max_conducted_dbm: float
    chip_noise_figure_db: Callable[[LoRaPhy], float]
    #: (noise figure dB, gain dB) of the board's receive amplifier.
    frontend: tuple[float, float] | None = None

    def noise_figure_db(self, phy: LoRaPhy) -> float:
        chip = (self.chip_noise_figure_db(phy), 0.0)
        return friis_noise_figure_db([self.frontend, chip] if self.frontend else [chip])


RADIOS = {
    "sx1262": Radio("sx1262", 22.0, lambda phy: SX1262_NOISE_FIGURE_DB),
    "sx1280": Radio("sx1280", 12.5, sx1280_noise_figure_db),
    # LilyGO T3-S3 SX1280PA: SX1280 behind a CB2401 front end.  Noise figure
    # and gain are the typical values of the CB2401 datasheet (preliminary);
    # losses on the board are not known and not included.
    "sx1280_fem": Radio("sx1280_fem", 20.0, sx1280_noise_figure_db, (3.5, 10.0)),
}


@dataclass(frozen=True)
class Lna:
    """External LNA stage with its own T/R switching (all values assumed)."""

    #: Loss before the LNA: an external T/R switch (about 0.7 dB) and a
    #: band filter that protects the LNA from strong out-of-band signals.
    pre_loss_db: float = 2.0
    noise_figure_db: float = 1.0
    gain_db: float = 17.0
    #: Loss after the LNA: second switch, filter and module connector.
    post_loss_db: float = 1.5


@dataclass(frozen=True)
class ReceiverSetup:
    name: str
    power_saving: bool = False
    #: Robot-side LNA (the base never gets one in these options).
    robot_lna: Lna | None = None
    power_saving_penalty_db: float = POWER_SAVING_PENALTY_DB

    def system_noise_figure_db(
        self,
        cable_loss_db: float,
        robot_side: bool,
        radio_nf_db: float = SX1262_NOISE_FIGURE_DB,
    ) -> float:
        stages = [(cable_loss_db, -cable_loss_db)]
        lna = self.robot_lna if robot_side else None
        if lna is not None:
            stages += [
                (lna.pre_loss_db, -lna.pre_loss_db),
                (lna.noise_figure_db, lna.gain_db),
                (lna.post_loss_db, -lna.post_loss_db),
            ]
        penalty = self.power_saving_penalty_db if self.power_saving else 0.0
        stages.append((radio_nf_db + penalty, 0.0))
        return friis_noise_figure_db(stages)


RECEIVERS = {
    "boosted": ReceiverSetup("boosted"),
    "power_saving": ReceiverSetup("power_saving", power_saving=True),
    "boosted_lna": ReceiverSetup("boosted_lna", robot_lna=Lna()),
    "power_saving_lna": ReceiverSetup(
        "power_saving_lna", power_saving=True, robot_lna=Lna()
    ),
}


def noise_dbm(bandwidth_hz: float, system_nf_db: float, external_fa_db=None) -> float:
    f = db_to_lin(system_nf_db)
    if external_fa_db is not None:
        f += db_to_lin(external_fa_db)
    return -174 + 10 * math.log10(bandwidth_hz) + lin_to_db(f)


@dataclass(frozen=True)
class Interference:
    """Random co-channel SRD bursts at one receiver (all values assumptions).

    Bursts arrive as a Poisson process with fixed length ``burst_s``; the
    rate is chosen so the channel is busy a fraction ``occupancy`` of the
    time.  A packet of length T overlaps at least one burst with probability
    ``1 - exp(-rate (T + burst_s))``.  An overlapping burst's power at the
    antenna is Gaussian in dBm.  It is treated as extra noise after
    ``rejection_db`` (0 dB = noise-like, pessimistic for narrowband FSK
    interferers that LoRa's despreading partly rejects).
    """

    occupancy: float = 0.0
    burst_s: float = 0.1
    power_dbm_mean: float = -110.0
    power_dbm_sigma: float = 10.0
    rejection_db: float = 0.0

    @property
    def rate_hz(self) -> float:
        if self.occupancy <= 0:
            return 0.0
        return -math.log(1 - min(self.occupancy, 0.999999)) / self.burst_s

    def sample_mw(self, rng: random.Random, packet_s: float) -> float:
        rate = self.rate_hz
        if rate <= 0:
            return 0.0
        if rng.random() >= 1 - math.exp(-rate * (packet_s + self.burst_s)):
            return 0.0
        power = rng.gauss(self.power_dbm_mean, self.power_dbm_sigma)
        return db_to_lin(power - self.rejection_db)
