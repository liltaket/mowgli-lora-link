"""Build and decode CRC-valid RTCM3 frames with real MSM layouts for tests.

The MSM4/MSM7 writer and reader here are deliberately separate from
``host.mowgli_lora.msm``: they address every field by name, so the tests compare
the re-encoder against a second description of the layout.
"""

import random

from tools.lora_usb.application import crc24q, synthetic_rtcm

HEADER_FIELDS = (
    ("message_type", 12),
    ("station_id", 12),
    ("epoch_raw", 30),
    ("multiple_message", 1),
    ("iods", 3),
    ("reserved", 7),
    ("clock_steering", 2),
    ("external_clock", 2),
    ("smoothing", 1),
    ("smoothing_interval", 3),
)
SATELLITE_FIELDS = {
    4: (("rough_ms", 8), ("rough_mod", 10)),
    7: (("rough_ms", 8), ("info", 4), ("rough_mod", 10), ("rough_rate", 14)),
}
SIGNAL_FIELDS = {
    4: (("pseudorange", 15), ("phase", 22), ("lock", 4), ("half", 1), ("cnr", 6)),
    7: (
        ("pseudorange", 20),
        ("phase", 24),
        ("lock", 10),
        ("half", 1),
        ("cnr", 10),
        ("rate", 15),
    ),
}

WEEK_MS = 604_800_000
DAY_MS = 86_400_000


def epoch_field(message_type: int, gps_tow_ms: int) -> int:
    """The MSM epoch time field a receiver sends at ``gps_tow_ms``."""
    base = message_type - message_type % 10
    if base == 1080:  # GLONASS: UTC + 3 h (GPS - 18 s), day of week + time of day
        glonass = (gps_tow_ms - 18_000 + 3 * 3_600_000) % WEEK_MS
        return (glonass // DAY_MS) << 27 | glonass % DAY_MS
    if base == 1120:  # BeiDou time is GPS - 14 s
        return (gps_tow_ms - 14_000) % WEEK_MS
    return gps_tow_ms % WEEK_MS


def _frame(bits: str) -> bytes:
    size = (len(bits) + 7) // 8
    payload = int(bits.ljust(size * 8, "0"), 2).to_bytes(size, "big")
    head = b"\xd3" + bytes(((size >> 8) & 3, size & 0xFF))
    return head + payload + crc24q(head + payload).to_bytes(3, "big")


def observation_frame(
    message_type: int,
    cells,
    *,
    satellites=None,
    signals=None,
    values=None,
    seed: int = 0,
    padding: int = 0,
    **header,
) -> bytes:
    """A complete MSM4 or MSM7 observing ``cells``, (satellite, signal) pairs.

    Every data field is a seeded random value unless ``values`` gives it, as
    ``{(satellite, signal): {name: value}}``.  ``satellites`` and ``signals``
    add mask entries without a cell.
    """
    level = message_type % 10
    cells = sorted(set(cells))
    satellites = sorted(set(satellites or ()) | {sat for sat, _ in cells})
    signals = sorted(set(signals or ()) | {sig for _, sig in cells})
    rng = random.Random(f"{seed}:{message_type}")
    head = {
        "message_type": message_type,
        "station_id": 7,
        "epoch_raw": 123456,
        "multiple_message": 0,
        "iods": 5,
        "reserved": 0,
        "clock_steering": 1,
        "external_clock": 2,
        "smoothing": 1,
        "smoothing_interval": 3,
        **header,
    }
    assert set(head) == {name for name, _ in HEADER_FIELDS}, sorted(head)
    bits = "".join(f"{int(head[name]):0{width}b}" for name, width in HEADER_FIELDS)
    bits += "".join("1" if i in satellites else "0" for i in range(1, 65))
    bits += "".join("1" if i in signals else "0" for i in range(1, 33))
    bits += "".join(
        "1" if (sat, sig) in cells else "0" for sat in satellites for sig in signals
    )
    for name, width in SATELLITE_FIELDS[level]:
        bits += "".join(f"{rng.getrandbits(width):0{width}b}" for _ in satellites)
    for name, width in SIGNAL_FIELDS[level]:
        for cell in cells:
            value = rng.getrandbits(width)
            value = (values or {}).get(cell, {}).get(name, value)
            bits += f"{value:0{width}b}"
    return _frame(bits + "0" * (8 * padding))


def decode_msm(raw: bytes) -> dict:
    """Header, masks and every field of an MSM4/MSM7 frame.

    ``cells`` maps (satellite, signal) to the satellite and signal fields.
    """
    assert len(raw) == ((raw[1] & 3) << 8 | raw[2]) + 6, "length field"
    assert crc24q(raw[:-3]) == int.from_bytes(raw[-3:], "big"), "CRC24Q"
    bits = "".join(f"{byte:08b}" for byte in raw[3:-3])
    position = 0

    def take(width: int) -> int:
        nonlocal position
        assert position + width <= len(bits), "truncated MSM"
        position += width
        return int(bits[position - width : position] or "0", 2)

    header = {name: take(width) for name, width in HEADER_FIELDS}
    level = header["message_type"] % 10
    satellites = [i for i in range(1, 65) if take(1)]
    signals = [i for i in range(1, 33) if take(1)]
    cells = [(sat, sig) for sat in satellites for sig in signals if take(1)]
    satellite_data = {sat: {} for sat in satellites}
    for name, width in SATELLITE_FIELDS[level]:
        for sat in satellites:
            satellite_data[sat][name] = take(width)
    cell_data = {cell: dict(satellite_data[cell[0]]) for cell in cells}
    for name, width in SIGNAL_FIELDS[level]:
        for cell in cells:
            cell_data[cell][name] = take(width)
    assert set(bits[position:]) <= {"0"}, "data after the last field"
    return {
        "header": header,
        "satellites": satellites,
        "signals": signals,
        "cells": cell_data,
        "padding_bits": len(bits) - position,
    }


def msm_frame(
    message_type: int,
    *,
    station_id: int = 7,
    epoch_raw: int = 123456,
    multiple_message: bool = False,
    satellites: int = 5,
    signals: int = 2,
    iods: int = 0,
    total_size: int = 60,
) -> bytes:
    """MSM frame whose header fields are exactly those given (RTCM 10403.x)."""
    bits = message_type
    bits = (bits << 12) | station_id
    bits = (bits << 30) | epoch_raw
    bits = (bits << 1) | int(multiple_message)
    bits = (bits << 3) | iods
    bits = (bits << 7) | 0
    bits = (bits << 2) | 0
    bits = (bits << 2) | 0
    bits = (bits << 1) | 0
    bits = (bits << 3) | 0
    bits = (bits << 64) | int("1" * satellites, 2)
    bits = (bits << 32) | int("1" * signals, 2)
    # 169 bits do not fill 22 bytes; left-align so the first bit is the MSB.
    header = (bits << (22 * 8 - 169)).to_bytes(22, "big")
    payload = header + bytes(max(0, total_size - 6 - 22))
    head = b"\xd3" + bytes(((len(payload) >> 8) & 3, len(payload) & 0xFF))
    return head + payload + crc24q(head + payload).to_bytes(3, "big")


def plain_frame(message_type: int, size: int = 30, seed: int = 0) -> bytes:
    return synthetic_rtcm(message_type, size, seed)
