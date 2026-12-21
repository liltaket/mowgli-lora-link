import http.client
import json
import os
import stat
import tempfile
import unittest

from host.mowgli_lora.commands import BaseCommandController
from host.mowgli_lora.config import ModemConfig, ServiceConfig
from host.mowgli_lora.control_api import (
    BaseApi,
    is_loopback_bind,
    load_or_create_api_token,
)
from host.mowgli_lora.metrics import Metrics, serve_metrics
from host.mowgli_lora.service import BaseService
from host.tests.test_service_integration import SimulatedRadio, SimulatedTransport
from tools.lora_usb import application, protocol

TELEMETRY_KEYS = {
    "battery_mv",
    "battery_percent",
    "latitude",
    "longitude",
    "speed_m_s",
    "fix_type",
    "satellites",
    "rtcm_age_ms",
    "state",
    "emergency",
}


TOKEN = b"a" * 64
AUTH = "Bearer " + "a" * 64


class _UsableContext:
    """Stands in for an OSCORE context; submission never protects anything."""

    usable = True


class ApiHttpContractTest(unittest.TestCase):
    def setUp(self):
        self.now = [500.0]
        radio = SimulatedRadio()
        self.transport = SimulatedTransport(radio, 7)
        peer = SimulatedTransport(radio, 8)
        radio.connect(self.transport, peer)
        self.metrics = Metrics()
        self.service = BaseService(
            ServiceConfig("base", ModemConfig("/dev/serial/by-id/test")),
            self.transport,
            self.metrics,
        )
        self.api = BaseApi(token=TOKEN, monotonic=lambda: self.now[0])
        self.api.attach(self.service.status_document, self.service.link, None)
        self.server = serve_metrics(
            self.metrics, "127.0.0.1", 0, role="base", api=self.api
        )
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=3
        )
        try:
            default = {"Content-Type": "application/json"} if body is not None else {}
            sent = dict(headers or default)
            if method == "POST":
                sent.setdefault("Authorization", AUTH)
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            payload = response.read()
            return response.status, response.getheader("Content-Type"), payload
        finally:
            connection.close()

    def json(self, method, path, body=None, headers=None):
        status, content_type, payload = self.request(method, path, body, headers)
        self.assertEqual("application/json", content_type)
        return status, json.loads(payload)

    def enable_commands(self, allow=("stop", "home")):
        self.controller = BaseCommandController(
            _UsableContext(),
            allow,
            4000,
            self.metrics,
            monotonic=lambda: self.now[0],
            wall=lambda: 1_700_000_000.0,
        )
        self.service.controller = self.controller
        self.api.attach(
            self.service.status_document, self.service.link, self.controller
        )

    def test_status_shape_with_unknown_values_as_null(self):
        status, document = self.json("GET", "/v1/status")
        self.assertEqual(200, status)
        self.assertEqual(
            {
                "modem": {
                    "connected": True,
                    "radio_ready": None,
                    "profile_id": None,
                    "profile_name": None,
                    "airtime_budget_ms": None,
                    "airtime_used_ms": None,
                    "airtime_remaining_ms": None,
                    "airtime_warmup_remaining_ms": None,
                },
                "rtcm": {
                    "source_connected": None,
                    "frames_sent": 0,
                    "bytes_per_s": 0,
                    "last_frame_age_s": None,
                },
                "robot_link": {
                    "last_rx_age_s": None,
                    "rssi_dbm": None,
                    "snr_db": None,
                },
            },
            document,
        )

    def test_status_reports_rtcm_progress_and_last_robot_packet(self):
        self.metrics.set("modem_radio_ready", 1)
        self.metrics.set("rtcm_source_connected", 1)
        raw = application.synthetic_rtcm(1005, 25, 1)
        self.service.ingest(raw, now=self.now[0])
        for _ in range(3):
            self.service.step(self.now[0])
        self.service.link.on_packet(self.now[0], -97.5, 6.25)
        self.now[0] += 2.0
        status, document = self.json("GET", "/v1/status")
        self.assertEqual(200, status)
        self.assertTrue(document["modem"]["radio_ready"])
        self.assertTrue(document["rtcm"]["source_connected"])
        self.assertEqual(1, document["rtcm"]["frames_sent"])
        self.assertEqual(2.0, document["rtcm"]["last_frame_age_s"])
        self.assertGreater(document["rtcm"]["bytes_per_s"], 0)
        self.assertEqual(
            {"last_rx_age_s": 2.0, "rssi_dbm": -97.5, "snr_db": 6.25},
            document["robot_link"],
        )

    def test_status_reports_the_airtime_budget_of_a_governed_modem(self):
        self.transport.airtime = protocol.AirtimeStatus(
            3600, 10, 360_000, 324_000, 24_000, 300_000, 120_000, 0, 0, 24_000
        )
        status, document = self.json("GET", "/v1/status")
        self.assertEqual(200, status)
        self.assertEqual(324_000, document["modem"]["airtime_budget_ms"])
        self.assertEqual(24_000, document["modem"]["airtime_used_ms"])
        self.assertEqual(300_000, document["modem"]["airtime_remaining_ms"])
        self.assertEqual(120_000, document["modem"]["airtime_warmup_remaining_ms"])

    def test_robot_packets_update_link_metrics_and_telemetry(self):
        sample = application.TelemetryV2(battery_mv=24000, state_name="IDLE")
        frames = [
            application.encode(
                application.Frame(
                    application.TELEMETRY_V2,
                    5,
                    1,
                    100,
                    application.encode_telemetry_v2(sample),
                )
            ),
            b"not a frame",
        ]
        self.transport.events.extend(frames)
        self.transport.last_rx_metadata = [(-101.5, -3.25), (-80.0, 9.0)]
        self.service.step(self.now[0])
        link = self.json("GET", "/v1/status")[1]["robot_link"]
        # The undecodable packet does not count as a robot packet.
        self.assertEqual(
            {"last_rx_age_s": 0.0, "rssi_dbm": -101.5, "snr_db": -3.25}, link
        )
        telemetry = self.json("GET", "/v1/robot/telemetry")[1]
        self.assertEqual(0.1, telemetry["age_s"])
        self.assertEqual(24000, telemetry["telemetry"]["battery_mv"])
        self.assertEqual("IDLE", telemetry["telemetry"]["state"])
        self.assertEqual(1, self.metrics.snapshot()["robot_rx_decode_failures"])

    def test_telemetry_unavailable_then_typed_fields(self):
        self.assertEqual(
            (200, {"available": False, "age_s": None, "telemetry": None}),
            self.json("GET", "/v1/robot/telemetry"),
        )
        sample = application.TelemetryV2(
            25120, 87, 593293210, 180685810, 350, 3, 24, 900, 2, 0, "AUTONOMOUS"
        )
        self.service.link.on_telemetry(sample, self.now[0], 250)
        self.now[0] += 1.0
        status, document = self.json("GET", "/v1/robot/telemetry")
        self.assertEqual(200, status)
        self.assertTrue(document["available"])
        self.assertEqual(1.25, document["age_s"])
        self.assertEqual(TELEMETRY_KEYS, set(document["telemetry"]))
        self.assertEqual(
            {
                "battery_mv": 25120,
                "battery_percent": 87,
                "latitude": 59.329321,
                "longitude": 18.068581,
                "speed_m_s": 0.35,
                "fix_type": "rtk_fixed",
                "satellites": 24,
                "rtcm_age_ms": 900,
                "state": "AUTONOMOUS",
                "emergency": False,
            },
            document["telemetry"],
        )
        self.service.link.on_telemetry(application.TelemetryV2(), self.now[0], 0)
        document = self.json("GET", "/v1/robot/telemetry")[1]
        self.assertEqual(dict.fromkeys(TELEMETRY_KEYS), document["telemetry"])

    def test_commands_disabled_returns_403_and_transmits_nothing(self):
        status, document = self.json(
            "POST", "/v1/robot/commands", b'{"command":"stop"}'
        )
        self.assertEqual((403, {"error": "commands_disabled"}), (status, document))
        self.service.step(self.now[0])
        self.assertEqual(0, self.transport.sequence)

    def test_command_submission_and_status_documents(self):
        self.enable_commands()
        status, document = self.json(
            "POST", "/v1/robot/commands", b'{"command":"stop"}'
        )
        self.assertEqual(202, status)
        self.assertEqual({"id", "command", "state"}, set(document))
        self.assertEqual(("stop", "pending"), (document["command"], document["state"]))
        self.assertRegex(document["id"], r"^[0-9a-f]{16}$")
        status, record = self.json("GET", f"/v1/robot/commands/{document['id']}")
        self.assertEqual(200, status)
        self.assertEqual(
            {
                "id": document["id"],
                "command": "stop",
                "state": "pending",
                "result": None,
                "created_at": 1_700_000_000.0,
                "updated_at": 1_700_000_000.0,
            },
            record,
        )
        self.assertEqual(
            (400, {"error": "command_not_allowed"}),
            self.json("POST", "/v1/robot/commands", b'{"command":"start"}'),
        )
        self.assertEqual(
            (400, {"error": "command_not_allowed"}),
            self.json("POST", "/v1/robot/commands", b'{"command":"delete_maps"}'),
        )

    def test_request_validation(self):
        self.enable_commands()
        cases = (
            (b"not json", 400, "invalid_request"),
            (b'["stop"]', 400, "invalid_request"),
            (b'{"command":"stop","force":true}', 400, "invalid_request"),
            (b"{}", 400, "invalid_request"),
        )
        for body, code, error in cases:
            with self.subTest(body=body):
                self.assertEqual(
                    (code, {"error": error}),
                    self.json("POST", "/v1/robot/commands", body),
                )
        self.assertEqual(
            (415, {"error": "unsupported_media_type"}),
            self.json(
                "POST",
                "/v1/robot/commands",
                b'{"command":"stop"}',
                {"Content-Type": "text/plain"},
            ),
        )
        self.assertEqual(
            (413, {"error": "request_too_large"}),
            self.json("POST", "/v1/robot/commands", b" " * (BaseApi.MAX_BODY + 1)),
        )
        self.assertEqual(
            (405, {"error": "method_not_allowed"}),
            self.json("GET", "/v1/robot/commands"),
        )
        self.assertEqual(
            (404, {"error": "not_found"}),
            self.json("GET", "/v1/robot/commands/0123456789abcdef"),
        )
        self.assertEqual((404, {"error": "not_found"}), self.json("GET", "/v1/other"))

    def test_missing_length_and_chunked_bodies_are_refused(self):
        self.enable_commands()
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=3
        )
        try:
            connection.putrequest("POST", "/v1/robot/commands")
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Authorization", AUTH)
            connection.endheaders()
            response = connection.getresponse()
            self.assertEqual(411, response.status)
            self.assertEqual({"error": "length_required"}, json.loads(response.read()))
        finally:
            connection.close()
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=3
        )
        try:
            connection.request(
                "POST",
                "/v1/robot/commands",
                body=iter([b'{"command":"stop"}']),
                headers={"Content-Type": "application/json", "Authorization": AUTH},
                encode_chunked=True,
            )
            response = connection.getresponse()
            self.assertEqual(400, response.status)
        finally:
            connection.close()
        self.assertTrue(self.controller.idle)

    def test_command_post_requires_the_bearer_token(self):
        self.enable_commands()
        for authorization in ("", "Bearer " + "b" * 64, "a" * 64, AUTH + "x"):
            with self.subTest(authorization=authorization):
                status, document = self.json(
                    "POST",
                    "/v1/robot/commands",
                    b'{"command":"stop"}',
                    {
                        "Content-Type": "application/json",
                        "Authorization": authorization,
                    },
                )
                self.assertEqual((401, {"error": "unauthorized"}), (status, document))
        self.assertTrue(self.controller.idle)
        self.api.token = None
        status, document = self.json(
            "POST", "/v1/robot/commands", b'{"command":"stop"}'
        )
        self.assertEqual((403, {"error": "commands_disabled"}), (status, document))
        self.assertTrue(self.controller.idle)

    def test_foreign_host_header_is_refused(self):
        self.enable_commands()
        status, document = self.json(
            "POST",
            "/v1/robot/commands",
            b'{"command":"stop"}',
            {"Content-Type": "application/json", "Host": "attacker.example"},
        )
        self.assertEqual((403, {"error": "forbidden_host"}), (status, document))
        self.assertTrue(self.controller.idle)
        status, _ = self.json("GET", "/v1/status", headers={"Host": "localhost:9608"})
        self.assertEqual(200, status)

    def test_metrics_and_health_are_unchanged(self):
        status, content_type, _ = self.request("GET", "/metrics")
        self.assertEqual(200, status)
        self.assertTrue(content_type.startswith("text/plain"))
        status, _, _ = self.request("GET", "/healthz")
        self.assertIn(status, (200, 503))
        status, _, _ = self.request("POST", "/metrics", b"{}")
        self.assertEqual(404, status)


class ApiBindPolicyTest(unittest.TestCase):
    def test_loopback_detection(self):
        for bind in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
            self.assertTrue(is_loopback_bind(bind), bind)
        for bind in ("0.0.0.0", "::", "192.168.1.10", "base.local"):
            self.assertFalse(is_loopback_bind(bind), bind)

    def test_disabled_api_refuses_every_route(self):
        api = BaseApi(enabled=False)
        self.assertEqual(
            (403, {"error": "api_loopback_only"}),
            api.handle("GET", "/v1/status", {"Host": "127.0.0.1"}, b""),
        )

    def test_not_ready_until_attached(self):
        api = BaseApi()
        self.assertEqual(
            (503, {"error": "starting"}),
            api.handle("GET", "/v1/status", {"Host": "127.0.0.1"}, b""),
        )


if __name__ == "__main__":
    unittest.main()


class ApiTokenFileTest(unittest.TestCase):
    def test_token_is_created_private_and_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "api-token")
            token = load_or_create_api_token(path)
            self.assertIsNotNone(token)
            self.assertRegex(token.decode(), r"\A[0-9a-f]{64}\Z")
            self.assertEqual(0o600, stat.S_IMODE(os.stat(path).st_mode))
            self.assertEqual(token, load_or_create_api_token(path))

    def test_unsafe_or_invalid_token_files_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "api-token")
            with open(path, "w") as handle:
                handle.write("a" * 64)
            os.chmod(path, 0o644)
            self.assertIsNone(load_or_create_api_token(path))
            os.chmod(path, 0o600)
            self.assertEqual(b"a" * 64, load_or_create_api_token(path))
            with open(path, "w") as handle:
                handle.write("short")
            self.assertIsNone(load_or_create_api_token(path))
            link = os.path.join(directory, "link")
            os.symlink(path, link)
            self.assertIsNone(load_or_create_api_token(link))
            self.assertIsNone(
                load_or_create_api_token(os.path.join(directory, "missing", "token"))
            )
