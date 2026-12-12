"""Split one receiver byte stream into RTCM3, NMEA, UBX and Unicore ASCII messages.

GNSS receivers interleave binary RTCM3 with text NMEA and vendor messages on
the same port. A frame is never cut short while its bytes are still
arriving, however slow the link: an incomplete candidate at the head is
abandoned (one byte at a time) only after ``PARTIAL_TIMEOUT_S`` without any
new input. While input flows, a false start resolves by itself: text
candidates end at the first non-printable byte or their length limit, and a
binary candidate fails its CRC or checksum once its declared length has
arrived, after which the real frames behind it are found in the buffer.
RTCM3 framing and CRC24Q use the same rules as ``host.mowgli_lora.rtcm``.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass

from host.mowgli_lora.rtcm import MAX_RTCM3_PAYLOAD, RtcmFrame
from tools.lora_usb.application import rtcm_type, valid_rtcm3

MAX_NMEA_LENGTH = 128
MAX_UNICORE_LINE = 2048
MAX_UBX_PAYLOAD = 2048
PARTIAL_TIMEOUT_S = 0.5
_STARTS = (0xD3, 0x24, 0x23, 0xB5)  # D3, '$', '#', UBX sync 1


@dataclass(frozen=True)
class NmeaSentence:
    text: str  # without the trailing CR LF
    received_at: float

    @property
    def talker_type(self) -> str:
        head = self.text[1:].split(",", 1)[0]
        return head[2:] if len(head) >= 5 else head

    @property
    def fields(self) -> list[str]:
        body = self.text[1:].rsplit("*", 1)[0]
        return body.split(",")


@dataclass(frozen=True)
class UbxMessage:
    msg_class: int
    msg_id: int
    payload: bytes
    received_at: float


@dataclass(frozen=True)
class UnicoreLine:
    text: str
    received_at: float


def nmea_checksum(body: bytes) -> int:
    value = 0
    for byte in body:
        value ^= byte
    return value


def ubx_checksum(data: bytes) -> bytes:
    a = b = 0
    for byte in data:
        a = (a + byte) & 0xFF
        b = (b + a) & 0xFF
    return bytes((a, b))


def ubx_frame(msg_class: int, msg_id: int, payload: bytes) -> bytes:
    body = bytes((msg_class, msg_id)) + len(payload).to_bytes(2, "little") + payload
    return b"\xb5\x62" + body + ubx_checksum(body)


def _printable(data: bytes | bytearray) -> bool:
    return all(0x20 <= byte <= 0x7E for byte in data)


class GnssStreamSplitter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.stats: Counter[str] = Counter()
        self.rtcm_types: Counter[int] = Counter()
        self._last_input_at: float | None = None

    def reset(self) -> None:
        """Forget buffered bytes at a stream boundary (reconnect)."""
        self.buffer.clear()
        self._last_input_at = None
        self.stats["stream_resets"] += 1

    def _drop(self, count: int, reason: str) -> None:
        del self.buffer[:count]
        self.stats[reason] += count

    def feed(
        self, chunk: bytes, received_at: float | None = None
    ) -> list[RtcmFrame | NmeaSentence | UbxMessage | UnicoreLine]:
        """Consume ``chunk``; call with ``b""`` periodically to expire partials."""
        now = time.monotonic() if received_at is None else received_at
        self.stats["input_bytes"] += len(chunk)
        self.buffer.extend(chunk)
        if chunk or self._last_input_at is None:
            self._last_input_at = now
        output: list[RtcmFrame | NmeaSentence | UbxMessage | UnicoreLine] = []
        while self.buffer:
            start = self._next_start()
            if start < 0:
                self._drop(len(self.buffer), "garbage_bytes")
                break
            if start:
                self._drop(start, "garbage_bytes")
            lead = self.buffer[0]
            if lead == 0xD3:
                result = self._rtcm(now)
            elif lead == 0x24:
                result = self._text(now, MAX_NMEA_LENGTH, nmea=True)
            elif lead == 0x23:
                result = self._text(now, MAX_UNICORE_LINE, nmea=False)
            else:
                result = self._ubx(now)
            if result is None:  # incomplete candidate at the head
                assert self._last_input_at is not None
                if now - self._last_input_at < PARTIAL_TIMEOUT_S:
                    break  # bytes are still arriving; wait for the rest
                self._drop(1, "partial_timeout_bytes")
                self.stats["partial_timeouts"] += 1
                continue
            if result is not False:
                output.append(result)
        return output

    def _next_start(self) -> int:
        positions = [self.buffer.find(bytes((byte,))) for byte in _STARTS]
        found = [position for position in positions if position >= 0]
        return min(found) if found else -1

    def _rtcm(self, now: float) -> RtcmFrame | None | bool:
        if len(self.buffer) < 3:
            return None
        if self.buffer[1] & 0xFC:
            self._drop(1, "rtcm_header_failures")
            return False
        length = ((self.buffer[1] & 3) << 8) | self.buffer[2]
        if length > MAX_RTCM3_PAYLOAD:  # unreachable with 10 bits; kept explicit
            self._drop(1, "rtcm_length_failures")
            return False
        total = length + 6
        if len(self.buffer) < total:
            return None
        raw = bytes(self.buffer[:total])
        if not valid_rtcm3(raw):
            self._drop(1, "rtcm_crc_failure_bytes")
            self.stats["rtcm_crc_failures"] += 1
            return False
        del self.buffer[:total]
        message_type = rtcm_type(raw)
        self.stats["rtcm_frames"] += 1
        self.stats["rtcm_bytes"] += total
        self.rtcm_types[message_type] += 1
        return RtcmFrame(raw, message_type, now)

    def _text(
        self, now: float, limit: int, *, nmea: bool
    ) -> NmeaSentence | UnicoreLine | None | bool:
        end = self.buffer.find(b"\n", 1, limit + 1)
        scan = self.buffer[1 : (end if end >= 0 else min(len(self.buffer), limit))]
        if scan.endswith(b"\r"):
            scan = scan[:-1]
        if not _printable(scan):
            self._drop(1, "text_rejected_bytes")
            return False
        if end < 0:
            if len(self.buffer) > limit:
                self._drop(1, "text_rejected_bytes")
                return False
            return None
        line = bytes(self.buffer[:end]).rstrip(b"\r")
        if nmea:
            star = line.rfind(b"*")
            valid = star > 0 and len(line) == star + 3
            if valid:
                try:
                    valid = int(line[star + 1 :], 16) == nmea_checksum(line[1:star])
                except ValueError:
                    valid = False
            if not valid:
                self._drop(1, "nmea_checksum_failure_bytes")
                self.stats["nmea_checksum_failures"] += 1
                return False
        del self.buffer[: end + 1]
        text = line.decode("ascii")
        if nmea:
            self.stats["nmea_sentences"] += 1
            return NmeaSentence(text, now)
        self.stats["unicore_lines"] += 1
        return UnicoreLine(text, now)

    def _ubx(self, now: float) -> UbxMessage | None | bool:
        if len(self.buffer) < 2:
            return None
        if self.buffer[1] != 0x62:
            self._drop(1, "garbage_bytes")
            return False
        if len(self.buffer) < 6:
            return None
        length = int.from_bytes(self.buffer[4:6], "little")
        if length > MAX_UBX_PAYLOAD:
            self._drop(1, "ubx_length_failure_bytes")
            return False
        total = length + 8
        if len(self.buffer) < total:
            return None
        frame = bytes(self.buffer[:total])
        if ubx_checksum(frame[2:-2]) != frame[-2:]:
            self._drop(1, "ubx_checksum_failure_bytes")
            self.stats["ubx_checksum_failures"] += 1
            return False
        del self.buffer[:total]
        self.stats["ubx_messages"] += 1
        return UbxMessage(frame[2], frame[3], frame[6:-2], now)
