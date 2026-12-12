"""Find the GNSS receiver and the LoRa modem among the serial ports.

``mowgli-base-station detect`` lists serial ports with their stable
``/dev/serial/by-id`` names and USB identities, and can listen on each
candidate receiver port to recognise RTCM3, NMEA and UBX traffic.

It never writes to a port.  Ports that look like the LoRa modem (Espressif
USB serial/JTAG) are never opened: opening a port changes the DTR/RTS lines,
which can reset an ESP32 board.  Receiver ports are opened exclusively, so a
port held by the running service is reported as busy instead of disturbed.
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from host.mowgli_lora.rtcm import RtcmStreamParser

#: Baud rates tried in order on ports where the rate matters (UART bridges and
#: the Pi's own UART).  USB CDC ports ignore the rate, so they get one pass.
BAUD_CANDIDATES = (115200, 460800, 230400, 38400, 9600)
DEFAULT_LISTEN_S = 2.5
BY_ID_DIR = Path("/dev/serial/by-id")
#: Raspberry Pi OS links the GPIO UART here (udev rule from raspberrypi-sys-mods).
PI_UARTS = ("/dev/serial0",)

#: (vid, pid or None) -> (role, description).  Role is "modem", "gnss" or
#: "bridge" (a USB-UART chip: often a UM98x board, sometimes something else).
USB_IDS: dict[tuple[int, int | None], tuple[str, str]] = {
    (0x303A, 0x1001): ("modem", "Espressif USB serial/JTAG (XIAO ESP32-S3 modem?)"),
    (0x1546, 0x01A9): ("gnss", "u-blox GNSS receiver (ZED-F9P family)"),
    (0x1546, 0x01A8): ("gnss", "u-blox GNSS receiver (M8 family)"),
    (0x1546, None): ("gnss", "u-blox device"),
    (0x1A86, 0x7523): ("bridge", "CH340 USB-UART bridge"),
    (0x1A86, 0x55D4): ("bridge", "CH9102 USB-UART bridge"),
    (0x10C4, 0xEA60): ("bridge", "CP210x USB-UART bridge"),
    (0x0403, 0x6001): ("bridge", "FTDI FT232R USB-UART bridge"),
    (0x0403, 0x6015): ("bridge", "FTDI FT231X USB-UART bridge"),
    (0x067B, 0x2303): ("bridge", "PL2303 USB-UART bridge"),
}


@dataclass
class PortInfo:
    device: str
    stable_path: str
    vid: int | None = None
    pid: int | None = None
    serial_number: str | None = None
    manufacturer: str | None = None
    product: str | None = None
    role: str = "unknown"
    description: str = "unknown serial port"
    usb_cdc: bool = False


@dataclass
class ListenResult:
    status: str  # "gnss", "silent", "unrecognised", "busy", "error", "skipped"
    baudrate: int | None = None
    rtcm_types: dict[int, int] = field(default_factory=dict)
    nmea_sentences: dict[str, int] = field(default_factory=dict)
    ubx_frames: int = 0
    bytes_read: int = 0
    detail: str = ""


def classify(vid: int | None, pid: int | None) -> tuple[str, str]:
    if vid is None:
        return "unknown", "no USB identity (built-in UART or virtual port)"
    if (vid, pid) in USB_IDS:
        return USB_IDS[(vid, pid)]
    if (vid, None) in USB_IDS:
        return USB_IDS[(vid, None)]
    return "unknown", f"USB {vid:04x}:{pid or 0:04x}"


def by_id_links(directory: Path = BY_ID_DIR) -> dict[str, str]:
    """Map each real device path to its ``/dev/serial/by-id`` name."""
    links: dict[str, str] = {}
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return links
    for entry in entries:
        try:
            target = os.path.realpath(entry)
        except OSError:
            continue
        links.setdefault(target, str(entry))
    return links


def _real_uart(real: str) -> bool:
    """PL011 and similar SoC UARTs (ttyAMA*), which exist only when enabled."""
    return os.path.basename(real).startswith("ttyAMA")


def _comports() -> list:
    from serial.tools import list_ports

    return list(list_ports.comports())


def discover(
    comports: Callable[[], Iterable] = _comports,
    links: dict[str, str] | None = None,
    pi_uarts: Iterable[str] = PI_UARTS,
) -> list[PortInfo]:
    links = by_id_links() if links is None else links
    aliases: dict[str, str] = {}
    for alias in pi_uarts:
        if os.path.exists(alias):
            aliases.setdefault(os.path.realpath(alias), alias)
    ports: list[PortInfo] = []
    seen: set[str] = set()
    for item in comports():
        device = str(item.device)
        real = os.path.realpath(device)
        if real in seen:
            continue
        vid, pid = getattr(item, "vid", None), getattr(item, "pid", None)
        if vid is None and real not in aliases and not _real_uart(real):
            # Legacy 8250 ports (ttyS0..31 on a PC) are listed whether or not
            # anything is wired to them; only USB ports and the Pi UART count.
            continue
        seen.add(real)
        role, description = classify(vid, pid)
        if vid is None and real in aliases:
            description = "Raspberry Pi GPIO UART"
        ports.append(
            PortInfo(
                device=device,
                stable_path=links.get(real) or aliases.get(real) or device,
                vid=vid,
                pid=pid,
                serial_number=getattr(item, "serial_number", None),
                manufacturer=getattr(item, "manufacturer", None),
                product=getattr(item, "product", None),
                role=role,
                description=description,
                usb_cdc=os.path.basename(real).startswith("ttyACM"),
            )
        )
    for real, alias in aliases.items():
        if real not in seen:
            seen.add(real)
            ports.append(
                PortInfo(
                    device=real,
                    stable_path=alias,
                    description="Raspberry Pi GPIO UART",
                )
            )
    return ports


# ---------------------------------------------------------------------------
# Recognising receiver output without writing anything
# ---------------------------------------------------------------------------


def _nmea_sentences(data: bytes) -> Counter[str]:
    found: Counter[str] = Counter()
    for line in data.split(b"\n"):
        line = line.strip()
        start = line.find(b"$")
        if start < 0:
            continue
        line = line[start:]
        star = line.rfind(b"*")
        if star < 6 or len(line) < star + 3:
            continue
        body, checksum = line[1:star], line[star + 1 : star + 3]
        try:
            expected = int(checksum, 16)
        except ValueError:
            continue
        actual = 0
        for byte in body:
            actual ^= byte
        if actual == expected and body[:5].isalpha():
            found[body[:5].decode("ascii")] += 1
    return found


def _ubx_frames(data: bytes) -> int:
    count, index = 0, 0
    while True:
        index = data.find(b"\xb5\x62", index)
        if index < 0 or index + 8 > len(data):
            return count
        length = data[index + 4] | (data[index + 5] << 8)
        end = index + 6 + length + 2
        if end > len(data):
            return count
        ck_a = ck_b = 0
        for byte in data[index + 2 : index + 6 + length]:
            ck_a = (ck_a + byte) & 0xFF
            ck_b = (ck_b + ck_a) & 0xFF
        if data[end - 2] == ck_a and data[end - 1] == ck_b:
            count += 1
            index = end
        else:
            index += 2


def recognise(data: bytes, baudrate: int | None) -> ListenResult:
    parser = RtcmStreamParser()
    parser.feed(data, 0.0)
    nmea = _nmea_sentences(data)
    ubx = _ubx_frames(data)
    rtcm = dict(sorted(parser.message_types.items()))
    if rtcm or nmea or ubx:
        status = "gnss"
    elif data:
        status = "unrecognised"
    else:
        status = "silent"
    return ListenResult(
        status=status,
        baudrate=baudrate,
        rtcm_types=rtcm,
        nmea_sentences=dict(nmea.most_common()),
        ubx_frames=ubx,
        bytes_read=len(data),
    )


def _open_serial(device: str, baudrate: int):
    import serial

    port = serial.Serial()
    port.port = device
    port.baudrate = baudrate
    port.timeout = 0.2
    port.exclusive = True
    port.open()
    return port


def listen(
    port: PortInfo,
    seconds: float = DEFAULT_LISTEN_S,
    opener: Callable = _open_serial,
    clock: Callable[[], float] = time.monotonic,
) -> ListenResult:
    """Read (never write) from one port and say what it carries."""
    if port.role == "modem":
        return ListenResult("skipped", detail="modem ports are never opened")
    rates = (BAUD_CANDIDATES[0],) if port.usb_cdc else BAUD_CANDIDATES
    best = ListenResult("silent")
    for baudrate in rates:
        try:
            handle = opener(port.device, baudrate)
        except OSError as exc:
            busy = "busy" in str(exc).lower() or "lock" in str(exc).lower()
            return ListenResult(
                "busy" if busy else "error", detail=str(exc).splitlines()[0]
            )
        data = bytearray()
        try:
            deadline = clock() + seconds
            while clock() < deadline and len(data) < 65536:
                data.extend(handle.read(4096) or b"")
        except OSError as exc:
            return ListenResult("error", detail=str(exc).splitlines()[0])
        finally:
            handle.close()
        result = recognise(bytes(data), None if port.usb_cdc else baudrate)
        if result.status == "gnss":
            return result
        if result.status == "unrecognised" and best.status == "silent":
            best = result
    return best


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _suggestions(ports: list[PortInfo], results: dict[str, ListenResult]) -> list[str]:
    lines = []
    gnss = [
        p for p in ports if results.get(p.device, ListenResult("")).status == "gnss"
    ]
    if not gnss:
        gnss = [p for p in ports if p.role == "gnss"]
    modems = [p for p in ports if p.role == "modem"]
    if len(gnss) == 1:
        port = gnss[0]
        lines.append("/etc/mowgli-lora/base-station.yaml:")
        lines.append(f"  gnss.source.device: {port.stable_path}")
        rate = results.get(port.device, ListenResult("")).baudrate
        if rate:
            lines.append(f"  gnss.source.baudrate: {rate}")
    elif len(gnss) > 1:
        lines.append("More than one port carries GNSS data; pick the base receiver.")
    if len(modems) == 1:
        lines.append("/etc/mowgli-lora/base.yaml:")
        lines.append(f"  modem.device: {modems[0].stable_path}")
    elif len(modems) > 1:
        lines.append(
            "More than one Espressif device: unplug all but the base modem, "
            "or check which one is flashed with the modem firmware."
        )
    return lines


def report(
    ports: list[PortInfo], results: dict[str, ListenResult], as_json: bool = False
) -> str:
    if as_json:
        return json.dumps(
            {
                "ports": [
                    asdict(p) | {"listen": asdict(results[p.device])}
                    if p.device in results
                    else asdict(p)
                    for p in ports
                ],
                "suggested": _suggestions(ports, results),
            },
            indent=2,
        )
    if not ports:
        return "No serial ports found. Check the USB cables and `dmesg`."
    out = []
    for port in ports:
        ident = f"{port.vid:04x}:{port.pid or 0:04x}" if port.vid is not None else "-"
        out.append(f"{port.stable_path}")
        out.append(f"  device {port.device}, USB {ident}: {port.description}")
        if port.product or port.manufacturer:
            out.append(f"  {port.manufacturer or ''} {port.product or ''}".rstrip())
        result = results.get(port.device)
        if result is None:
            continue
        if result.status == "gnss":
            at = f" at {result.baudrate} baud" if result.baudrate else ""
            parts = []
            if result.rtcm_types:
                parts.append("RTCM3 " + ",".join(str(t) for t in result.rtcm_types))
            if result.nmea_sentences:
                parts.append("NMEA " + ",".join(result.nmea_sentences))
            if result.ubx_frames:
                parts.append(f"UBX x{result.ubx_frames}")
            out.append(f"  receiver output{at}: {'; '.join(parts)}")
        elif result.status == "busy":
            out.append(f"  busy (in use by another program): {result.detail}")
        elif result.status == "skipped":
            out.append(f"  not opened: {result.detail}")
        elif result.status == "error":
            out.append(f"  cannot read: {result.detail}")
        elif result.status == "unrecognised":
            out.append(f"  {result.bytes_read} bytes, no RTCM3/NMEA/UBX recognised")
        else:
            out.append("  silent")
    suggestions = _suggestions(ports, results)
    if suggestions:
        out.append("")
        out.append("Suggested configuration:")
        out.extend(suggestions)
    return "\n".join(out)


def run_detect(
    listen_seconds: float,
    as_json: bool = False,
    ports: list[PortInfo] | None = None,
    listener: Callable[[PortInfo, float], ListenResult] = listen,
) -> str:
    ports = discover() if ports is None else ports
    results: dict[str, ListenResult] = {}
    if listen_seconds > 0:
        for port in ports:
            results[port.device] = listener(port, listen_seconds)
    return report(ports, results, as_json)
