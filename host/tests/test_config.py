import tempfile
import unittest
from pathlib import Path

from host.mowgli_lora.config import load


class ConfigTest(unittest.TestCase):
    def _load_text(self, directory, text):
        path = Path(directory) / "service.yaml"
        path.write_text(text)
        return load(path)

    def test_validates_stable_path_ranges_and_logging(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.yaml"
            path.write_text(
                """role: base
modem:
  device: /dev/serial/by-id/usb-test
  reconnect_seconds: 0.5
metrics:
  port: 9608
logging:
  level: debug
rtcm:
  input:
    type: stdin
"""
            )
            config = load(path)
            self.assertEqual("DEBUG", config.logging_level)
            path.write_text("role: base\nmodem: {device: /dev/ttyACM0}\n")
            with self.assertRaises(ValueError):
                load(path)

    def test_validates_base_tcp_and_serial_input_synchronously(self):
        prefix = """role: base
modem: {device: /dev/serial/by-id/usb-test}
rtcm:
  input:
"""
        with tempfile.TemporaryDirectory() as directory:
            tcp = self._load_text(
                directory,
                prefix + "    type: tcp\n    host: 127.0.0.1\n    port: '2101'\n",
            )
            self.assertEqual(2101, tcp.rtcm_input["port"])
            serial = self._load_text(
                directory,
                prefix
                + "    type: serial\n"
                + "    device: /dev/serial/by-id/gnss\n"
                + "    baudrate: '115200'\n",
            )
            self.assertEqual(115200, serial.rtcm_input["baudrate"])

            invalid_inputs = (
                "    type: tcp\n    port: 2101\n",
                "    type: tcp\n    host: 127.0.0.1\n    port: 70000\n",
                "    type: serial\n    device: /dev/ttyUSB0\n",
                "    type: invalid\n",
            )
            for input_config in invalid_inputs:
                with (
                    self.subTest(input_config=input_config),
                    self.assertRaises((ValueError, TypeError)),
                ):
                    self._load_text(directory, prefix + input_config)

    def test_validates_robot_tcp_output_synchronously(self):
        prefix = """role: robot
modem: {device: /dev/serial/by-id/usb-test}
rtcm:
  output:
"""
        with tempfile.TemporaryDirectory() as directory:
            config = self._load_text(
                directory,
                prefix + "    type: tcp\n    bind: 127.0.0.1\n    port: '2233'\n",
            )
            self.assertEqual(2233, config.rtcm_output["port"])
            for output_config in (
                "    type: udp\n    bind: 127.0.0.1\n    port: 2233\n",
                "    type: tcp\n    port: 2233\n",
                "    type: tcp\n    bind: 127.0.0.1\n",
            ):
                with (
                    self.subTest(output_config=output_config),
                    self.assertRaises((ValueError, TypeError)),
                ):
                    self._load_text(directory, prefix + output_config)

    def test_rejects_missing_role_specific_rtcm_and_non_mapping_root(self):
        with tempfile.TemporaryDirectory() as directory:
            for text in (
                "- not-a-mapping\n",
                "role: base\nmodem: {device: /dev/serial/by-id/usb-test}\n",
                "role: robot\nmodem: {device: /dev/serial/by-id/usb-test}\n",
            ):
                with (
                    self.subTest(text=text),
                    self.assertRaises((ValueError, TypeError)),
                ):
                    self._load_text(directory, text)

    BASE = """role: base
modem: {device: /dev/serial/by-id/usb-test}
rtcm:
  input: {type: stdin}
"""
    ROBOT = """role: robot
modem: {device: /dev/serial/by-id/usb-test}
rtcm:
  output: {type: tcp, bind: 127.0.0.1, port: 2233}
"""

    def test_radio_allowed_profiles_default_and_validation(self):
        prefix = self.ROBOT
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(
                (2, 3), self._load_text(directory, prefix).radio_allowed_profiles
            )
            config = self._load_text(
                directory, prefix + "radio:\n  allowed_profiles: [3, 2, 3]\n"
            )
            self.assertEqual((2, 3), config.radio_allowed_profiles)
            for value in ("[]", "2", "[0]", "[256]", "[true]", "['2']", "[2.5]"):
                with (
                    self.subTest(value=value),
                    self.assertRaises((ValueError, TypeError)),
                ):
                    self._load_text(
                        directory, prefix + f"radio:\n  allowed_profiles: {value}\n"
                    )

    def test_commands_and_telemetry_are_off_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            for text in (self.BASE, self.ROBOT):
                config = self._load_text(directory, text)
                self.assertFalse(config.commands.enabled)
                self.assertEqual(("stop", "home"), config.commands.allow)
                self.assertFalse(config.telemetry.enabled)
                self.assertEqual(2.0, config.telemetry.interval_s)
                self.assertFalse(config.api_allow_non_loopback)

    def test_example_configs_load_with_control_disabled(self):
        examples = Path(__file__).parents[1] / "config"
        for name in ("base.example.yaml", "robot.example.yaml"):
            config = load(examples / name)
            self.assertFalse(config.commands.enabled, name)
            self.assertFalse(config.telemetry.enabled, name)
            self.assertEqual("/var/lib/mowgli-lora/oscore", config.commands.context_dir)

    def test_valid_command_and_telemetry_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            robot = self._load_text(
                directory,
                self.ROBOT
                + "commands: {enabled: true, context_dir: /var/lib/x, "
                + "allow: [stop, home, start]}\n"
                + "telemetry: {enabled: true, interval_s: 0.5}\n"
                + "control: {socket: /run/x/control.sock}\n",
            )
            self.assertTrue(robot.commands.enabled)
            self.assertEqual(("stop", "home", "start"), robot.commands.allow)
            self.assertEqual(0.5, robot.telemetry.interval_s)
            self.assertEqual("/run/x/control.sock", robot.control_socket)
            base = self._load_text(
                directory,
                self.BASE
                + "commands: {enabled: true, context_dir: /var/lib/x, expiry_ms: 5000}\n"
                + "api: {allow_non_loopback: true}\n",
            )
            self.assertEqual(5000, base.commands.expiry_ms)
            self.assertTrue(base.api_allow_non_loopback)

    def test_rejects_unsafe_command_settings(self):
        invalid = (
            (self.BASE, "commands: {enabled: true}\n"),
            (self.BASE, "commands: {enabled: true, context_dir: relative/dir}\n"),
            (self.BASE, "commands: {enabled: 'yes', context_dir: /x}\n"),
            (self.BASE, "commands: {allow: [stop, reset_emergency]}\n"),
            (self.BASE, "commands: {allow: [stop, stop]}\n"),
            (self.BASE, "commands: {allow: stop}\n"),
            (self.BASE, "commands: {expiry_ms: 5001}\n"),
            (self.BASE, "commands: {expiry_ms: 100}\n"),
            (self.ROBOT, "commands: {expiry_ms: 4000}\n"),
            (self.BASE, "telemetry: {enabled: true}\n"),
            (self.ROBOT, "telemetry: {interval_s: 0.1}\n"),
            (self.ROBOT, "telemetry: {interval_s: .nan}\n"),
            (self.BASE, "control: {socket: /run/x.sock}\n"),
            (self.ROBOT, "control: {socket: relative.sock}\n"),
            (self.ROBOT, "api: {allow_non_loopback: true}\n"),
            (self.BASE, "api: {allow_non_loopback: 1}\n"),
        )
        with tempfile.TemporaryDirectory() as directory:
            for prefix, extra in invalid:
                with (
                    self.subTest(extra=extra),
                    self.assertRaises((TypeError, ValueError)),
                ):
                    self._load_text(directory, prefix + extra)

    def test_robot_epoch_gate_is_on_unless_switched_off(self):
        robot = (
            "role: robot\nmodem: {device: /dev/serial/by-id/usb-test}\n"
            "rtcm:\n  output: {type: tcp, bind: 127.0.0.1, port: 2233}\n"
        )
        base = (
            "role: base\nmodem: {device: /dev/serial/by-id/usb-test}\n"
            "rtcm:\n  input: {type: stdin}\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(self._load_text(directory, robot).epoch_gate)
            for text, expected in (
                ("  epoch_gate: {enabled: false}\n", False),
                ("  epoch_gate: {enabled: true}\n", True),
                ("  epoch_gate: {}\n", True),
            ):
                with self.subTest(text=text):
                    config = self._load_text(directory, robot + text)
                    self.assertIs(expected, config.epoch_gate)
            for text, error in (
                ("  epoch_gate: {enabled: 'no'}\n", TypeError),
                ("  epoch_gate: {enable: false}\n", ValueError),
                ("  epoch_gate: false\n", TypeError),
            ):
                with self.subTest(text=text), self.assertRaises(error):
                    self._load_text(directory, robot + text)
            with self.assertRaisesRegex(ValueError, "robot setting"):
                self._load_text(directory, base + "  epoch_gate: {enabled: true}\n")


class FilterConfigValidationTest(unittest.TestCase):
    def _load(self, directory, text):
        path = Path(directory) / "config.yaml"
        path.write_text(text)
        return load(path)

    def test_overrides_need_a_preset_and_robot_has_no_filter(self):
        base = (
            "role: base\nmodem: {device: /dev/serial/by-id/usb-test}\n"
            "rtcm:\n  input: {type: stdin}\n  filter:\n"
        )
        robot = (
            "role: robot\nmodem: {device: /dev/serial/by-id/usb-test}\n"
            "rtcm:\n  output: {type: tcp, bind: 127.0.0.1, port: 2233}\n"
            "  filter: {preset: msm4}\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            for extra in (
                "    preset: none\n    types: {1005: {action: drop}}\n",
                "    types: {1005: {action: forward, min_interval_s: 10}}\n",
            ):
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    self._load(directory, base + extra)
            config = self._load(
                directory,
                base + "    preset: msm4\n    types: {1006: {action: drop}}\n",
            )
            self.assertEqual("msm4", config.rtcm_filter.preset)
            with self.assertRaises(ValueError):
                self._load(directory, robot)

    BASE = (
        "role: base\nmodem: {device: /dev/serial/by-id/usb-test}\n"
        "rtcm:\n  input: {type: stdin}\n  filter:\n    preset: msm4\n"
    )

    def test_thinning_options_are_parsed(self):
        with tempfile.TemporaryDirectory() as directory:
            plain = self._load(directory, self.BASE).rtcm_filter
            self.assertIsNone(plain.epoch_interval_s)
            self.assertIsNone(plain.constellations)
            self.assertEqual(({}, {}), (plain.signals, plain.max_satellites))
            self.assertFalse(plain.thins_content)

            config = self._load(
                directory,
                self.BASE + "    epoch_interval_s: 3\n"
                "    constellations: [gps, Galileo, BEIDOU]\n"
                "    signals:\n      GPS: [1C, 2w, 30]\n      BeiDou: [2I, 7I]\n"
                "    max_satellites: {GPS: 10, galileo: 8}\n",
            ).rtcm_filter
            self.assertEqual(3.0, config.epoch_interval_s)
            self.assertEqual({"GPS", "Galileo", "BeiDou"}, config.constellations)
            self.assertEqual(
                {"GPS": {2, 10, 30}, "BeiDou": {2, 14}}, dict(config.signals)
            )
            self.assertEqual({"GPS": 10, "Galileo": 8}, config.max_satellites)

            capped = self._load(
                directory, self.BASE + "    max_satellites: 8\n"
            ).rtcm_filter.max_satellites
            self.assertEqual(8, capped["GLONASS"])
            self.assertEqual(7, len(capped))

    def test_invalid_thinning_options_are_named_in_the_error(self):
        cases = {
            "epoch_interval_s: 0": "epoch_interval_s",
            "epoch_interval_s: -1": "epoch_interval_s",
            "epoch_interval_s: 7": "divides one day",
            "epoch_interval_s: 0.0015": "divides one day",
            "epoch_interval_s: 12": "range 0..10",
            "epoch_interval_s: true": "must be a number",
            "epoch_interval_s: soon": "must be a number",
            "constellations: []": "non-empty list",
            "constellations: GPS": "non-empty list",
            "constellations: [GPS, Compass]": "unknown constellation 'Compass'",
            "signals: [1C]": "must be a mapping",
            "signals: {Navstar: [1C]}": "unknown constellation",
            "signals: {GPS: []}": "non-empty list",
            "signals: {GPS: [7Q]}": "unknown signal '7Q'",
            "signals: {GPS: [33]}": "unknown signal 33",
            "signals: {GPS: [true]}": "unknown signal True",
            "signals: {GPS: [1C], gps: [2W]}": "lists GPS twice",
            "max_satellites: 0": "1..64",
            "max_satellites: 65": "1..64",
            "max_satellites: 2.5": "integer",
            "max_satellites: {GPS: true}": "integer",
            "max_satellites: {XYZ: 4}": "unknown constellation",
        }
        with tempfile.TemporaryDirectory() as directory:
            for extra, message in cases.items():
                with (
                    self.subTest(extra=extra),
                    self.assertRaisesRegex((TypeError, ValueError), message),
                ):
                    self._load(directory, f"{self.BASE}    {extra}\n")
            none = self.BASE.replace("preset: msm4", "preset: none")
            for extra in (
                "epoch_interval_s: 2",
                "constellations: [GPS]",
                "signals: {GPS: [1C]}",
                "max_satellites: 8",
            ):
                with (
                    self.subTest(extra=extra),
                    self.assertRaisesRegex(ValueError, "needs a preset"),
                ):
                    self._load(directory, f"{none}    {extra}\n")
