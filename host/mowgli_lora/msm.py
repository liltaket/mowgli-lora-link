"""MSM4/MSM7 decoding and re-encoding, to thin the correction stream.

The 169-bit header (see :mod:`.rtcm`) is followed by the cell mask, one bit per
satellite and signal, satellite by satellite, then the satellite data and the
signal data.  Each data field is a column: that field for every satellite (or
cell) in mask order, then the next field.  Widths in bits:

====  ==================  ===================================
MSM   satellite data      signal data
====  ==================  ===================================
4     DF397 8, DF398 10   DF400 15, DF401 22, DF402 4,
                          DF420 1, DF403 6 (CNR)
7     DF397 8, extended   DF405 20, DF406 24, DF407 10,
      information 4,      DF420 1, DF408 10 (CNR), DF404 15
      DF398 10, DF399 14
====  ==================  ===================================

Nothing is converted or rounded: every kept field is copied bit for bit, so the
observables of a kept cell are exactly the receiver's.  The RTCM standard is
not freely available; these widths and the signal tables below are those of
RTCM 10403.3 as implemented by the open-source RTKLIB (``rtcm3.c``) and
pyrtcm decoders.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import product

from tools.lora_usb.application import crc24q

from .rtcm import MSM_HEADER_BITS, parse_msm_header

#: RINEX observation code -> signal ID, its position in the DF395 signal mask
#: (1 is the most significant bit).  RTCM 10403.3 tables 3.5-91 (GPS), 3.5-96
#: (GLONASS), 3.5-99 (Galileo), 3.5-102 (SBAS), 3.5-105 (QZSS), 3.5-108
#: (BeiDou; 5D to 1X come from later amendments) and 3.5-108.3 (NavIC).
SIGNAL_IDS: dict[str, dict[str, int]] = {
    "GPS": {
        "1C": 2,
        "1P": 3,
        "1W": 4,
        "2C": 8,
        "2P": 9,
        "2W": 10,
        "2S": 15,
        "2L": 16,
        "2X": 17,
        "5I": 22,
        "5Q": 23,
        "5X": 24,
        "1S": 30,
        "1L": 31,
        "1X": 32,
    },
    "GLONASS": {"1C": 2, "1P": 3, "2C": 8, "2P": 9},
    "Galileo": {
        "1C": 2,
        "1A": 3,
        "1B": 4,
        "1X": 5,
        "1Z": 6,
        "6C": 8,
        "6A": 9,
        "6B": 10,
        "6X": 11,
        "6Z": 12,
        "7I": 14,
        "7Q": 15,
        "7X": 16,
        "8I": 18,
        "8Q": 19,
        "8X": 20,
        "5I": 22,
        "5Q": 23,
        "5X": 24,
    },
    "SBAS": {"1C": 2, "5I": 22, "5Q": 23, "5X": 24},
    "QZSS": {
        "1C": 2,
        "6S": 9,
        "6L": 10,
        "6X": 11,
        "2S": 15,
        "2L": 16,
        "2X": 17,
        "5I": 22,
        "5Q": 23,
        "5X": 24,
        "1S": 30,
        "1L": 31,
        "1X": 32,
    },
    "BeiDou": {
        "2I": 2,
        "2Q": 3,
        "2X": 4,
        "6I": 8,
        "6Q": 9,
        "6X": 10,
        "7I": 14,
        "7Q": 15,
        "7X": 16,
        "5D": 22,
        "5P": 23,
        "5X": 24,
        "7D": 25,
        "1D": 30,
        "1P": 31,
        "1X": 32,
    },
    "NavIC": {"5A": 22},
}

#: Level -> field widths, in transmission order.
_SATELLITE_WIDTHS = {4: (8, 10), 7: (8, 4, 10, 14)}
_CELL_WIDTHS = {4: (15, 22, 4, 1, 6), 7: (20, 24, 10, 1, 10, 15)}
#: Index of the CNR field in the signal data of both levels.
_CNR_FIELD = 4
#: Header bits before the two masks, copied verbatim when re-encoding.
_FIXED_HEADER_BITS = 73
_SATELLITE_MASK_BITS = 64
_SIGNAL_MASK_BITS = 32
#: RTCM limits the cell mask (satellites x signals) to 64 bits.
_MAX_CELL_MASK_BITS = 64


@dataclass(frozen=True)
class Msm:
    """One decoded MSM4 or MSM7.  Field values are kept as bit strings."""

    level: int
    #: The header up to the satellite mask.
    header: str
    #: Satellite and signal IDs set in the masks, ascending.
    satellites: tuple[int, ...]
    signals: tuple[int, ...]
    #: Satellite ID -> its satellite data fields.
    satellite_data: Mapping[int, tuple[str, ...]]
    #: (satellite ID, signal ID) of each observed cell -> its signal data fields.
    cell_data: Mapping[tuple[int, int], tuple[str, ...]]

    def cnr(self, cell: tuple[int, int]) -> int:
        """Raw CNR of a cell (1 dB-Hz in MSM4, 1/16 dB-Hz in MSM7; 0: none)."""
        return int(self.cell_data[cell][_CNR_FIELD], 2)


def _bits(data: bytes) -> str:
    return format(int.from_bytes(data, "big"), f"0{len(data) * 8}b")


def _mask_ids(mask: str) -> tuple[int, ...]:
    return tuple(index for index, bit in enumerate(mask, 1) if bit == "1")


def _mask(ids: Iterable[int], width: int) -> str:
    present = set(ids)
    return "".join("1" if index in present else "0" for index in range(1, width + 1))


def _frame(bits: str) -> bytes:
    """A complete RTCM3 frame whose payload is ``bits``, zero padded."""
    size = (len(bits) + 7) // 8
    payload = int(bits.ljust(size * 8, "0"), 2).to_bytes(size, "big")
    body = bytes((0xD3, size >> 8, size & 0xFF)) + payload
    return body + crc24q(body).to_bytes(3, "big")


def parse_msm(raw: bytes) -> Msm | None:
    """Decode a CRC-validated MSM4 or MSM7 frame.

    Returns ``None`` for every other message and for a payload that does not
    match the layout: too short, more than 64 cell mask bits, or set bits after
    the last field.
    """
    header = parse_msm_header(raw)
    if header is None or header.level not in _CELL_WIDTHS:
        return None
    bits = _bits(raw[3:-3])
    satellites = _mask_ids(bits[_FIXED_HEADER_BITS:][:_SATELLITE_MASK_BITS])
    signals = _mask_ids(
        bits[_FIXED_HEADER_BITS + _SATELLITE_MASK_BITS : MSM_HEADER_BITS]
    )
    mask_size = len(satellites) * len(signals)
    if mask_size > _MAX_CELL_MASK_BITS:
        return None
    cell_mask = bits[MSM_HEADER_BITS : MSM_HEADER_BITS + mask_size]
    cells = [
        cell
        for cell, bit in zip(product(satellites, signals), cell_mask, strict=False)
        if bit == "1"
    ]
    satellite_widths = _SATELLITE_WIDTHS[header.level]
    cell_widths = _CELL_WIDTHS[header.level]
    position = MSM_HEADER_BITS + mask_size
    end = (
        position
        + len(satellites) * sum(satellite_widths)
        + len(cells) * sum(cell_widths)
    )
    if end > len(bits) or "1" in bits[end:]:
        return None

    def columns(keys, widths):
        nonlocal position
        rows = [[] for _ in keys]
        for width in widths:
            for row in rows:
                row.append(bits[position : position + width])
                position += width
        return {key: tuple(row) for key, row in zip(keys, rows, strict=True)}

    satellite_data = columns(satellites, satellite_widths)
    return Msm(
        header.level,
        bits[:_FIXED_HEADER_BITS],
        satellites,
        signals,
        satellite_data,
        columns(cells, cell_widths),
    )


def encode_msm(message: Msm) -> bytes:
    """Serialise to a complete RTCM3 frame with length and CRC24Q."""
    mask_order = list(product(message.satellites, message.signals))
    parts = [
        message.header,
        _mask(message.satellites, _SATELLITE_MASK_BITS),
        _mask(message.signals, _SIGNAL_MASK_BITS),
        "".join("1" if cell in message.cell_data else "0" for cell in mask_order),
    ]
    rows_by_section = (
        [message.satellite_data[satellite] for satellite in message.satellites],
        [message.cell_data[cell] for cell in mask_order if cell in message.cell_data],
    )
    for rows in rows_by_section:
        for column in zip(*rows, strict=True):
            parts.extend(column)
    return _frame("".join(parts))


def empty_msm(raw: bytes) -> bytes:
    """The same MSM with no satellite: every header field kept, masks cleared.

    Works for every MSM level; ``raw`` must carry a complete MSM header.
    """
    masks = "0" * (MSM_HEADER_BITS - _FIXED_HEADER_BITS)
    return _frame(_bits(raw[3:-3])[:_FIXED_HEADER_BITS] + masks)


#: Payload bit offset of DF393, the multiple-message bit.
_MULTIPLE_MESSAGE_BIT = 54


def with_multiple_message(raw: bytes, value: bool) -> bytes:
    """The same MSM with the multiple-message bit set to ``value``.

    Every other bit is kept; only the CRC is recomputed.  ``raw`` must carry a
    complete MSM header.
    """
    bits = _bits(raw[3:-3])
    index = _MULTIPLE_MESSAGE_BIT
    if bits[index] == str(int(value)):
        return raw
    return _frame(bits[:index] + str(int(value)) + bits[index + 1 :])


def _strongest(
    message: Msm,
    satellites: tuple[int, ...],
    cells: list[tuple[int, int]],
    limit: int,
) -> tuple[int, ...]:
    """The ``limit`` satellites with the highest mean CNR over ``cells``."""

    def rank(satellite: int) -> tuple[float, int, int]:
        own = [cell for cell in cells if cell[0] == satellite]
        # A CNR of 0 means "not computed", not a weak signal.
        values = [value for cell in own if (value := message.cnr(cell))]
        mean = sum(values) / len(values) if values else 0.0
        # Ties: the satellite with more signals, then the lower ID.
        return (-mean, -len(own), satellite)

    return tuple(sorted(sorted(satellites, key=rank)[:limit]))


def reduce_msm(
    message: Msm,
    keep_signals: frozenset[int] | None = None,
    max_satellites: int | None = None,
) -> Msm:
    """Drop unwanted signals, then the weakest satellites above the cap.

    ``None`` keeps all.  Returns ``message`` itself when nothing is removed.
    The result has no cells when none of the wanted signals is observed.
    """
    signals = message.signals
    if keep_signals is not None:
        signals = tuple(signal for signal in signals if signal in keep_signals)
    cells = [cell for cell in message.cell_data if cell[1] in signals]
    satellites = message.satellites
    if signals != message.signals:
        observed = {satellite for satellite, _ in cells}
        satellites = tuple(s for s in satellites if s in observed)
    if max_satellites is not None and len(satellites) > max_satellites:
        satellites = _strongest(message, satellites, cells, max_satellites)
    if satellites == message.satellites and signals == message.signals:
        return message
    cells = [cell for cell in cells if cell[0] in satellites]
    used = {signal for _, signal in cells}
    return Msm(
        message.level,
        message.header,
        satellites,
        tuple(signal for signal in signals if signal in used),
        {s: message.satellite_data[s] for s in satellites},
        {cell: message.cell_data[cell] for cell in cells},
    )
