import socket
import time
import unittest

from host.mowgli_base.lora_client import LoraClient, LoraPoller, normalize_status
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
        # A band P modem has no airtime governor.
        self.assertIsNone(status["modem"]["airtime_warmup_remaining_ms"])
        self.assertNotIn("extra", status)
        telemetry = client.telemetry()
        self.assertTrue(telemetry["available"])
        self.assertEqual(81, telemetry["telemetry"]["battery_percent"])
        self.assertIsNone(telemetry["telemetry"]["emergency"])
        self.assertNotIn("unexpected", telemetry["telemetry"])
        self.assertTrue(client.healthz()["healthy"])

    def test_airtime_fields_of_a_band_o_modem_pass_through(self):
        modem = {
            "airtime_budget_ms": 324_000,
            "airtime_used_ms": 324_000,
            "airtime_remaining_ms": 0,
            "airtime_warmup_remaining_ms": 1_200_000,
        }
        status = normalize_status({"modem": modem})
        self.assertEqual(modem, {k: status["modem"][k] for k in modem})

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


class LoraClientTokenTest(unittest.TestCase):
    """The base app forwards the LoRa service's command token on POST only."""

    def serve(self):
        import http.server
        import json
        import threading

        seen: list[tuple[str, str | None]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self):
                seen.append((self.command, self.headers.get("Authorization")))
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                body = json.dumps(
                    {"id": "0" * 16, "command": "stop", "state": "pending"}
                ).encode()
                self.send_response(202 if self.command == "POST" else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _reply

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}", seen

    def test_bearer_token_is_sent_with_commands_only(self):
        import os
        import tempfile

        url, seen = self.serve()
        with tempfile.TemporaryDirectory() as directory:
            token_file = os.path.join(directory, "api-token")
            with open(token_file, "w") as handle:
                handle.write("c" * 64 + "\n")
            os.chmod(token_file, 0o600)
            client = LoraClient(url, timeout=2, token_file=token_file)
            self.assertEqual(202, client.send_command("stop")[0])
            client.command_state("0" * 16)
            missing = LoraClient(url, timeout=2, token_file=token_file + ".missing")
            missing.send_command("stop")
        self.assertEqual(
            [
                ("POST", "Bearer " + "c" * 64),
                ("GET", None),
                ("POST", None),
            ],
            seen,
        )

    def test_exposed_or_symlinked_token_is_not_sent(self):
        import os
        import tempfile

        url, seen = self.serve()
        with tempfile.TemporaryDirectory() as directory:
            token_file = os.path.join(directory, "api-token")
            with open(token_file, "w") as handle:
                handle.write("c" * 64 + "\n")
            os.chmod(token_file, 0o640)
            client = LoraClient(url, timeout=2, token_file=token_file)
            with self.assertLogs("host.mowgli_base.lora_client", "WARNING") as logs:
                client.send_command("stop")
            self.assertIn("0640", logs.output[0])
            os.chmod(token_file, 0o600)
            link = os.path.join(directory, "link")
            os.symlink(token_file, link)
            LoraClient(url, timeout=2, token_file=link).send_command("stop")
        self.assertEqual([("POST", None), ("POST", None)], seen)


class LoraClientTransportTest(unittest.TestCase):
    """The command token must never leave the host, and no call may hang."""

    def test_refuses_non_loopback_urls(self):
        for url in ("http://192.168.1.10:9608", "http://localhost:9608",
                    "http://u:p@127.0.0.1:9608", "https://127.0.0.1:9608"):  # fmt: skip
            with self.subTest(url=url), self.assertRaises(ValueError):
                LoraClient(url)

    def test_ignores_proxy_environment(self):
        import os
        from unittest import mock

        api = FakeLoraApi()
        server = api.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        proxy = f"http://127.0.0.1:{free_port()}"  # nothing listens there
        with mock.patch.dict(os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy,
                                          "no_proxy": "", "NO_PROXY": ""}):  # fmt: skip
            client = LoraClient(f"http://127.0.0.1:{server.server_address[1]}")
            self.assertTrue(client.healthz()["reachable"])

    def test_a_trickling_response_is_cut_at_the_deadline(self):
        import threading

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def trickle():
            client, _ = listener.accept()
            with client:
                client.recv(4096)
                client.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                while not stop.wait(0.1):  # one byte per 100 ms, never a full line
                    try:
                        client.sendall(b"x")
                    except OSError:
                        return

        threading.Thread(target=trickle, daemon=True).start()
        client = LoraClient(
            f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=0.6
        )
        started = time.monotonic()
        self.assertEqual("unreachable", client.status()["reason"])
        self.assertLess(time.monotonic() - started, 1.5)
