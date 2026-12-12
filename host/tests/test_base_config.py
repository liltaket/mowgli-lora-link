import os
import socket
import tempfile
import unittest
from pathlib import Path

from host.mowgli_base.auth import BasicAuth, hash_password, verify_password
from host.mowgli_base.config import load, parse
from host.mowgli_base.sd_notify import Notifier

EXAMPLE = Path(__file__).parents[1] / "config" / "base-station.example.yaml"
SERIAL = {"source": {"type": "serial", "device": "/dev/ttyUSB0", "baudrate": 115200}}


class ConfigTest(unittest.TestCase):
    def test_example_is_valid_and_safe_by_default(self):
        config = load(EXAMPLE)
        self.assertEqual("127.0.0.1", config.rtcm_output.bind)
        self.assertEqual(2101, config.rtcm_output.port)
        self.assertEqual("127.0.0.1", config.http_local.bind)
        self.assertFalse(config.http_lan.enabled)
        self.assertFalse(config.http_connect.enabled)
        self.assertFalse(config.ntrip.enabled)
        self.assertFalse(config.robot_commands_enabled)
        self.assertEqual("http://127.0.0.1:9608", config.lora.url)

    def test_local_listener_must_be_loopback(self):
        with self.assertRaisesRegex(ValueError, "loopback"):
            parse({"gnss": SERIAL, "http": {"local": {"bind": "0.0.0.0"}}})

    def test_lan_and_ntrip_require_credentials(self):
        with self.assertRaisesRegex(ValueError, "username"):
            parse({"gnss": SERIAL, "http": {"lan": {"enabled": True}}})
        with self.assertRaisesRegex(ValueError, "password_hash"):
            parse({"gnss": SERIAL, "ntrip": {"enabled": True, "username": "rover"}})
        with self.assertRaisesRegex(ValueError, "password_hash"):
            parse(
                {
                    "gnss": SERIAL,
                    "http": {
                        "lan": {
                            "enabled": True,
                            "username": "a",
                            "password_hash": "plain",
                        }
                    },
                }
            )
        encoded = hash_password("long enough password", iterations=60_000)
        config = parse(
            {
                "gnss": SERIAL,
                "http": {
                    "lan": {
                        "enabled": True,
                        "username": "admin",
                        "password_hash": encoded,
                    }
                },
            }
        )
        self.assertTrue(config.http_lan.enabled)
        self.assertEqual("0.0.0.0", config.http_lan.bind)

    def test_rejects_unknown_keys_and_bad_sources(self):
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            parse({"gnss": SERIAL, "blade": True})
        with self.assertRaisesRegex(ValueError, "serial or tcp"):
            parse({"gnss": {"source": {"type": "stdin"}}})
        with self.assertRaisesRegex(ValueError, "baudrate"):
            parse({"gnss": {"source": {"type": "serial", "device": "/dev/ttyS0"}}})
        with self.assertRaisesRegex(ValueError, "IPv4"):
            parse(
                {
                    "gnss": SERIAL,
                    "http": {"connect": {"enabled": True, "bind": "gateway"}},
                }
            )


class AuthTest(unittest.TestCase):
    def test_hash_and_verify(self):
        encoded = hash_password("s3cret-password", iterations=60_000)
        self.assertTrue(verify_password("s3cret-password", encoded))
        self.assertFalse(verify_password("s3cret-passwore", encoded))
        self.assertNotEqual(
            encoded, hash_password("s3cret-password", iterations=60_000)
        )

    def test_rejects_weak_hash(self):
        with self.assertRaises(ValueError):
            BasicAuth("a", "pbkdf2_sha256$1000$c2FsdHNhbHQ$" + "A" * 43)


class NotifierTest(unittest.TestCase):
    def test_ready_and_watchdog_datagrams(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "notify")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.bind(path)
                notifier = Notifier(
                    {"NOTIFY_SOCKET": path, "WATCHDOG_USEC": "30000000"}
                )
                self.assertEqual(15.0, notifier.watchdog_interval_s)
                self.assertTrue(notifier.ready("up"))
                self.assertTrue(notifier.watchdog())
                self.assertEqual(b"READY=1\nSTATUS=up", sock.recv(100))
                self.assertEqual(b"WATCHDOG=1", sock.recv(100))

    def test_disabled_without_socket(self):
        notifier = Notifier({})
        self.assertFalse(notifier.enabled)
        self.assertFalse(notifier.ready())
        self.assertIsNone(notifier.watchdog_interval_s)


if __name__ == "__main__":
    unittest.main()
