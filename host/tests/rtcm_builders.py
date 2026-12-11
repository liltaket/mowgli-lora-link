"""Build CRC-valid RTCM3 frames with a real MSM header for tests."""

from tools.lora_usb.application import crc24q, synthetic_rtcm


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
