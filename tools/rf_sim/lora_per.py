"""LoRa packet error rate against SNR in AWGN, calibrated to the SX1262 limits.

Symbol error rate: the closed-form approximation of Elshabrawy and Robert,
"Closed-form approximation of LoRa modulation BER performance", IEEE
Communications Letters 22(9), 2018, in the form quoted by Afisiadis, Burg and
Balatsoukas-Stimming, "Coded LoRa frame error rate analysis" (ICC 2020,
arXiv:1911.10245) eq. (4):

``Ps = Q((sqrt(g) - (H^2 - pi^2/12)^(1/4)) / sqrt(H - sqrt(H^2 - pi^2/12) + 0.5))``

with ``H`` the harmonic number ``H_(2^SF - 1)`` and ``g`` the symbol SNR,
``2^SF`` times the SNR in the receive bandwidth (the SNR the SX1262 reports).

Packet error rate:

* CR 4/5 and 4/6 only detect errors, so any symbol error fails the CRC:
  ``PER = 1 - (1 - Ps)^N`` over the ``N`` symbols after the preamble.
* CR 4/7 and 4/8 correct one bit per Hamming codeword.  With ``Pb = Ps/2``
  and codeword error ``Pcw = 1 - (1-Pb)^n - n Pb (1-Pb)^(n-1)``, Afisiadis et
  al. eq. (14): ``PER = 1 - (1 - Pcw)^(N SF / n)``.

Calibration.  The SX1262 datasheet sensitivity, which ``rf_budget``
reproduces with NF 6.5 dB and the SNR limits ``LORA_SNR_LIMIT_DB`` (SF5
-2.5 dB ... SF12 -20 dB), is not tied here to a stated PER.  Each SF's curve
is shifted so PER = 50 % exactly at its SNR limit for a full RTCM fragment
(218 bytes on air, CR 4/5).  If the datasheet's own criterion is stricter
(for example 1 % PER), the real 50 % point lies below the limit and this
calibration is pessimistic by the distance from 50 % to that criterion on the
waterfall (about 1.5 dB from 50 % to 1 % for a full fragment).
"""

from __future__ import annotations

import bisect
import math
from functools import cache

from tools.lora_usb.airtime import RTCM_FRAGMENT_OVERHEAD_BYTES, LoRaPhy
from tools.lora_usb.application import RTCM_FRAGMENT_DATA_SIZE
from tools.lora_usb.rf_budget import LORA_SNR_LIMIT_DB

CALIBRATION_PER = 0.5
CALIBRATION_PAYLOAD_BYTES = RTCM_FRAGMENT_DATA_SIZE + RTCM_FRAGMENT_OVERHEAD_BYTES
_GRID_LOW_DB, _GRID_HIGH_DB, _GRID_STEP_DB = -40.0, 10.0, 0.02


@cache
def harmonic(n: int) -> float:
    return math.fsum(1.0 / k for k in range(1, n + 1))


def q_function(x: float) -> float:
    return 0.5 * math.erfc(x / math.sqrt(2))


def symbol_error_rate(snr_db: float, spreading_factor: int) -> float:
    h = harmonic((1 << spreading_factor) - 1)
    root = math.sqrt(h * h - math.pi**2 / 12)
    gamma = (1 << spreading_factor) * 10 ** (snr_db / 10)
    x = (math.sqrt(gamma) - math.sqrt(root)) / math.sqrt(h - root + 0.5)
    return q_function(x)


def payload_symbols(phy: LoRaPhy, payload_bytes: int) -> float:
    """Symbols after the preamble and sync word (header block included)."""
    fixed = phy.preamble_symbols + (6.25 if phy.spreading_factor <= 6 else 4.25)
    return phy.symbols(payload_bytes) - fixed


def packet_error_rate_awgn(
    snr_db: float, spreading_factor: int, coding_rate: int, symbols: float
) -> float:
    """Uncalibrated PER for ``symbols`` payload symbols."""
    ps = symbol_error_rate(snr_db, spreading_factor)
    if ps <= 0:
        return 0.0
    if coding_rate <= 6:
        return -math.expm1(symbols * math.log1p(-min(ps, 1 - 1e-16)))
    n = coding_rate
    pb = ps / 2
    pcw = 1 - ((1 - pb) ** n + n * pb * (1 - pb) ** (n - 1))
    codewords = symbols * spreading_factor / n
    return -math.expm1(codewords * math.log1p(-min(pcw, 1 - 1e-16)))


def _solve_snr(target: float, sf: int, cr: int, symbols: float) -> float:
    lo, hi = -45.0, 20.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if packet_error_rate_awgn(mid, sf, cr, symbols) > target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


@cache
def calibration_offset_db(spreading_factor: int, bandwidth_hz: float) -> float:
    """dB added to the theoretical curve so PER(limit) = CALIBRATION_PER."""
    ref = LoRaPhy(spreading_factor, bandwidth_hz)
    symbols = payload_symbols(ref, CALIBRATION_PAYLOAD_BYTES)
    snr50 = _solve_snr(CALIBRATION_PER, spreading_factor, 5, symbols)
    return LORA_SNR_LIMIT_DB[spreading_factor] - snr50


def calibrated_per(snr_db: float, phy: LoRaPhy, payload_bytes: int) -> float:
    offset = calibration_offset_db(phy.spreading_factor, phy.bandwidth_hz)
    return packet_error_rate_awgn(
        snr_db - offset,
        phy.spreading_factor,
        phy.coding_rate,
        payload_symbols(phy, payload_bytes),
    )


class PerTable:
    """Tabulated calibrated PER on a 0.02 dB grid, for fast per-packet lookup."""

    def __init__(self) -> None:
        self._tables: dict[tuple, list[float]] = {}
        count = round((_GRID_HIGH_DB - _GRID_LOW_DB) / _GRID_STEP_DB) + 1
        self.grid = [_GRID_LOW_DB + i * _GRID_STEP_DB for i in range(count)]

    def table(self, phy: LoRaPhy, payload_bytes: int) -> list[float]:
        key = (phy, payload_bytes)
        table = self._tables.get(key)
        if table is None:
            table = [calibrated_per(s, phy, payload_bytes) for s in self.grid]
            self._tables[key] = table
        return table

    @staticmethod
    def lookup(table: list[float], snr_db: float) -> float:
        """Linear interpolation in a table from :meth:`table`."""
        if snr_db <= _GRID_LOW_DB:
            return 1.0
        if snr_db >= _GRID_HIGH_DB:
            return 0.0
        pos = (snr_db - _GRID_LOW_DB) / _GRID_STEP_DB
        i = int(pos)
        return table[i] + (table[i + 1] - table[i]) * (pos - i)

    def per(self, snr_db: float, phy: LoRaPhy, payload_bytes: int) -> float:
        return self.lookup(self.table(phy, payload_bytes), snr_db)

    def snr_at_per(self, target: float, phy: LoRaPhy, payload_bytes: int) -> float:
        """SNR where the tabulated PER falls to ``target`` (for reports)."""
        table = self.table(phy, payload_bytes)
        descending = [-p for p in table]
        i = min(bisect.bisect_left(descending, -target), len(table) - 1)
        return self.grid[i]
