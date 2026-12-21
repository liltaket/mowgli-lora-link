#!/usr/bin/env python3
"""Install or remove the RTK base station on Raspberry Pi OS (Pi 4 target).

Run from a checkout of this repository:

    sudo python3 host/pi/install_base_station.py \\
        --gnss-device /dev/serial/by-id/usb-...-if00 --receiver um98x \\
        --modem-device /dev/serial/by-id/usb-Espressif_...-if00

Find the device paths first with ``mowgli-base-station detect`` (after a
first install) or ``ls -l /dev/serial/by-id/``.  Without device options the
configuration keeps its placeholders and the services are not started.

What it does, in order:

1. installs ``python3-venv`` (apt) and creates the ``mowgli`` system user;
2. builds the package into a new release directory
   ``/opt/mowgli-lora-link/releases/<stamp>`` as the invoking (non-root)
   user, makes it root-owned, then points ``/opt/mowgli-lora-link/.venv`` at
   it with an atomic symlink swap.  Running services keep working during the
   build; the previous release stays for rollback;
3. creates ``/etc/mowgli-lora/base-station.yaml`` and ``base.yaml`` from the
   examples if they do not exist (existing files are never changed);
4. installs the systemd units and, if asked, RAM journal, hardware watchdog
   and GPIO UART settings;
5. validates the configuration and enables the services when no
   placeholder is left.

Standard library only: it runs before the virtual environment exists.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SERVICE_USER = "mowgli"
OPT = Path("/opt/mowgli-lora-link")
ETC = Path("/etc/mowgli-lora")
UNIT_DIR = Path("/etc/systemd/system")
UNITS = ("mowgli-base-station.service", "mowgli-lora-base.service")
JOURNALD_DROPIN = Path("/etc/systemd/journald.conf.d/50-mowgli-base.conf")
WATCHDOG_DROPIN = Path("/etc/systemd/system.conf.d/50-mowgli-watchdog.conf")
BOOT_DIRS = (Path("/boot/firmware"), Path("/boot"))
KEEP_RELEASES = 2
PLACEHOLDER = "REPLACE_WITH"

GNSS_DEVICE_LINE = "    device: /dev/serial/by-id/usb-REPLACE_WITH_YOUR_RECEIVER-if00\n"
GNSS_BAUD_LINE = "    baudrate: 115200\n"
RECEIVER_LINE = "  receiver: um98x\n"
MODEM_DEVICE_LINE = "  device: /dev/serial/by-id/usb-Espressif_XIAO_ESP32S3_BASE-if00\n"

JOURNALD_TEXT = """\
# Written by mowgli-base-station's installer: keep the journal in RAM so
# continuous logging does not wear the SD card.
[Journal]
Storage=volatile
RuntimeMaxUse=16M
"""
WATCHDOG_TEXT = """\
# Written by mowgli-base-station's installer: the Pi's hardware watchdog
# reboots a hung kernel.  The BCM2835 watchdog allows at most about 15 s.
[Manager]
RuntimeWatchdogSec=15
"""
CHECK_LORA_CONFIG = (
    "import sys; from host.mowgli_lora.config import load; "
    "load(sys.argv[1]); print('base.yaml: OK')"
)
UART_MARK = "# mowgli-base-station: GPIO UART for the GNSS receiver"
UART_BLOCK = f"\n[all]\n{UART_MARK}\nenable_uart=1\ndtoverlay=disable-bt\n"
CONSOLE_RE = re.compile(r"\s*console=(serial0|ttyAMA0|ttyS0),\d+")
COPY_IGNORE = shutil.ignore_patterns(
    ".git", ".venv", "venv", "build", "dist", "*.egg-info", "__pycache__", ".pio"
)


class InstallError(RuntimeError):
    pass


@dataclass
class Runner:
    """Runs (or, in a dry run, prints) external commands."""

    dry_run: bool = False
    log: list[list[str]] = field(default_factory=list)
    execute: Callable[..., subprocess.CompletedProcess] = subprocess.run

    def __call__(
        self, cmd: Sequence[str], *, check: bool = True, user: str | None = None
    ) -> int:
        argv = list(cmd) if user is None else ["runuser", "-u", user, "--", *cmd]
        self.log.append(argv)
        print("+ " + shlex.join(argv), flush=True)
        if self.dry_run:
            return 0
        result = self.execute(argv, check=False)
        if check and result.returncode != 0:
            raise InstallError(
                f"command failed ({result.returncode}): {shlex.join(argv)}"
            )
        return result.returncode


@dataclass
class Plan:
    root: Path  # "/" on a real system; a staging directory in tests
    runner: Runner
    build_user: str | None
    secure: bool = True
    gnss_device: str | None = None
    gnss_baudrate: int | None = None
    receiver: str | None = None
    modem_device: str | None = None
    journald: bool = False
    watchdog: bool = False
    pi_uart: bool = False
    start: bool = True
    system: bool = True  # False: no apt, useradd, chown or systemctl (tests)
    notes: list[str] = field(default_factory=list)

    def path(self, absolute: Path) -> Path:
        return self.root / absolute.relative_to("/")

    def note(self, text: str) -> None:
        self.notes.append(text)
        print(text, flush=True)


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


def preflight(plan: Plan) -> None:
    if sys.version_info < (3, 10):  # noqa: UP036 - runs on the system Python
        raise InstallError("Python 3.10 or newer is required")
    if not (REPO / "pyproject.toml").is_file():
        raise InstallError(f"not a checkout of this repository: {REPO}")
    if plan.system and not plan.runner.dry_run and os.geteuid() != 0:
        raise InstallError("run with sudo")
    if plan.system and plan.build_user in (None, "root"):
        raise InstallError(
            "run with sudo from a normal account (or pass --build-user): the "
            "package is built without root rights"
        )
    if plan.build_user is not None:
        try:
            pwd.getpwnam(plan.build_user)
        except KeyError as exc:
            raise InstallError(f"no such user: {plan.build_user}") from exc
    if plan.system and not Path("/etc/debian_version").exists():
        plan.note("warning: not a Debian-based system; continuing")


def system_packages(plan: Plan) -> None:
    if not plan.system:
        return
    plan.runner(["apt-get", "update"])
    plan.runner(["apt-get", "install", "--yes", "python3-venv"])


def service_user(plan: Plan) -> None:
    if not plan.system:
        return
    try:
        pwd.getpwnam(SERVICE_USER)
    except KeyError:
        plan.runner(
            ["useradd", "--system", "--home", "/nonexistent", "--shell",
             "/usr/sbin/nologin", SERVICE_USER]
        )  # fmt: skip


def _mkdir(plan: Plan, path: Path, mode: int, group: str | None = None) -> None:
    target = plan.path(path)
    if not plan.runner.dry_run:
        target.mkdir(parents=True, exist_ok=True)
        target.chmod(mode)
    if plan.system and group:
        plan.runner(["chown", f"root:{group}", str(target)])


def build_release(plan: Plan) -> Path:
    """Build a new release as the build user; return its directory."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    release = OPT / "releases" / stamp
    target = plan.path(release)
    _mkdir(plan, OPT, 0o755)
    _mkdir(plan, OPT / "releases", 0o755)
    if plan.runner.dry_run:
        print(f"+ build release {target}")
        return release
    if target.exists():
        raise InstallError(f"release already exists: {target}")
    target.mkdir()
    staging = Path(tempfile.mkdtemp(prefix="mowgli-base-src-"))
    try:
        source = staging / "src"
        shutil.copytree(REPO, source, ignore=COPY_IGNORE)
        if plan.system:
            plan.runner(["chown", "-R", plan.build_user, str(staging), str(target)])
        extra = "[secure]" if plan.secure else ""
        venv = target / "venv"
        plan.runner([sys.executable, "-m", "venv", str(venv)], user=plan.build_user)
        plan.runner(
            [str(venv / "bin" / "python"), "-m", "pip", "install",
             "--disable-pip-version-check", "--no-input", f"{source}{extra}"],
            user=plan.build_user,
        )  # fmt: skip
        if plan.system:
            plan.runner(["chown", "-R", "root:root", str(target)])
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return release


def activate_release(plan: Plan, release: Path) -> None:
    link = plan.path(OPT / ".venv")
    if plan.runner.dry_run:
        print(f"+ ln -sfn {release / 'venv'} {link}")
        return
    if link.exists() and not link.is_symlink():
        # An install from the manual instructions: keep it for rollback.
        legacy = link.with_name(".venv.manual")
        if legacy.exists():
            shutil.rmtree(legacy)
        link.rename(legacy)
        plan.note(f"kept the previous manual install as {legacy}")
    temporary = link.with_name(".venv.new")
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    # Relative, so the link is right in a staged image and on the device.
    temporary.symlink_to(Path("releases") / release.name / "venv")
    os.replace(temporary, link)
    releases = sorted(p for p in plan.path(OPT / "releases").iterdir() if p.is_dir())
    for old in releases[:-KEEP_RELEASES]:
        shutil.rmtree(old)


def _render(example: Path, replacements: list[tuple[str, str]]) -> str:
    text = example.read_text()
    for old, new in replacements:
        if old not in text:
            raise InstallError(
                f"{example.name}: expected line not found: {old.strip()}"
            )
        text = text.replace(old, new, 1)
    return text


def write_configs(plan: Plan) -> None:
    _mkdir(plan, ETC, 0o750, group=SERVICE_USER)
    station: list[tuple[str, str]] = []
    if plan.gnss_device:
        station.append((GNSS_DEVICE_LINE, f"    device: {plan.gnss_device}\n"))
    if plan.gnss_baudrate:
        station.append((GNSS_BAUD_LINE, f"    baudrate: {plan.gnss_baudrate}\n"))
    if plan.receiver:
        station.append((RECEIVER_LINE, f"  receiver: {plan.receiver}\n"))
    base: list[tuple[str, str]] = []
    if plan.modem_device:
        base.append((MODEM_DEVICE_LINE, f"  device: {plan.modem_device}\n"))
    for name, example, replacements in (
        ("base-station.yaml", "base-station.example.yaml", station),
        ("base.yaml", "base.example.yaml", base),
    ):
        target = plan.path(ETC / name)
        if target.exists():
            if replacements:
                plan.note(
                    f"kept existing {ETC / name}; edit it yourself to change devices"
                )
            continue
        text = _render(REPO / "host" / "config" / example, replacements)
        if plan.runner.dry_run:
            print(f"+ write {target}")
            continue
        target.write_text(text)
        target.chmod(0o640)
        if plan.system:
            plan.runner(["chown", f"root:{SERVICE_USER}", str(target)])


def _write_file(plan: Plan, path: Path, text: str, mode: int = 0o644) -> None:
    target = plan.path(path)
    if plan.runner.dry_run:
        print(f"+ write {target}")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    target.chmod(mode)


def install_units(plan: Plan) -> None:
    for unit in UNITS:
        _write_file(
            plan, UNIT_DIR / unit, (REPO / "host" / "systemd" / unit).read_text()
        )
    if plan.journald:
        _write_file(plan, JOURNALD_DROPIN, JOURNALD_TEXT)
    if plan.watchdog:
        _write_file(plan, WATCHDOG_DROPIN, WATCHDOG_TEXT)


def _backup(path: Path) -> None:
    backup = path.with_name(path.name + ".mowgli-bak")
    if not backup.exists():
        shutil.copy2(path, backup)


def configure_pi_uart(plan: Plan) -> bool:
    """Free the PL011 UART for the receiver.  Returns True if a reboot is needed."""
    boot = next(
        (plan.path(d) for d in BOOT_DIRS if (plan.path(d) / "config.txt").exists()),
        None,
    )
    if boot is None:
        raise InstallError(
            "no config.txt in /boot/firmware or /boot: is this a Raspberry Pi?"
        )
    changed = False
    config = boot / "config.txt"
    text = config.read_text()
    if UART_MARK not in text:
        if not plan.runner.dry_run:
            _backup(config)
            config.write_text(text.rstrip("\n") + "\n" + UART_BLOCK)
        print(f"+ append GPIO UART settings to {config}")
        changed = True
    cmdline = boot / "cmdline.txt"
    if cmdline.exists():
        line = cmdline.read_text()
        stripped = CONSOLE_RE.sub("", line).strip() + "\n"
        if stripped != line:
            if not plan.runner.dry_run:
                _backup(cmdline)
                cmdline.write_text(stripped)
            print(f"+ remove the serial login console from {cmdline}")
            changed = True
    if plan.system:
        plan.runner(["systemctl", "disable", "hciuart.service"], check=False)
    return changed


def validate_and_start(plan: Plan) -> None:
    venv_bin = OPT / ".venv" / "bin"
    pending = []
    for name in ("base-station.yaml", "base.yaml"):
        target = plan.path(ETC / name)
        if plan.runner.dry_run and not target.exists():
            continue
        if (
            PLACEHOLDER in target.read_text()
            or "XIAO_ESP32S3_BASE" in target.read_text()
        ):
            pending.append(str(ETC / name))
    if plan.system:
        plan.runner(
            [str(venv_bin / "mowgli-base-station"), "check-config", "--config",
             str(ETC / "base-station.yaml")]
        )  # fmt: skip
        if not pending:
            plan.runner(
                [str(venv_bin / "python"), "-c", CHECK_LORA_CONFIG,
                 str(ETC / "base.yaml")]
            )  # fmt: skip
        plan.runner(["systemctl", "daemon-reload"])
    if pending:
        plan.note(
            "not starting: set the device paths in "
            + " and ".join(pending)
            + " (find them with: "
            + str(venv_bin / "mowgli-base-station")
            + " detect), then: sudo systemctl enable --now "
            + " ".join(UNITS)
        )
        return
    if plan.system and plan.start:
        plan.runner(["systemctl", "enable", "--now", *UNITS])
        plan.runner(["systemctl", "restart", *UNITS])


def install(plan: Plan) -> None:
    preflight(plan)
    system_packages(plan)
    service_user(plan)
    release = build_release(plan)
    activate_release(plan, release)
    write_configs(plan)
    install_units(plan)
    reboot = configure_pi_uart(plan) if plan.pi_uart else False
    if plan.system and plan.journald:
        plan.runner(["systemctl", "restart", "systemd-journald"], check=False)
    if plan.system and plan.watchdog:
        plan.runner(["systemctl", "daemon-reexec"], check=False)
    validate_and_start(plan)
    if reboot:
        plan.note("reboot to apply the UART settings: sudo reboot")


def uninstall(plan: Plan) -> None:
    if plan.system:
        plan.runner(["systemctl", "disable", "--now", *UNITS], check=False)
    for path in [UNIT_DIR / u for u in UNITS] + [JOURNALD_DROPIN, WATCHDOG_DROPIN]:
        target = plan.path(path)
        if target.exists():
            print(f"+ rm {target}")
            if not plan.runner.dry_run:
                target.unlink()
    target = plan.path(OPT)
    if target.exists():
        print(f"+ rm -r {target}")
        if not plan.runner.dry_run:
            shutil.rmtree(target)
    if plan.system:
        plan.runner(["systemctl", "daemon-reload"], check=False)
    plan.note(
        f"kept {ETC} (configuration and pairing secrets); remove it yourself if wanted"
    )


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install the Mowgli RTK base station on Raspberry Pi OS."
    )
    parser.add_argument(
        "--gnss-device", help="receiver port, e.g. /dev/serial/by-id/..."
    )
    parser.add_argument(
        "--gnss-baudrate", type=int, help="receiver baud rate (UART only)"
    )
    parser.add_argument("--receiver", choices=("um98x", "zed-f9p", "generic"))
    parser.add_argument("--modem-device", help="LoRa modem port, /dev/serial/by-id/...")
    parser.add_argument("--no-secure", action="store_true",
                        help="skip the OSCORE extras (robot commands stay off)")  # fmt: skip
    parser.add_argument("--build-user", default=os.environ.get("SUDO_USER"),
                        help="account that builds the package (default: the sudo user)")  # fmt: skip
    parser.add_argument("--journald-volatile", action="store_true",
                        help="keep the system journal in RAM")  # fmt: skip
    parser.add_argument("--hardware-watchdog", action="store_true",
                        help="let the Pi's hardware watchdog reboot a hung kernel")  # fmt: skip
    parser.add_argument("--pi-uart", action="store_true",
                        help="free the GPIO UART for a receiver on pins 8/10 (reboot needed)")  # fmt: skip
    parser.add_argument(
        "--no-start", action="store_true", help="install but do not start"
    )
    parser.add_argument("--uninstall", action="store_true",
                        help="remove the program and units; keep /etc/mowgli-lora")  # fmt: skip
    parser.add_argument("--dry-run", action="store_true", help="print the actions only")
    parser.add_argument("--root", type=Path, default=Path("/"), help=argparse.SUPPRESS)
    return parser


def plan_from_args(args: argparse.Namespace, runner: Runner | None = None) -> Plan:
    for name in ("gnss_device", "modem_device"):
        value = getattr(args, name)
        if value is not None and (not value.startswith("/dev/") or "\n" in value):
            raise InstallError(f"--{name.replace('_', '-')} must be a /dev path")
    if args.modem_device is not None and not args.modem_device.startswith(
        "/dev/serial/by-id/"
    ):
        # mowgli-lora-base refuses anything else: ttyACM numbers change.
        raise InstallError("--modem-device must be a /dev/serial/by-id/... path")
    if args.gnss_baudrate is not None and not 1200 <= args.gnss_baudrate <= 4_000_000:
        raise InstallError("--gnss-baudrate is out of range")
    staged = args.root.resolve() != Path("/")
    return Plan(
        root=args.root,
        runner=runner or Runner(dry_run=args.dry_run),
        build_user=args.build_user,
        secure=not args.no_secure,
        gnss_device=args.gnss_device,
        gnss_baudrate=args.gnss_baudrate,
        receiver=args.receiver,
        modem_device=args.modem_device,
        journald=args.journald_volatile,
        watchdog=args.hardware_watchdog,
        pi_uart=args.pi_uart,
        start=not args.no_start,
        system=not staged,
    )


def main(argv: Sequence[str] | None = None, runner: Runner | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        plan = plan_from_args(args, runner)
        if args.uninstall:
            uninstall(plan)
        else:
            install(plan)
    except InstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
