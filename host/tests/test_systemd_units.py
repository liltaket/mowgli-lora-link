import configparser
import unittest
from pathlib import Path


class SystemdUnitTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(__file__).parents[1] / "systemd"

    def _load(self, name):
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.optionxform = str
        parser.read(self.directory / name)
        return parser

    def test_units_use_installed_absolute_commands_and_restart_on_failure(self):
        for path in sorted(self.directory.glob("*.service")):
            with self.subTest(unit=path.name):
                unit = self._load(path.name)
                service = unit["Service"]
                self.assertEqual("mowgli", service["User"])
                self.assertEqual("mowgli", service["Group"])
                self.assertTrue(service["ExecStart"].startswith("/"))
                self.assertNotIn("PYTHONPATH", path.read_text())
                self.assertEqual("on-failure", service["Restart"])
                self.assertEqual("true", service["NoNewPrivileges"])
                self.assertEqual("true", service["PrivateTmp"])
                self.assertEqual("strict", service["ProtectSystem"])
                self.assertNotIn("PrivateDevices", service)

    def test_usb_services_retain_dialout_access(self):
        for name in (
            "mowgli-lora-base.service",
            "mowgli-lora-robot.service",
            "mowgli-base-station.service",
        ):
            with self.subTest(unit=name):
                service = self._load(name)["Service"]
                self.assertIn("dialout", service["SupplementaryGroups"].split())

    def test_services_get_private_writable_state_for_oscore_contexts(self):
        for name in ("mowgli-lora-base.service", "mowgli-lora-robot.service"):
            with self.subTest(unit=name):
                service = self._load(name)["Service"]
                self.assertEqual("mowgli-lora", service["StateDirectory"])
                self.assertEqual("0700", service["StateDirectoryMode"])
                self.assertEqual("0077", service["UMask"])

    def test_robot_control_socket_directory_and_adapter_argument(self):
        robot = self._load("mowgli-lora-robot.service")["Service"]
        self.assertEqual("mowgli-lora-robot", robot["RuntimeDirectory"])
        self.assertEqual("0750", robot["RuntimeDirectoryMode"])
        self.assertIn("AF_UNIX", robot["RestrictAddressFamilies"].split())
        adapter = self._load("mowgli-lora-mowgli-rtcm.service")["Service"]
        self.assertIn('--control-socket "$CONTROL_SOCKET"', adapter["ExecStart"])
        self.assertNotIn("${CONTROL_SOCKET", adapter["ExecStart"])


if __name__ == "__main__":
    unittest.main()
