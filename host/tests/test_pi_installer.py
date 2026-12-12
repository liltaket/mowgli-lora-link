import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "install_base_station", ROOT / "host" / "pi" / "install_base_station.py"
)
installer = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = installer
_spec.loader.exec_module(installer)


def fake_runner(**kwargs):
    def execute(argv, check=False):
        return subprocess.CompletedProcess(argv, 0)

    return installer.Runner(execute=execute, **kwargs)


class StagedInstallTest(unittest.TestCase):
    """Runs the installer against a staging root: no apt, users or systemctl."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_installer(self, *args, runner=None):
        runner = runner or fake_runner()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = installer.main(["--root", str(self.root), *args], runner=runner)
        return code, out.getvalue(), runner

    def staged(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def test_example_lines_the_installer_replaces_exist(self):
        station = (ROOT / "host/config/base-station.example.yaml").read_text()
        base = (ROOT / "host/config/base.example.yaml").read_text()
        for line in (
            installer.GNSS_DEVICE_LINE,
            installer.GNSS_BAUD_LINE,
            installer.RECEIVER_LINE,
        ):
            self.assertIn(line, station)
        self.assertIn(installer.MODEM_DEVICE_LINE, base)
        for unit in installer.UNITS:
            self.assertTrue((ROOT / "host/systemd" / unit).is_file())

    def test_install_with_devices(self):
        code, out, runner = self.run_installer(
            "--gnss-device",
            "/dev/serial/by-id/usb-u-blox_GNSS-if00",
            "--gnss-baudrate",
            "460800",
            "--receiver",
            "zed-f9p",
            "--modem-device",
            "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_AA-if00",
        )
        self.assertEqual(0, code, out)
        station = self.staged("/etc/mowgli-lora/base-station.yaml")
        base = self.staged("/etc/mowgli-lora/base.yaml")
        self.assertIn(
            "device: /dev/serial/by-id/usb-u-blox_GNSS-if00", station.read_text()
        )
        self.assertIn("baudrate: 460800", station.read_text())
        self.assertIn("receiver: zed-f9p", station.read_text())
        self.assertNotIn("REPLACE_WITH", station.read_text())
        self.assertIn(
            "usb-Espressif_USB_JTAG_serial_debug_unit_AA-if00", base.read_text()
        )
        self.assertEqual(0o640, station.stat().st_mode & 0o777)
        self.assertEqual(0o750, self.staged("/etc/mowgli-lora").stat().st_mode & 0o777)
        for unit in installer.UNITS:
            installed = self.staged(f"/etc/systemd/system/{unit}")
            self.assertEqual(
                (ROOT / "host/systemd" / unit).read_text(), installed.read_text()
            )
        link = self.staged("/opt/mowgli-lora-link/.venv")
        self.assertTrue(link.is_symlink())
        self.assertEqual("releases", Path(link.readlink()).parts[0])
        self.assertTrue(
            (link / "pyvenv.cfg").exists() or link.resolve().parent.is_dir()
        )
        pip = [cmd for cmd in runner.log if "pip" in cmd]
        self.assertEqual(1, len(pip))
        self.assertTrue(pip[0][-1].endswith("[secure]"))
        self.assertFalse(
            any(cmd[0] in ("apt-get", "useradd", "systemctl") for cmd in runner.log)
        )

    def test_placeholders_block_start_and_existing_config_is_kept(self):
        code, out, _ = self.run_installer()
        self.assertEqual(0, code, out)
        self.assertIn("not starting", out)
        station = self.staged("/etc/mowgli-lora/base-station.yaml")
        station.write_text(station.read_text() + "# edited by hand\n")
        code, out, _ = self.run_installer(
            "--gnss-device", "/dev/ttyUSB0", "--no-secure"
        )
        self.assertEqual(0, code, out)
        self.assertIn("# edited by hand", station.read_text())
        self.assertIn("kept existing", out)
        releases = list(self.staged("/opt/mowgli-lora-link/releases").iterdir())
        self.assertEqual(2, len(releases))
        self.run_installer("--no-secure")
        releases = sorted(self.staged("/opt/mowgli-lora-link/releases").iterdir())
        self.assertEqual(installer.KEEP_RELEASES, len(releases))
        target = self.staged("/opt/mowgli-lora-link/.venv").resolve().parent
        self.assertEqual(releases[-1].resolve(), target)

    def test_manual_install_is_kept_for_rollback(self):
        manual = self.staged("/opt/mowgli-lora-link/.venv")
        manual.mkdir(parents=True)
        (manual / "marker").write_text("x")
        code, out, _ = self.run_installer()
        self.assertEqual(0, code, out)
        self.assertTrue(manual.is_symlink())
        self.assertTrue(
            self.staged("/opt/mowgli-lora-link/.venv.manual/marker").exists()
        )

    def test_tuning_and_pi_uart(self):
        boot = self.staged("/boot/firmware")
        boot.mkdir(parents=True)
        (boot / "config.txt").write_text("[all]\narm_64bit=1\n")
        (boot / "cmdline.txt").write_text(
            "console=serial0,115200 console=tty1 root=PARTUUID=1234-02 rootwait\n"
        )
        args = ("--journald-volatile", "--hardware-watchdog", "--pi-uart")
        code, out, _ = self.run_installer(*args)
        self.assertEqual(0, code, out)
        config = (boot / "config.txt").read_text()
        self.assertIn("enable_uart=1", config)
        self.assertIn("dtoverlay=disable-bt", config)
        self.assertEqual(
            "console=tty1 root=PARTUUID=1234-02 rootwait\n",
            (boot / "cmdline.txt").read_text(),
        )
        self.assertTrue((boot / "config.txt.mowgli-bak").exists())
        self.assertIn("reboot", out)
        self.assertIn(
            "Storage=volatile",
            self.staged("/etc/systemd/journald.conf.d/50-mowgli-base.conf").read_text(),
        )
        self.assertIn(
            "RuntimeWatchdogSec=15",
            self.staged(
                "/etc/systemd/system.conf.d/50-mowgli-watchdog.conf"
            ).read_text(),
        )
        code, out, _ = self.run_installer(*args)
        self.assertEqual(0, code, out)
        self.assertEqual(config, (boot / "config.txt").read_text())
        self.assertNotIn("reboot to apply", out)

    def test_pi_uart_requires_a_pi(self):
        code, out, _ = self.run_installer("--pi-uart")
        self.assertEqual(2, code)
        self.assertIn("config.txt", out)

    def test_uninstall_keeps_configuration(self):
        self.run_installer("--journald-volatile")
        code, out, _ = self.run_installer("--uninstall")
        self.assertEqual(0, code, out)
        self.assertFalse(self.staged("/opt/mowgli-lora-link").exists())
        for unit in installer.UNITS:
            self.assertFalse(self.staged(f"/etc/systemd/system/{unit}").exists())
        self.assertFalse(
            self.staged("/etc/systemd/journald.conf.d/50-mowgli-base.conf").exists()
        )
        self.assertTrue(self.staged("/etc/mowgli-lora/base-station.yaml").exists())

    def test_dry_run_changes_nothing(self):
        runner = fake_runner(dry_run=True)
        code, out, _ = self.run_installer("--dry-run", runner=runner)
        self.assertEqual(0, code, out)
        self.assertEqual([], list(self.root.iterdir()))

    def test_bad_arguments(self):
        code, out, _ = self.run_installer("--gnss-device", "COM3")
        self.assertEqual(2, code)
        self.assertIn("/dev path", out)
        code, out, _ = self.run_installer("--gnss-baudrate", "12")
        self.assertEqual(2, code)
        code, out, _ = self.run_installer("--modem-device", "/dev/ttyACM0")
        self.assertEqual(2, code)
        self.assertIn("by-id", out)

    def test_failed_build_leaves_no_half_release(self):
        def execute(argv, check=False):
            return subprocess.CompletedProcess(argv, 1 if "pip" in argv else 0)

        runner = installer.Runner(execute=execute)
        code, out, _ = self.run_installer(runner=runner)
        self.assertEqual(2, code)
        self.assertIn("command failed", out)
        self.assertEqual(
            [], list(self.staged("/opt/mowgli-lora-link/releases").iterdir())
        )
        self.assertFalse(self.staged("/opt/mowgli-lora-link/.venv").exists())

    def test_render_refuses_a_changed_example(self):
        example = self.root / "example.yaml"
        example.write_text("gnss:\n  receiver: generic\n")
        with self.assertRaises(installer.InstallError):
            installer._render(
                example, [(installer.RECEIVER_LINE, "  receiver: zed-f9p\n")]
            )


if __name__ == "__main__":
    unittest.main()
