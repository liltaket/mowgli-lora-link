import socket
import time
import unittest

from host.mowgli_base.lora_client import LoraClient, LoraPoller
from tools.base_bench.fake_lora_api import FakeLoraApi


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class LoraClientTest(unittest.TestCase):
    def start(self, **kwargs):
        self.api = FakeLoraApi(**kwargs)
        self.server = self.api.serve()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        return LoraClient(
            f"http://127.0.0.1:{self.server.server_address[1]}", timeout=2
        )

    def test_status_and_telemetry_are_normalized(self):
        client = self.start()
        status = client.status()
        self.assertTrue(status["available"])
        self.assertEqual("eu868-869p85-sf5-bw250", status["modem"]["profile_name"])
        self.assertEqual(-88, status["robot_link"]["rssi_dbm"])
        self.assertNotIn("extra", status)
        telemetry = client.telemetry()
        self.assertTrue(telemetry["available"])
        self.assertEqual(81, telemetry["telemetry"]["battery_percent"])
        self.assertIsNone(telemetry["telemetry"]["emergency"])
        self.assertNotIn("unexpected", telemetry["telemetry"])
        self.assertTrue(client.healthz()["healthy"])

    def test_command_lifecycle(self):
        client = self.start(step_s=0.05)
        status, body = client.send_command("stop")
        self.assertEqual(202, status)
        self.assertEqual("pending", body["state"])
        self.assertEqual([{"command": "stop"}], self.api.received)
        time.sleep(0.15)
        status, body = client.command_state(body["id"])
        self.assertEqual(200, status)
        self.assertEqual("acked", body["state"])
        self.assertEqual("stop", body["command"])

    def test_rejected_command_has_result(self):
        client = self.start(step_s=0, final_state="rejected")
        _, body = client.send_command("start")
        _, body = client.command_state(body["id"])
        self.assertEqual("rejected", body["state"])
        self.assertEqual("robot refused", body["result"])

    def test_commands_disabled_and_not_allowed(self):
        client = self.start(commands_enabled=False)
        self.assertEqual(
            (403, {"error": "commands_disabled"}), client.send_command("home")
        )
        self.assertEqual(
            (400, {"error": "command_not_allowed"}), client.send_command("blade")
        )
        self.assertEqual(1, len(self.api.received))  # "blade" never left the client
        self.assertEqual(
            (400, {"error": "bad_command_id"}), client.command_state("../x")
        )

    def test_legacy_service_degrades_to_not_available(self):
        client = self.start(legacy=True)
        self.assertTrue(client.healthz()["reachable"])
        self.assertEqual(
            {"available": False, "reason": "not_implemented"}, client.status()
        )
        self.assertEqual("not_implemented", client.telemetry()["reason"])
        self.assertEqual(501, client.send_command("stop")[0])

    def test_unreachable_service(self):
        client = LoraClient(f"http://127.0.0.1:{free_port()}", timeout=0.5)
        self.assertFalse(client.healthz()["reachable"])
        self.assertEqual("unreachable", client.status()["reason"])
        self.assertEqual(
            (503, {"error": "lora_service_unreachable"}), client.send_command("stop")
        )

    def test_poller_caches(self):
        client = self.start()
        poller = LoraPoller(client, interval=10)
        self.assertEqual("not_polled_yet", poller.snapshot()["status"]["reason"])
        poller.poll_once()
        snapshot = poller.snapshot()
        self.assertTrue(snapshot["status"]["available"])
        self.assertTrue(snapshot["telemetry"]["available"])


if __name__ == "__main__":
    unittest.main()
