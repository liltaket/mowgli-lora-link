"""Synthetic GNSS receiver output for benchmarks and local smoke tests.

The RTCM3 frames have valid framing, message numbers, scenario sizes and
CRC24Q, but their payloads are not real observations. They exercise parsing,
fan-out and scheduling only and must never be described as corrections.

Optional NMEA sentences (GGA/RMC/GSA/GSV with valid checksums) are interleaved
between RTCM3 frames to mimic a receiver that mixes both on one port.
"""

from __future__ import annotations

import argparse
import os
import pty
import socket
import sys
import threading
import time
import tty
from pathlib import Path

from host.mowgli_base.status import encode_rtcm_1005, lla_to_ecef
from tools.lora_usb.application import synthetic_rtcm
from tools.lora_usb.rf_budget import RTCM_SCENARIOS, RtcmMessage

DEFAULT_LATITUDE = 59.0
DEFAULT_LONGITUDE = 18.0


BASE_1005 = encode_rtcm_1005(1, *lla_to_ecef(59.0, 18.0, 64.579))


def scenario_messages(key: str) -> tuple[RtcmMessage, ...]:
    for scenario in RTCM_SCENARIOS:
        if scenario.key == key:
            return scenario.messages
    raise ValueError(f"unknown scenario {key!r}")


def epoch_frames(messages: tuple[RtcmMessage, ...], epoch: int) -> list[bytes]:
    """Frames a receiver would emit in one 1 s epoch."""
    frames = []
    for message in messages:
        period = max(1, round(message.interval_s))
        if epoch % period != 0:
            continue
        if message.message_type == 1005 and message.frame_bytes == 25:
            # A decodable station position, matching the NMEA position below.
            frames.append(BASE_1005)
        else:
            frames.append(
                synthetic_rtcm(message.message_type, message.frame_bytes, seed=epoch)
            )
    return frames


def _nmea(body: str) -> bytes:
    checksum = 0
    for char in body.encode("ascii"):
        checksum ^= char
    return f"${body}*{checksum:02X}\r\n".encode("ascii")


def _coord(value: float, lat: bool) -> tuple[str, str]:
    hemisphere = ("N" if value >= 0 else "S") if lat else ("E" if value >= 0 else "W")
    value = abs(value)
    degrees = int(value)
    minutes = (value - degrees) * 60
    width = 2 if lat else 3
    return f"{degrees:0{width}d}{minutes:010.7f}", hemisphere


def nmea_epoch(
    epoch: int,
    *,
    latitude: float = DEFAULT_LATITUDE,
    longitude: float = DEFAULT_LONGITUDE,
    quality: int = 1,
    satellites: int = 28,
) -> list[bytes]:
    """GGA/RMC/GSA/GSV sentences for one epoch (talker GN/GP)."""
    t = time.gmtime(1_767_225_600 + epoch)
    hhmmss = time.strftime("%H%M%S", t) + ".00"
    ddmmyy = time.strftime("%d%m%y", t)
    lat, ns = _coord(latitude, True)
    lon, ew = _coord(longitude, False)
    sentences = [
        _nmea(
            f"GNGGA,{hhmmss},{lat},{ns},{lon},{ew},{quality},{satellites:02d},"
            "0.6,42.123,M,22.456,M,,"
        ),
        _nmea(f"GNRMC,{hhmmss},A,{lat},{ns},{lon},{ew},0.01,0.0,{ddmmyy},,,A,V"),
        _nmea("GNGSA,A,3,02,05,07,09,13,15,18,20,,,,,1.1,0.6,0.9,1"),
        _nmea("GPGSV,2,1,08,02,45,120,47,05,30,060,44,07,70,200,49,09,15,300,38,1"),
        _nmea("GPGSV,2,2,08,13,55,010,46,15,20,250,40,18,35,150,45,20,10,330,35,1"),
    ]
    return sentences


def epoch_bytes(
    messages: tuple[RtcmMessage, ...], epoch: int, *, nmea: bool
) -> tuple[bytes, bytes]:
    """Return (wire bytes, RTCM-only bytes) for one epoch."""
    frames = epoch_frames(messages, epoch)
    rtcm = b"".join(frames)
    if not nmea:
        return rtcm, rtcm
    sentences = nmea_epoch(epoch)
    wire = bytearray()
    # Interleave so NMEA sits between RTCM frames, as on a shared port.
    for index, frame in enumerate(frames):
        wire += frame
        if index < len(sentences):
            wire += sentences[index]
    for sentence in sentences[len(frames) :]:
        wire += sentence
    return bytes(wire), rtcm


class _Broadcast:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients: list[socket.socket] = []
        self.first_client = threading.Event()

    def add(self, client: socket.socket) -> None:
        with self.lock:
            self.clients.append(client)
        self.first_client.set()

    def send(self, data: bytes) -> None:
        with self.lock:
            for client in list(self.clients):
                try:
                    client.sendall(data)
                except OSError:
                    self.clients.remove(client)
                    client.close()


def _serve_tcp(bind: str, port: int, broadcast: _Broadcast) -> socket.socket:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((bind, port))
    server.listen(8)

    def accept() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            broadcast.add(client)

    threading.Thread(target=accept, daemon=True).start()
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--scenario",
        default="live",
        choices=[s.key for s in RTCM_SCENARIOS],
        help="RTCM content model from tools.lora_usb.rf_budget (default: live)",
    )
    parser.add_argument("--epochs", type=int, default=0, help="0 = run forever")
    parser.add_argument("--rate", type=float, default=1.0, help="epochs per second")
    parser.add_argument("--nmea", action="store_true", help="interleave NMEA")
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--tcp-listen", metavar="HOST:PORT")
    output.add_argument("--pty-link", type=Path, help="create a pty, symlink here")
    output.add_argument("--stdout", action="store_true")
    output.add_argument("--file", type=Path, help="write epochs without timing")
    parser.add_argument(
        "--record", type=Path, help="also write the RTCM-only bytes sent here"
    )
    parser.add_argument(
        "--start-delay",
        type=float,
        default=0.0,
        help="seconds to wait after the first TCP client before streaming",
    )
    args = parser.parse_args(argv)
    if args.rate <= 0:
        parser.error("--rate must be positive")
    messages = scenario_messages(args.scenario)
    record = args.record.open("wb") if args.record else None

    if args.file:
        with args.file.open("wb") as target:
            for epoch in range(args.epochs or 60):
                wire, rtcm = epoch_bytes(messages, epoch, nmea=args.nmea)
                target.write(wire)
                if record:
                    record.write(rtcm)
        return 0

    write = None
    broadcast = None
    server = None
    master = None
    if args.tcp_listen:
        host, _, port = args.tcp_listen.rpartition(":")
        broadcast = _Broadcast()
        server = _serve_tcp(host or "127.0.0.1", int(port), broadcast)
        print(f"listening on {host}:{port}", file=sys.stderr, flush=True)
        broadcast.first_client.wait()
        time.sleep(args.start_delay)
        write = broadcast.send
    elif args.pty_link:
        master, slave = pty.openpty()
        tty.setraw(slave)
        slave_name = os.ttyname(slave)
        if args.pty_link.is_symlink() or args.pty_link.exists():
            args.pty_link.unlink()
        args.pty_link.symlink_to(slave_name)
        print(f"pty {slave_name} -> {args.pty_link}", file=sys.stderr, flush=True)
        time.sleep(args.start_delay)

        def write(data: bytes) -> None:
            os.write(master, data)

    else:

        def write(data: bytes) -> None:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    period = 1.0 / args.rate
    started = time.monotonic()
    epoch = 0
    try:
        while not args.epochs or epoch < args.epochs:
            due = started + epoch * period
            delay = due - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            wire, rtcm = epoch_bytes(messages, epoch, nmea=args.nmea)
            write(wire)
            if record:
                record.write(rtcm)
                record.flush()
            epoch += 1
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        if record:
            record.close()
        if server:
            server.close()
        if master is not None:
            time.sleep(0.5)
            os.close(master)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
