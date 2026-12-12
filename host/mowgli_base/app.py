"""``mowgli-base-station``: run the base-station service, or configure a receiver."""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import logging
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from host.mowgli_base import __version__, receiver_config
from host.mowgli_base.auth import BasicAuth, hash_password
from host.mowgli_base.config import BaseStationConfig, load
from host.mowgli_base.detect import DEFAULT_LISTEN_S, run_detect
from host.mowgli_base.gnss_source import GnssSource
from host.mowgli_base.http_api import (
    AppContext,
    ListenerPolicy,
    make_server,
    serve_in_thread,
)
from host.mowgli_base.lora_client import LoraClient, LoraPoller
from host.mowgli_base.ntrip import NtripCaster
from host.mowgli_base.sd_notify import Notifier
from host.mowgli_base.status import BaseStatus
from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.service import TcpRtcmOutput

LOG = logging.getLogger("mowgli_base")
HEARTBEAT_LIMIT_S = 10.0


def listener_policies(config: BaseStationConfig) -> list[ListenerPolicy]:
    policies = [
        ListenerPolicy(
            "local",
            config.http_local.bind,
            config.http_local.port,
            loopback_host_only=True,
        )
    ]
    if config.http_lan.enabled:
        lan = config.http_lan
        policies.append(
            ListenerPolicy(
                "lan",
                lan.bind,
                lan.port,
                auth=BasicAuth(lan.username, lan.password_hash),
            )
        )
    if config.http_connect.enabled:
        connect = config.http_connect
        policies.append(
            ListenerPolicy(
                "connect",
                connect.bind,
                connect.port,
                allowed_peers=[
                    ipaddress.ip_network(peer, strict=False)
                    for peer in connect.allowed_peers
                ],
                freebind=True,
            )
        )
    return policies


class BaseStationApp:
    """Wire the receiver source, fan-out, LoRa poller and HTTP listeners."""

    def __init__(
        self, config: BaseStationConfig, *, serial_factory: Any = None
    ) -> None:
        self.config = config
        self.metrics = Metrics()
        self.status = BaseStatus()
        self.tcp_output = TcpRtcmOutput(
            config.rtcm_output.bind, config.rtcm_output.port, self.metrics
        )
        self.ntrip: NtripCaster | None = None
        if config.ntrip.enabled:
            self.ntrip = NtripCaster(
                config.ntrip.bind,
                config.ntrip.port,
                config.ntrip.mountpoint,
                BasicAuth(config.ntrip.username, config.ntrip.password_hash),
            )
        sinks = [self.tcp_output] + ([self.ntrip] if self.ntrip else [])
        kwargs = {"serial_factory": serial_factory} if serial_factory else {}
        self.source = GnssSource(
            config.gnss, self.status, sinks, self.metrics, **kwargs
        )
        self.lora_client = LoraClient(
            config.lora.url, config.lora.timeout_seconds, config.lora.token_file
        )
        self.lora_poller = LoraPoller(self.lora_client, config.lora.poll_seconds)
        self.context = AppContext(
            status=self.status,
            source=self.source,
            lora_client=self.lora_client,
            lora_poller=self.lora_poller,
            commands_enabled=config.robot_commands_enabled,
            receiver=config.receiver,
            outputs={"tcp": self.tcp_output, "ntrip": self.ntrip},
        )
        self.servers = []
        try:
            for policy in listener_policies(config):
                self.servers.append((policy, make_server(policy, self.context)))
        except OSError:
            self.close()
            raise
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        if self.ntrip:
            self.ntrip.start()
        self.source.start()
        self.lora_poller.start()
        for policy, server in self.servers:
            self.threads.append(serve_in_thread(server, policy.name))
            LOG.info("HTTP %s listener on %s:%s", policy.name, policy.bind, policy.port)
        LOG.info(
            "RTCM3 output on %s:%s; GNSS source %s",
            self.config.rtcm_output.bind,
            self.config.rtcm_output.port,
            self.source.describe(),
        )

    def healthy_for_watchdog(self) -> bool:
        """Process liveness only: a missing receiver is reported, not restarted."""
        heartbeat_age = time.monotonic() - self.source.heartbeat
        return (
            self.source.alive
            and heartbeat_age < HEARTBEAT_LIMIT_S
            and all(thread.is_alive() for thread in self.threads)
            and all(server.reaper.alive for _, server in self.servers)
            and (self.ntrip is None or self.ntrip.alive)
        )

    def close(self) -> None:
        self.source.stop()
        self.lora_poller.stop()
        for _, server in self.servers:
            if self.threads:  # shutdown() blocks unless serve_forever() is running
                server.shutdown()
            server.server_close()
        self.source.join(2.0)
        self.tcp_output.close()
        if self.ntrip:
            self.ntrip.close()


def run(config: BaseStationConfig) -> int:
    logging.basicConfig(
        level=config.logging_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    app = BaseStationApp(config)
    notifier = Notifier()
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    app.start()
    notifier.ready(
        f"serving RTCM3 on {config.rtcm_output.bind}:{config.rtcm_output.port}"
    )
    interval = min(1.0, notifier.watchdog_interval_s or 1.0)
    last_status = ""
    try:
        while not stopped.wait(interval):
            if not app.healthy_for_watchdog():
                LOG.error("internal thread stalled; withholding watchdog ping")
                continue
            notifier.watchdog()
            health = app.context.health()
            if health["ok"]:
                text = "receiver connected, corrections on air"
            elif health["gnss_ok"]:
                text = f"RTCM fresh, LoRa not transmitting ({health['lora_state']})"
            elif health["gnss_connected"]:
                text = "receiver connected, no fresh RTCM"
            else:
                text = "waiting for receiver"
            if text != last_status:
                notifier.status(text)
                LOG.info("status: %s", text)
                last_status = text
    finally:
        notifier.stopping()
        app.close()
    return 0


# --- receiver CLI ------------------------------------------------------------
def _position(args: argparse.Namespace) -> receiver_config.BasePosition:
    return receiver_config.position_from_args(
        survey_seconds=args.survey_in,
        survey_accuracy_m=args.survey_accuracy,
        ecef=tuple(args.ecef) if args.ecef else None,
        lla=tuple(args.lla) if args.lla else None,
        fixed_accuracy_m=args.fixed_accuracy,
    )


def _plan(args: argparse.Namespace) -> receiver_config.ReceiverPlan:
    return receiver_config.generate(
        args.receiver,
        _position(args),
        port=args.receiver_port,
        with_1033=args.with_1033,
        with_1230=not args.no_1230,
        save=args.save,
    )


def _print_notes(plan: receiver_config.ReceiverPlan) -> None:
    print(
        "UNVERIFIED: generated from vendor documentation; not yet tested on a receiver.",
        file=sys.stderr,
    )
    for note in plan.notes:
        print(f"note: {note}", file=sys.stderr)


def _receiver_generate(args: argparse.Namespace) -> int:
    plan = _plan(args)
    _print_notes(plan)
    if plan.text_commands:
        print("\n".join(plan.text_commands))
    if plan.ubx_frames:
        if args.format == "binary":
            sys.stdout.buffer.write(b"".join(plan.ubx_frames))
        else:
            for frame in plan.ubx_frames:
                print(frame.hex(" "))
    return 0


def _receiver_apply(args: argparse.Namespace) -> int:
    plan = _plan(args)
    _print_notes(plan)
    if not args.yes:
        print(
            "refusing to write to the receiver without --yes; review the output of "
            "'receiver generate' first and stop mowgli-base-station so the port is free",
            file=sys.stderr,
        )
        return 2
    import serial

    try:
        port = serial.Serial(
            args.device, baudrate=args.baudrate, timeout=0.1, exclusive=True
        )
    except (serial.SerialException, OSError) as exc:
        print(f"cannot open {args.device} exclusively (is the service running?): {exc}",
              file=sys.stderr)  # fmt: skip
        return 1
    try:
        result = receiver_config.apply(plan, port)
    finally:
        port.close()
    for reply in result.replies:
        print(reply)
    print(
        f"sent {result.sent}, acknowledged {result.acknowledged}, "
        f"rejected {result.rejected}, not sent {len(result.skipped)}",
        file=sys.stderr,
    )
    if result.skipped:
        print("not sent after a failure: " + ", ".join(result.skipped), file=sys.stderr)
    return 0 if result.ok else 1


def _hash_password(args: argparse.Namespace) -> int:
    if args.stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Repeat: "):
            print("passwords differ", file=sys.stderr)
            return 1
    if len(password) < 10:
        print("use at least 10 characters", file=sys.stderr)
        return 1
    print(hash_password(password))
    return 0


def _check_config(args: argparse.Namespace) -> int:
    config = load(args.config)
    for policy in listener_policies(config):
        auth = (
            "basic auth"
            if policy.auth
            else "peer allow-list"
            if policy.allowed_peers
            else "loopback"
        )
        print(f"http {policy.name}: {policy.bind}:{policy.port} ({auth})")
    print(f"rtcm output: {config.rtcm_output.bind}:{config.rtcm_output.port}")
    print(f"ntrip: {'on' if config.ntrip.enabled else 'off'}")
    print(
        f"robot commands: {'enabled' if config.robot_commands_enabled else 'disabled'}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mowgli-base-station",
        description="RTK base-station service: GNSS ingest, RTCM3 on TCP, status and web UI.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="action", required=True)

    run_parser = commands.add_parser("run", help="run the service")
    run_parser.add_argument("--config", required=True, type=Path)
    check = commands.add_parser("check-config", help="validate a config file")
    check.add_argument("--config", required=True, type=Path)

    hasher = commands.add_parser("hash-password", help="hash a password for the config")
    hasher.add_argument("--stdin", action="store_true", help="read one line from stdin")

    detect = commands.add_parser(
        "detect", help="find the receiver and modem serial ports (never writes)"
    )
    detect.add_argument(
        "--listen",
        type=float,
        default=DEFAULT_LISTEN_S,
        metavar="SECONDS",
        help="seconds to listen per port and baud rate; 0 only lists ports",
    )
    detect.add_argument("--json", action="store_true", help="machine-readable output")

    receiver = commands.add_parser(
        "receiver", help="generate or apply base-mode configuration"
    )
    receiver_commands = receiver.add_subparsers(dest="receiver_action", required=True)
    for name in ("generate", "apply"):
        sub = receiver_commands.add_parser(name)
        sub.add_argument("--receiver", required=True, choices=("um98x", "zed-f9p"))
        where = sub.add_mutually_exclusive_group(required=True)
        where.add_argument("--survey-in", type=int, metavar="SECONDS")
        where.add_argument("--ecef", type=float, nargs=3, metavar=("X", "Y", "Z"))
        where.add_argument("--lla", type=float, nargs=3, metavar=("LAT", "LON", "HEIGHT"),
                           help="WGS84 degrees and ellipsoidal height in metres")  # fmt: skip
        sub.add_argument("--survey-accuracy", type=float, default=2.0, metavar="METRES")
        sub.add_argument("--fixed-accuracy", type=float, default=0.05, metavar="METRES")
        sub.add_argument(
            "--receiver-port", help="UM98x COM1..3, or ZED-F9P UART1/UART2/USB"
        )
        sub.add_argument("--with-1033", action="store_true")
        sub.add_argument("--no-1230", action="store_true")
        sub.add_argument(
            "--save", action="store_true", help="persist across power cycles"
        )
        if name == "generate":
            sub.add_argument("--format", choices=("hex", "binary"), default="hex")
        else:
            sub.add_argument("--device", required=True)
            sub.add_argument("--baudrate", type=int, default=115200)
            sub.add_argument(
                "--yes", action="store_true", help="really write to the receiver"
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.action == "run":
            config = load(args.config)
        elif args.action == "check-config":
            return _check_config(args)
        elif args.action == "hash-password":
            return _hash_password(args)
        elif args.action == "detect":
            if args.listen < 0:
                raise ValueError("--listen must be zero or positive")
            print(run_detect(args.listen, args.json))
            return 0
        elif args.receiver_action == "generate":
            return _receiver_generate(args)
        else:
            return _receiver_apply(args)
    except (ValueError, TypeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return run(config)


def entry_point() -> None:
    raise SystemExit(main())
