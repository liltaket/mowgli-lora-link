"""In-process stand-in for the USB modem, driven through the real ModemTransport.

It decodes the host's COBS/USB frames and answers like the firmware would:
HELLO -> INFO, GET_DIAGNOSTICS -> DIAGNOSTICS, RADIO_SEND -> RADIO_TX_RESULT
after the LoRa time on air of the payload. One command window at a time, as
the firmware enforces. It is a CPU-load fixture, not a firmware model: it has
no radio, no RX traffic and no failure modes.
"""

from __future__ import annotations

import struct
import time

from tools.lora_usb import protocol
from tools.lora_usb.airtime import LoRaPhy, application_airtime_s

BAND_P_PHY = LoRaPhy(spreading_factor=5, bandwidth_hz=250_000)


class EmulatedModemSerial:
    def __init__(self, phy: LoRaPhy = BAND_P_PHY, *, boot_id: int = 7) -> None:
        self.phy = phy
        self.boot_id = boot_id
        self.decoder = protocol.StreamDecoder()
        self.outbox = bytearray()
        self.scheduled: list[tuple[float, bytes]] = []
        self.radio_busy_until = 0.0
        self.tx_count = 0
        self.air_seconds = 0.0
        self.closed = False

    # pyserial-compatible surface used by ModemTransport ------------------
    def write(self, raw: bytes) -> int:
        now = time.monotonic()
        for frame in self.decoder.feed(raw):
            self._handle(frame, now)
        return len(raw)

    def read(self, _size: int) -> bytes:
        now = time.monotonic()
        due = [item for item in self.scheduled if item[0] <= now]
        if due:
            self.scheduled = [item for item in self.scheduled if item[0] > now]
            for _, encoded in due:
                self.outbox += encoded
        data, self.outbox = bytes(self.outbox), bytearray()
        return data

    def close(self) -> None:
        self.closed = True

    # firmware behaviour ------------------------------------------------------
    def _reply(self, typ: int, frame: protocol.Frame, payload: bytes) -> bytes:
        return protocol.encode_frame(typ, frame.session, frame.sequence, payload)

    def _handle(self, frame: protocol.Frame, now: float) -> None:
        if frame.msg_type == protocol.HELLO:
            info = struct.pack(
                ">6sI I H B B I", b"EMUL01", self.boot_id, 1, 200, 1, 1, 0
            )
            self.outbox += self._reply(protocol.INFO, frame, info)
        elif frame.msg_type == protocol.GET_DIAGNOSTICS:
            self.outbox += self._reply(protocol.DIAGNOSTICS, frame, bytes(40))
        elif frame.msg_type == protocol.RADIO_SEND:
            airtime = application_airtime_s(len(frame.payload), self.phy)
            start = max(now, self.radio_busy_until)
            done = start + airtime
            self.radio_busy_until = done
            self.tx_count += 1
            self.air_seconds += airtime
            result = struct.pack(">III", self.tx_count, int(airtime * 1e6), 0)
            self.scheduled.append(
                (done, self._reply(protocol.RADIO_TX_RESULT, frame, result))
            )
