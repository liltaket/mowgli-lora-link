"""LoRa USB modem v1 framing and payload helpers (prototype)."""

import struct
from dataclasses import dataclass

MAGIC = b"MU"
VERSION = 1
MAX_AIR_PAYLOAD = 200
MAX_USB_PAYLOAD = 256
MAX_DECODED = 274

HELLO, INFO, RADIO_SEND, RADIO_TX_RESULT = 0x01, 0x81, 0x02, 0x82
GET_LINK_STATUS, LINK_STATUS = 0x03, 0x83
GET_DIAGNOSTICS, DIAGNOSTICS = 0x04, 0x84
GET_RADIO_CONFIG, RADIO_CONFIG = 0x05, 0x85
GET_AIRTIME, AIRTIME = 0x06, 0x86
RADIO_RX, ERROR = 0x90, 0xFF
ERROR_CODE_WRONG_SESSION = 4
#: RADIO_SEND refused by the modem's airtime governor; nothing was sent.
#: ``driver_detail`` is the number of seconds (at least 1) until that packet
#: would fit the budget.
ERROR_CODE_AIRTIME_EXHAUSTED = 9

# INFO capability bits.
CAP_OPAQUE_RADIO = 1 << 0
CAP_RX_METRICS = 1 << 1
CAP_LOCAL_TX_RESULT = 1 << 2
#: Historical 868.3 MHz bench profile (profile id 1). Not set by band-P builds.
CAP_BENCH_PROFILE = 1 << 3
#: The build targets a licence-exempt band within its power limit (band P, band O
#: or 2.4 GHz), not a bench profile.
CAP_REGULATED_PROFILE = 1 << 4
#: The modem answers GET_RADIO_CONFIG.
CAP_RADIO_CONFIG = 1 << 5
#: The modem enforces a duty-cycle budget itself and answers GET_AIRTIME.
CAP_AIRTIME_GOVERNOR = 1 << 6

#: Profile id 1 is reserved for the old 868.3 MHz bench profile.
PROFILE_LEGACY_BENCH = 1
PROFILE_P_SF5_BW250 = 2
PROFILE_P_SF6_BW250 = 3
#: Opt-in band O lane (869.525 MHz, 500 mW e.r.p., at most 10 % airtime).
PROFILE_O_SF5_BW125 = 4
#: Opt-in 2.4 GHz lane (2482.3 MHz, 25 mW e.i.r.p., no duty-cycle limit).
PROFILE_G_SF9_BW812 = 5
PROFILE_NAMES = {
    PROFILE_LEGACY_BENCH: "legacy_868.3_bench",
    PROFILE_P_SF5_BW250: "P_SF5_BW250",
    PROFILE_P_SF6_BW250: "P_SF6_BW250",
    PROFILE_O_SF5_BW125: "O_SF5_BW125",
    PROFILE_G_SF9_BW812: "G_SF9_BW812",
}
#: Profiles whose band has a duty-cycle limit. A modem reporting one of them
#: must also advertise CAP_AIRTIME_GOVERNOR before a host transmits on it.
DUTY_LIMITED_PROFILES = frozenset({PROFILE_O_SF5_BW125})
RADIO_CONFIG_SIZE = 20
AIRTIME_SIZE = 36
#: AIRTIME with the ledger extension, sent by firmware whose governor keeps a
#: persistent airtime ledger.
AIRTIME_LEDGER_SIZE = 48
#: ``AirtimeStatus.ledger_state``: what the modem's last boot found.
#: No ledger record (first boot, erased storage): full warm-up.
LEDGER_NONE = 0
#: Restored from the newest ledger record.
LEDGER_RESTORED = 1
#: Ledger records unreadable, inconsistent or from an incompatible image: full
#: warm-up.
LEDGER_REJECTED = 2
#: Profiles the bench tools accept; the legacy bench profile needs an override.
BENCH_ALLOWED_PROFILES = frozenset(
    {PROFILE_P_SF5_BW250, PROFILE_P_SF6_BW250, PROFILE_G_SF9_BW812}
)


class ProtocolError(ValueError):
    pass


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = (
                ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
            )
    return crc


def cobs_encode(data: bytes) -> bytes:
    if not data:
        return b"\x01"
    out = bytearray([0])
    code = 1
    code_pos = 0
    for byte in data:
        if byte == 0:
            out[code_pos] = code
            code_pos = len(out)
            out.append(0)
            code = 1
        else:
            out.append(byte)
            code += 1
            if code == 0xFF:
                out[code_pos] = code
                code_pos = len(out)
                out.append(0)
                code = 1
    out[code_pos] = code
    return bytes(out)


def cobs_decode(data: bytes) -> bytes:
    if not data:
        raise ProtocolError("empty COBS frame")
    out = bytearray()
    i = 0
    while i < len(data):
        code = data[i]
        if code == 0:
            raise ProtocolError("zero COBS code")
        i += 1
        end = i + code - 1
        if end > len(data):
            raise ProtocolError("truncated COBS frame")
        out.extend(data[i:end])
        i = end
        if code != 0xFF and i < len(data):
            out.append(0)
    return bytes(out)


def encode_frame(
    msg_type: int, session: int, sequence: int, payload: bytes = b""
) -> bytes:
    if (
        not 0 <= msg_type <= 255
        or not 0 < session <= 0xFFFFFFFF
        or not 0 <= sequence <= 0xFFFFFFFF
    ):
        raise ProtocolError("invalid frame identity")
    if len(payload) > MAX_USB_PAYLOAD:
        raise ProtocolError("USB payload too large")
    body = (
        MAGIC
        + bytes((VERSION, msg_type, 0, 0))
        + struct.pack(">IIH", session, sequence, len(payload))
        + payload
    )
    return cobs_encode(body + struct.pack(">H", crc16(body))) + b"\0"


def decode_frame(encoded: bytes) -> tuple[int, int, int, bytes]:
    body = cobs_decode(encoded)
    if len(body) < 18 or len(body) > MAX_DECODED or body[:2] != MAGIC:
        raise ProtocolError("bad USB frame")
    if body[2] != VERSION or body[4] or body[5]:
        raise ProtocolError("unsupported USB header")
    length = struct.unpack_from(">H", body, 14)[0]
    if length > MAX_USB_PAYLOAD or len(body) != 18 + length:
        raise ProtocolError("USB length mismatch")
    if crc16(body[:-2]) != struct.unpack_from(">H", body, len(body) - 2)[0]:
        raise ProtocolError("USB CRC mismatch")
    return (
        body[3],
        struct.unpack_from(">I", body, 6)[0],
        struct.unpack_from(">I", body, 10)[0],
        body[16:-2],
    )


def encode_radio(boot_id: int, air_sequence: int, payload: bytes) -> bytes:
    if (
        not 0 < boot_id <= 0xFFFFFFFF
        or not 0 < air_sequence <= 0xFFFFFFFF
        or not 0 < len(payload) <= MAX_AIR_PAYLOAD
    ):
        raise ProtocolError("invalid radio packet")
    body = (
        b"ML"
        + bytes((1, 1, 0, 0))
        + struct.pack(">IIH", boot_id, air_sequence, len(payload))
        + payload
    )
    return body + struct.pack(">H", crc16(body))


def decode_radio(packet: bytes) -> tuple[int, int, bytes]:
    if len(packet) < 19 or packet[:2] != b"ML" or packet[2:6] != b"\x01\x01\0\0":
        raise ProtocolError("bad radio packet")
    n = struct.unpack_from(">H", packet, 14)[0]
    if (
        not 0 < n <= MAX_AIR_PAYLOAD
        or len(packet) != 18 + n
        or crc16(packet[:-2]) != struct.unpack_from(">H", packet, len(packet) - 2)[0]
    ):
        raise ProtocolError("bad radio packet")
    return struct.unpack_from(">II", packet, 6) + (packet[16:-2],)


def parse_mock_app(payload: bytes) -> tuple[int, int, bytes]:
    if len(payload) < 9 or payload[:2] != b"MB" or payload[2] != 1:
        raise ProtocolError("bad mock application packet")
    n = payload[8]
    if len(payload) != 9 + n:
        raise ProtocolError("mock application length mismatch")
    return payload[3], struct.unpack_from(">I", payload, 4)[0], payload[9:]


def make_mock_app(kind: int, sequence: int, data: bytes) -> bytes:
    if not 0 <= kind <= 255 or len(data) > 191:
        raise ProtocolError("bad mock application payload")
    return (
        b"MB\x01"
        + bytes((kind,))
        + struct.pack(">I", sequence)
        + bytes((len(data),))
        + data
    )


@dataclass(frozen=True)
class Frame:
    msg_type: int
    session: int
    sequence: int
    payload: bytes


def parse_info(p):
    if len(p) != 22:
        raise ProtocolError("bad INFO payload")
    return struct.unpack(">6sI I H B B I", p)


def describe_profile(profile_id: int) -> str:
    return f"{profile_id} ({PROFILE_NAMES.get(profile_id, 'unknown')})"


def check_bench_profile(role: str, profile_id: int, allow_legacy: bool = False) -> str:
    """Return a one-line profile description or raise ProtocolError.

    Profile 1 (the old 868.3 MHz bench profile) is refused unless
    ``allow_legacy`` is set; unknown profile ids are always refused.
    """
    text = f"{role} modem radio profile {describe_profile(profile_id)}"
    if profile_id in BENCH_ALLOWED_PROFILES:
        return text
    if profile_id in DUTY_LIMITED_PROFILES:
        raise ProtocolError(
            f"{text} is refused: its band has a duty-cycle limit that the modem "
            "enforces by refusing sends (and sends nothing for an hour after a "
            "reset); the bench tools need a band-P build"
        )
    if profile_id == PROFILE_LEGACY_BENCH:
        if allow_legacy:
            return text + " [legacy override: not lawful for continuous use]"
        raise ProtocolError(
            f"{text} is refused: the legacy 868.3 MHz bench profile is not "
            "lawful for continuous use; flash a band-P build or pass "
            "--allow-legacy-profile for a short bounded bench run"
        )
    raise ProtocolError(f"{text} is refused: unknown radio profile")


def parse_tx_result(p):
    if len(p) != 12:
        raise ProtocolError("bad TX_RESULT payload")
    return struct.unpack(">III", p)


def parse_radio_rx(p):
    if len(p) < 16:
        raise ProtocolError("bad RADIO_RX payload")
    sender, air, rssi, snr, uptime = struct.unpack_from(">IIhhI", p)
    return sender, air, rssi / 100.0, snr / 100.0, uptime, p[16:]


def parse_link_status(p):
    if len(p) != 36:
        raise ProtocolError("bad LINK_STATUS payload")
    boot, uptime, state = struct.unpack_from(">IIB", p)
    return (boot, uptime, state) + struct.unpack_from(">IIIIII", p, 12)


def parse_diagnostics(p):
    """Decode modem stage counters returned by GET_DIAGNOSTICS (0x04)."""
    if len(p) != 40:
        raise ProtocolError("bad DIAGNOSTICS payload")
    return struct.unpack(">IIIIIIIIII", p)


@dataclass(frozen=True)
class RadioConfig:
    """Compiled radio configuration reported by RADIO_CONFIG (0x85)."""

    frequency_hz: int
    bandwidth_hz: int
    spreading_factor: int
    coding_rate_denominator: int
    preamble_symbols: int
    tx_power_dbm: int
    antenna_gain_cdbi: int
    cable_loss_cdb: int
    #: Computed e.r.p. in hundredths of dBm.
    erp_cdbm: int


def encode_radio_config(config: RadioConfig) -> bytes:
    """Encode a RADIO_CONFIG payload (used by tests and fake modems)."""
    return struct.pack(
        ">IIBBHbBhhh",
        config.frequency_hz,
        config.bandwidth_hz,
        config.spreading_factor,
        config.coding_rate_denominator,
        config.preamble_symbols,
        config.tx_power_dbm,
        0,
        config.antenna_gain_cdbi,
        config.cable_loss_cdb,
        config.erp_cdbm,
    )


def parse_radio_config(p) -> RadioConfig:
    if len(p) != RADIO_CONFIG_SIZE:
        raise ProtocolError("bad RADIO_CONFIG payload")
    (freq, bw, sf, cr, preamble, power, reserved, gain, loss, erp) = struct.unpack(
        ">IIBBHbBhhh", p
    )
    if reserved:
        raise ProtocolError("bad RADIO_CONFIG payload")
    return RadioConfig(freq, bw, sf, cr, preamble, power, gain, loss, erp)


@dataclass(frozen=True)
class AirtimeStatus:
    """Airtime governor state reported by AIRTIME (0x86).

    ``used_ms`` counts every charge the governor still holds against new
    transmissions: after a reset, what it restored from its ledger, or
    without a valid ledger record the whole budget it assumes for the hour
    before the reset (``warmup_remaining_ms`` until that expires).

    The ``ledger_*`` fields are ``None`` for the 36-byte payload of firmware
    without a persistent ledger.
    """

    window_s: int
    bucket_s: int
    #: The band's duty-cycle limit per window (360 000 ms for 10 %).
    limit_ms: int
    #: The compiled budget per window, at most ``limit_ms``.
    budget_ms: int
    used_ms: int
    remaining_ms: int
    warmup_remaining_ms: int
    #: RADIO_SEND requests refused since the modem started (wrapping).
    refused: int
    #: Transmissions measured longer than their lease (wrapping).
    overruns: int
    #: Airtime charged since the modem started (wrapping).
    charged_total_ms: int
    #: LEDGER_NONE, LEDGER_RESTORED or LEDGER_REJECTED.
    ledger_state: int | None = None
    #: Airtime each stored ledger record reserves for the sends after it.
    ledger_reservation_ms: int | None = None
    #: Ledger records stored since the modem started (wrapping).
    ledger_writes: int | None = None
    #: Failed ledger writes or erases since the modem started (wrapping). A send that
    #: needs a record the modem cannot store is refused with AIRTIME_EXHAUSTED.
    ledger_write_failures: int | None = None


_AIRTIME_FORMAT = ">HHIIIIIIII"
_AIRTIME_LEDGER_FORMAT = ">BBHII"


def encode_airtime(status: AirtimeStatus) -> bytes:
    """Encode an AIRTIME payload (used by tests and fake modems).

    The ledger extension is included when ``ledger_state`` is set.
    """
    payload = struct.pack(
        _AIRTIME_FORMAT,
        status.window_s,
        status.bucket_s,
        status.limit_ms,
        status.budget_ms,
        status.used_ms,
        status.remaining_ms,
        status.warmup_remaining_ms,
        status.refused,
        status.overruns,
        status.charged_total_ms,
    )
    if status.ledger_state is None:
        return payload
    return payload + struct.pack(
        _AIRTIME_LEDGER_FORMAT,
        status.ledger_state,
        0,
        status.ledger_reservation_ms or 0,
        status.ledger_writes or 0,
        status.ledger_write_failures or 0,
    )


def parse_airtime(p) -> AirtimeStatus:
    """Parse the 36-byte AIRTIME payload or the 48-byte one with the ledger."""
    if len(p) not in (AIRTIME_SIZE, AIRTIME_LEDGER_SIZE):
        raise ProtocolError("bad AIRTIME payload")
    ledger = ()
    if len(p) == AIRTIME_LEDGER_SIZE:
        state, reserved, reservation_ms, writes, failures = struct.unpack(
            _AIRTIME_LEDGER_FORMAT, p[AIRTIME_SIZE:]
        )
        if reserved:
            raise ProtocolError("bad AIRTIME payload")
        ledger = (state, reservation_ms, writes, failures)
    status = AirtimeStatus(*struct.unpack(_AIRTIME_FORMAT, p[:AIRTIME_SIZE]), *ledger)
    if not status.window_s or not status.bucket_s or status.budget_ms > status.limit_ms:
        raise ProtocolError("bad AIRTIME payload")
    return status


def parse_error(p):
    if len(p) != 5:
        raise ProtocolError("bad ERROR payload")
    return struct.unpack(">HhB", p)


class StreamDecoder:
    """Incremental delimiter decoder; oversized frames are discarded intact."""

    def __init__(self, max_encoded=380):
        self.buffer = bytearray()
        self.discarding = False
        self.max_encoded = max_encoded

    def feed(self, data):
        frames = []
        for byte in data:
            if byte == 0:
                if not self.discarding and self.buffer:
                    try:
                        frames.append(Frame(*decode_frame(bytes(self.buffer))))
                    except ProtocolError:
                        pass
                self.buffer.clear()
                self.discarding = False
            elif not self.discarding:
                self.buffer.append(byte)
                if len(self.buffer) > self.max_encoded:
                    self.buffer.clear()
                    self.discarding = True
        return frames


def split_stream(stream: bytearray, max_encoded: int = 380):
    """Yield valid decoded frames and silently recover at delimiters."""
    decoder = StreamDecoder(max_encoded)
    frames = decoder.feed(stream)
    stream.clear()
    stream.extend(decoder.buffer)
    return frames
