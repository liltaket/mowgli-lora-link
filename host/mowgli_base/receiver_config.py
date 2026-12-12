"""Generate, and only on explicit request apply, RTK base configuration.

Nothing here runs at service start-up. ``mowgli-base-station receiver
generate`` prints the configuration; ``receiver apply --yes`` writes it to a
receiver port that no other process holds.

UNVERIFIED: no command here has been sent to a real receiver by this project.
References:

- Unicore "N4 Products Commands and Logs Reference Book" R1.1 (2023-05):
  ``MODE BASE`` (fixed LLA or ECEF; ``TIME`` for survey-in, at most 3600 s
  per table 3-5), ``RTCMxxxx [port] period``, ``UNLOG``, ``SAVECONFIG``.
  RTCM1230 is not in R1.1's supported-message list even though deployed
  UM98x bases emit it.
- u-blox "F9 HPG 1.32 Interface Description" (UBX-22008968 R01):
  UBX-CFG-VALSET, CFG-TMODE-*, CFG-MSGOUT-RTCM_3X_*, CFG-MSGOUT-UBX_NAV_SVIN,
  CFG-<port>OUTPROT-UBX/RTCM3X (UART2 defaults to RTCM3 output only).

``apply`` never persists a partial configuration: the u-blox plan is one
atomic VALSET, and Unicore ``SAVECONFIG`` is sent only after every earlier
command was acknowledged.
"""

from __future__ import annotations

import math
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from host.mowgli_base.status import lla_to_ecef
from host.mowgli_base.stream import (
    GnssStreamSplitter,
    UbxMessage,
    UnicoreLine,
    ubx_frame,
)

RTCM_MSM4 = (1074, 1084, 1094, 1124)
RTCM_MSM7 = (1077, 1087, 1097, 1127)
RTCM_EPHEMERIS = (1019, 1020, 1042, 1044, 1045, 1046)
RTCM_MSM_UNWANTED = (1104, 1107, 1114, 1117)
#: 1005 and 1230 every epoch; the base filter forwards them every 2 s on a
#: band P link and every 10 s on a thinned one.
STATION_INTERVAL_S = 1
DESCRIPTOR_INTERVAL_S = 10
OBSERVATION_INTERVAL_S = 1
UNICORE_MAX_SURVEY_S = 3600  # MODE BASE TIME limit, N4 reference table 3-5


@dataclass(frozen=True)
class BasePosition:
    """Survey-in when ``mode == "survey-in"``, else a fixed ECEF position."""

    mode: str
    ecef_m: tuple[float, float, float] | None = None
    survey_seconds: int = 300
    survey_accuracy_m: float = 2.0
    fixed_accuracy_m: float = 0.05


@dataclass
class ReceiverPlan:
    receiver: str
    text_commands: list[str] = field(default_factory=list)
    ubx_frames: list[bytes] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def position_from_args(
    *,
    survey_seconds: int | None = None,
    survey_accuracy_m: float = 2.0,
    ecef: tuple[float, float, float] | None = None,
    lla: tuple[float, float, float] | None = None,
    fixed_accuracy_m: float = 0.05,
) -> BasePosition:
    chosen = [value is not None for value in (survey_seconds, ecef, lla)]
    if sum(chosen) != 1:
        raise ValueError("choose exactly one of survey-in, --ecef or --lla")
    if survey_seconds is not None:
        if not 60 <= survey_seconds <= 86400:
            raise ValueError("survey-in duration must be 60..86400 s")
        if not 0.01 <= survey_accuracy_m <= 50:
            raise ValueError("survey-in accuracy limit must be 0.01..50 m")
        return BasePosition("survey-in", None, survey_seconds, survey_accuracy_m)
    if lla is not None:
        lat, lon, height = lla
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and -500 <= height <= 9000):
            raise ValueError("--lla must be latitude, longitude, ellipsoidal height")
        ecef = lla_to_ecef(lat, lon, height)
    assert ecef is not None
    radius = math.sqrt(sum(value * value for value in ecef))
    if not 6_300_000 <= radius <= 6_400_000:
        raise ValueError("fixed ECEF position is not near the Earth's surface")
    if not 0.0001 <= fixed_accuracy_m <= 10:
        raise ValueError("fixed position accuracy must be 0.0001..10 m")
    return BasePosition("fixed", tuple(ecef), fixed_accuracy_m=fixed_accuracy_m)  # type: ignore[arg-type]


# --- Unicore UM98x -------------------------------------------------------
UNICORE_PORTS = ("COM1", "COM2", "COM3")


def unicore_plan(
    position: BasePosition,
    *,
    port: str | None = None,
    with_1033: bool = False,
    with_1230: bool = True,
    save: bool = False,
) -> ReceiverPlan:
    if port is not None and port not in UNICORE_PORTS:
        raise ValueError(f"Unicore port must be one of {', '.join(UNICORE_PORTS)}")
    target = f" {port}" if port else ""
    plan = ReceiverPlan("um98x")
    if position.mode == "survey-in":
        if position.survey_seconds > UNICORE_MAX_SURVEY_S:
            raise ValueError(
                f"Unicore MODE BASE TIME accepts at most {UNICORE_MAX_SURVEY_S} s"
            )
        plan.text_commands.append(f"MODE BASE TIME {position.survey_seconds}")
        plan.notes.append(
            "Unicore self-optimising base: the receiver averages its own position "
            "for the given time after every restart. The accuracy limit is not a "
            "Unicore parameter and is ignored."
        )
    else:
        assert position.ecef_m is not None
        x, y, z = position.ecef_m
        plan.text_commands.append(f"MODE BASE {x:.4f} {y:.4f} {z:.4f}")
        plan.notes.append(
            "Fixed position given as WGS84 ECEF metres; Unicore treats a first "
            "value outside +-90 as ECEF X."
        )
    for message in (1006, *RTCM_MSM7, *RTCM_EPHEMERIS, *RTCM_MSM_UNWANTED):
        plan.text_commands.append(f"UNLOG{target} RTCM{message}")
    plan.text_commands.append(f"RTCM1005{target} {STATION_INTERVAL_S}")
    if with_1033:
        plan.text_commands.append(f"RTCM1033{target} {DESCRIPTOR_INTERVAL_S}")
    for message in RTCM_MSM4:
        plan.text_commands.append(f"RTCM{message}{target} {OBSERVATION_INTERVAL_S}")
    if with_1230:
        plan.text_commands.append(f"RTCM1230{target} {STATION_INTERVAL_S}")
        plan.notes.append(
            "RTCM1230 is not listed in the R1.1 reference book; if the receiver "
            "rejects it, regenerate with --no-1230."
        )
    if save:
        plan.text_commands.append("SAVECONFIG")
    else:
        plan.notes.append(
            "Not saved: the receiver forgets this at power-off (use --save)."
        )
    if not port:
        plan.notes.append(
            "No port given: messages go to the port the commands are sent on."
        )
    return plan


# --- u-blox ZED-F9P ------------------------------------------------------
UBX_PORTS = ("UART1", "UART2", "USB")
_TMODE = {
    "MODE": 0x20030001,
    "POS_TYPE": 0x20030002,
    "ECEF_X": 0x40030003,
    "ECEF_Y": 0x40030004,
    "ECEF_Z": 0x40030005,
    "ECEF_X_HP": 0x20030006,
    "ECEF_Y_HP": 0x20030007,
    "ECEF_Z_HP": 0x20030008,
    "FIXED_POS_ACC": 0x4003000F,
    "SVIN_MIN_DUR": 0x40030010,
    "SVIN_ACC_LIMIT": 0x40030011,
}
_SIGNED_KEYS = {
    _TMODE[name]
    for name in ("ECEF_X", "ECEF_Y", "ECEF_Z", "ECEF_X_HP", "ECEF_Y_HP", "ECEF_Z_HP")
}
# CFG-MSGOUT-RTCM_3X_TYPExxxx_<port>: (UART1, UART2, USB)
_MSGOUT = {
    "1005": (0x209102BE, 0x209102BF, 0x209102C0),
    "1074": (0x2091035F, 0x20910360, 0x20910361),
    "1077": (0x209102CD, 0x209102CE, 0x209102CF),
    "1084": (0x20910364, 0x20910365, 0x20910366),
    "1087": (0x209102D2, 0x209102D3, 0x209102D4),
    "1094": (0x20910369, 0x2091036A, 0x2091036B),
    "1097": (0x20910319, 0x2091031A, 0x2091031B),
    "1124": (0x2091036E, 0x2091036F, 0x20910370),
    "1127": (0x209102D7, 0x209102D8, 0x209102D9),
    "1230": (0x20910304, 0x20910305, 0x20910306),
    "4072_0": (0x209102FF, 0x20910300, 0x20910301),
    "4072_1": (0x20910382, 0x20910383, 0x20910384),
    "NAV_SVIN": (0x20910089, 0x2091008A, 0x2091008B),
}
# CFG-<port>OUTPROT-*: (UART1, UART2, USB); HPG 1.32 section 6.9.
_OUTPROT = {
    "UBX": (0x10740001, 0x10760001, 0x10780001),
    "RTCM3X": (0x10740004, 0x10760004, 0x10780004),
}
LAYER_RAM, LAYER_BBR, LAYER_FLASH = 1, 2, 4


def _value_size(key: int) -> int:
    return {1: 1, 2: 1, 3: 2, 4: 4, 5: 8}[(key >> 28) & 0x7]


def encode_valset(pairs: list[tuple[int, int]], layers: int) -> bytes:
    if not 1 <= len(pairs) <= 64:
        raise ValueError("UBX-CFG-VALSET carries 1..64 key/value pairs")
    payload = bytearray((0, layers, 0, 0))
    for key, value in pairs:
        size = _value_size(key)
        signed = key in _SIGNED_KEYS
        payload += struct.pack("<I", key)
        payload += int(value).to_bytes(size, "little", signed=signed)
    return ubx_frame(0x06, 0x8A, bytes(payload))


def split_high_precision(metres: float) -> tuple[int, int]:
    """Metres to (cm, 0.1 mm remainder in -99..99), as CFG-TMODE expects."""
    tenth_mm = round(metres * 10000)
    cm = math.trunc(tenth_mm / 100)
    return cm, tenth_mm - cm * 100


def ublox_plan(
    position: BasePosition,
    *,
    port: str = "USB",
    with_1033: bool = False,
    with_1230: bool = True,
    save: bool = False,
) -> ReceiverPlan:
    if port not in UBX_PORTS:
        raise ValueError(f"u-blox port must be one of {', '.join(UBX_PORTS)}")
    index = UBX_PORTS.index(port)
    layers = LAYER_RAM | ((LAYER_BBR | LAYER_FLASH) if save else 0)
    plan = ReceiverPlan("zed-f9p")
    tmode: list[tuple[int, int]] = []
    if position.mode == "survey-in":
        tmode += [
            (_TMODE["MODE"], 1),
            (_TMODE["SVIN_MIN_DUR"], position.survey_seconds),
            (_TMODE["SVIN_ACC_LIMIT"], round(position.survey_accuracy_m * 10000)),
        ]
    else:
        assert position.ecef_m is not None
        tmode += [(_TMODE["MODE"], 2), (_TMODE["POS_TYPE"], 0)]
        for axis, metres in zip("XYZ", position.ecef_m):
            cm, hp = split_high_precision(metres)
            tmode += [(_TMODE[f"ECEF_{axis}"], cm), (_TMODE[f"ECEF_{axis}_HP"], hp)]
        tmode.append(
            (_TMODE["FIXED_POS_ACC"], round(position.fixed_accuracy_m * 10000))
        )
    rates = {
        "1005": STATION_INTERVAL_S,
        **{str(message): OBSERVATION_INTERVAL_S for message in RTCM_MSM4},
        **{str(message): 0 for message in RTCM_MSM7},
        "1230": STATION_INTERVAL_S if with_1230 else 0,
        "4072_0": 0,
        "4072_1": 0,
        "NAV_SVIN": 1,
    }
    # One VALSET: the receiver applies all of it or none of it (ACK or NAK),
    # so a rejected key can never leave a half-configured or half-saved base.
    output = [(_OUTPROT[name][index], 1) for name in ("UBX", "RTCM3X")]
    messages = [(_MSGOUT[name][index], rate) for name, rate in rates.items()]
    plan.ubx_frames.append(encode_valset(tmode + output + messages, layers))
    plan.notes.append(
        f"Enables UBX and RTCM3 output on {port} (UART2 has UBX output off by "
        "default, which would hide NAV-SVIN). NMEA output is left as it is; it "
        "is off by default on UART2, so the status page then shows no fix details."
    )
    plan.notes.append(
        "Output rates count navigation epochs; the values assume the default "
        "1 Hz navigation rate (CFG-RATE-MEAS 1000 ms)."
    )
    plan.notes.append(
        "The ZED-F9P does not output ephemerides (1019/1020/1042/1044/1045/1046) "
        "or 1104/1107/1114/1117, so nothing needs disabling for them."
    )
    if with_1033:
        plan.notes.append("RTCM 1033 is not offered by the ZED-F9P; skipped.")
    layer_names = (
        "RAM, BBR and flash" if save else "RAM only (lost at power-off; use --save)"
    )
    plan.notes.append(f"Configuration layers: {layer_names}.")
    return plan


def generate(receiver: str, position: BasePosition, **options: Any) -> ReceiverPlan:
    if receiver == "um98x":
        return unicore_plan(position, **options)
    if receiver == "zed-f9p":
        return ublox_plan(
            position, **{k: v for k, v in options.items() if v is not None}
        )
    raise ValueError("receiver must be um98x or zed-f9p")


# --- apply -----------------------------------------------------------------
@dataclass
class ApplyResult:
    sent: int = 0
    acknowledged: int = 0
    rejected: int = 0
    replies: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def all_acknowledged(self) -> bool:
        return self.rejected == 0 and self.acknowledged == self.sent

    @property
    def ok(self) -> bool:
        return self.all_acknowledged and not self.skipped


def apply(
    plan: ReceiverPlan,
    port: Any,
    *,
    reply_timeout_s: float = 1.5,
    clock: Callable[[], float] = time.monotonic,
) -> ApplyResult:
    """Send ``plan`` on an open serial ``port`` and collect replies.

    Unicore replies are matched by the echoed command and ``response: OK``
    (format per the reference book; unverified). u-blox replies are
    UBX-ACK-ACK / UBX-ACK-NAK for class 0x06 id 0x8A.
    """
    splitter = GnssStreamSplitter()
    result = ApplyResult()

    def wait(match: Callable[[object], bool | None]) -> bool | None:
        deadline = clock() + reply_timeout_s
        while clock() < deadline:
            for message in splitter.feed(port.read(256) or b"", clock()):
                text = getattr(message, "text", "")
                if isinstance(message, UnicoreLine) or "response" in text.lower():
                    result.replies.append(text)
                verdict = match(message)
                if verdict is not None:
                    return verdict
        return None

    for command in plan.text_commands:
        word = command.split()[0].upper()
        if word == "SAVECONFIG" and not result.all_acknowledged:
            # Persisting now would make a partial configuration survive restarts.
            result.skipped.append(command)
            result.replies.append(
                "SAVECONFIG not sent: an earlier command was rejected or unanswered"
            )
            continue
        port.write(command.encode("ascii") + b"\r\n")
        result.sent += 1

        def unicore_reply(message: object, word: str = word) -> bool | None:
            text = getattr(message, "text", "")
            if word not in text.upper() or "RESPONSE" not in text.upper():
                return None
            return "OK" in text.upper().split("RESPONSE", 1)[1]

        verdict = wait(unicore_reply)
        if verdict:
            result.acknowledged += 1
        elif verdict is False:
            result.rejected += 1
    for number, frame in enumerate(plan.ubx_frames):
        if not result.all_acknowledged:
            result.skipped.extend(
                f"UBX frame {later + 1}"
                for later in range(number, len(plan.ubx_frames))
            )
            break
        port.write(frame)
        result.sent += 1

        def ubx_reply(message: object, frame: bytes = frame) -> bool | None:
            if not isinstance(message, UbxMessage) or message.msg_class != 0x05:
                return None
            if message.payload[:2] != frame[2:4]:
                return None
            return message.msg_id == 0x01

        verdict = wait(ubx_reply)
        result.replies.append(
            {True: "UBX-ACK-ACK", False: "UBX-ACK-NAK", None: "no UBX reply"}[verdict]
        )
        if verdict:
            result.acknowledged += 1
        elif verdict is False:
            result.rejected += 1
    return result
