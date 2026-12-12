import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class LightInstallTest(unittest.TestCase):
    def test_rtcm_services_import_and_run_without_secure_dependencies(self):
        script = textwrap.dedent(
            """
            import importlib.abc, sys

            BLOCKED = ("aiocoap", "cryptography", "cbor2", "filelock")

            class Block(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    if name.split(".")[0] in BLOCKED:
                        raise ImportError(f"blocked {name}")
                    return None

            sys.meta_path.insert(0, Block())
            from host.mowgli_lora import (
                commands, control_api, control_ipc, robot_control, service,
                telemetry,
            )
            from host.mowgli_lora.config import ModemConfig, ServiceConfig
            from host.mowgli_lora.metrics import Metrics
            from host.mowgli_lora.secure import ContextUnavailable, SecureContext
            from host.tests.test_service_integration import (
                SimulatedRadio, SimulatedTransport,
            )
            from tools.lora_usb import application

            radio = SimulatedRadio()
            left, right = SimulatedTransport(radio, 1), SimulatedTransport(radio, 2)
            radio.connect(left, right)
            base = service.BaseService(
                ServiceConfig("base", ModemConfig("/dev/serial/by-id/x")),
                left, Metrics(),
            )
            base.ingest(application.synthetic_rtcm(1005, 25, 1), now=1.0)
            base.step(1.0)
            assert len(right.events) == 1
            try:
                SecureContext("/nonexistent", "base")
            except ContextUnavailable:
                pass
            loaded = [name for name in BLOCKED if name in sys.modules]
            assert not loaded, loaded
            print("ok")
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("ok", result.stdout.strip())

    def test_missing_secure_dependencies_disable_commands_with_a_clear_error(self):
        script = textwrap.dedent(
            """
            import importlib.abc, sys

            class Block(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    if name.split(".")[0] == "aiocoap":
                        raise ImportError("blocked")
                    return None

            sys.meta_path.insert(0, Block())
            from host.mowgli_lora import secure
            try:
                secure._aiocoap()
            except secure.ContextUnavailable as exc:
                print(exc)
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn(".[secure]", result.stdout)


if __name__ == "__main__":
    unittest.main()
