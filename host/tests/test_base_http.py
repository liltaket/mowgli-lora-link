import base64
import http.client
import ipaddress
import json
import unittest

from host.mowgli_base.auth import BasicAuth, hash_password
from host.mowgli_base.http_api import (
    AppContext,
    ListenerPolicy,
    make_server,
    serve_in_thread,
)
from host.mowgli_base.lora_client import LoraClient, LoraPoller
from host.mowgli_base.status import BaseStatus
from tools.base_bench.fake_lora_api import FakeLoraApi


class FakeSource:
    alive = True

    def snapshot(self):
        return {
            "source": "tcp test",
            "connected": True,
            "connects": 1,
            "last_error": None,
            "splitter": {},
        }


class HttpApiTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeLoraApi(step_s=0)
        lora_server = self.api.serve()
        self.addCleanup(lora_server.server_close)
        self.addCleanup(lora_server.shutdown)
        client = LoraClient(f"http://127.0.0.1:{lora_server.server_address[1]}")
        poller = LoraPoller(client)
        poller.poll_once()
        self.context = AppContext(
            status=BaseStatus(),
            source=FakeSource(),
            lora_client=client,
            lora_poller=poller,
            commands_enabled=True,
            receiver="um98x",
            outputs={"tcp": None, "ntrip": None},
        )

    def serve(self, policy: ListenerPolicy):
        server = make_server(policy, self.context)
        serve_in_thread(server, policy.name)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def request(self, port, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"Host": f"127.0.0.1:{port}", **(headers or {})}
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def local(self):
        return self.serve(
            ListenerPolicy("local", "127.0.0.1", 0, loopback_host_only=True)
        )

    def post(self, port, payload, **headers):
        body = json.dumps(payload).encode()
        base = {
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
        }
        return self.request(
            port, "POST", "/api/v1/robot/commands", body, {**base, **headers}
        )

    def test_index_has_head_and_strict_headers(self):
        port = self.local()
        response, body = self.request(port, "GET", "/")
        self.assertEqual(200, response.status)
        self.assertIn(b"<head>", body)
        self.assertIn(b"not an emergency stop", body)
        self.assertIn(
            "script-src 'self'", response.getheader("Content-Security-Policy")
        )
        self.assertEqual("DENY", response.getheader("X-Frame-Options"))
        for name in ("app.js", "app.css", "icon.svg"):
            response, _ = self.request(port, "GET", f"/static/{name}")
            self.assertEqual(200, response.status, name)
        response, _ = self.request(port, "GET", "/static/../config.py")
        self.assertEqual(400, response.status)

    def test_status_endpoints(self):
        port = self.local()
        response, body = self.request(port, "GET", "/api/v1/status")
        status = json.loads(body)
        self.assertEqual(200, response.status)
        self.assertEqual("no-store", response.getheader("Cache-Control"))
        self.assertEqual("local", status["server"]["listener"])
        self.assertTrue(status["lora"]["status"]["available"])
        self.assertEqual("mowing", status["robot"]["telemetry"]["state"])
        for path in (
            "/api/v1/gnss",
            "/api/v1/rtcm",
            "/api/v1/lora",
            "/api/v1/robot/telemetry",
        ):
            response, _ = self.request(port, "GET", path)
            self.assertEqual(200, response.status, path)
        response, body = self.request(port, "GET", "/healthz")
        self.assertEqual(503, response.status)  # no RTCM received yet
        self.assertFalse(json.loads(body)["rtcm_fresh"])

    def test_loopback_listener_rejects_foreign_host_header(self):
        port = self.local()
        response, _ = self.request(
            port, "GET", "/api/v1/status", headers={"Host": "evil.example"}
        )
        self.assertEqual(403, response.status)
        response, _ = self.request(port, "GET", "/", headers={"Host": "localhost"})
        self.assertEqual(200, response.status)

    def test_command_flow_and_state(self):
        port = self.local()
        response, body = self.post(port, {"command": "home"})
        self.assertEqual(202, response.status)
        command = json.loads(body)
        response, body = self.request(
            port, "GET", f"/api/v1/robot/commands/{command['id']}"
        )
        self.assertEqual("acked", json.loads(body)["state"])
        self.assertEqual([{"command": "home"}], self.api.received)

    def test_command_guards(self):
        port = self.local()
        response, body = self.post(port, {"command": "blade_on"})
        self.assertEqual(
            (400, "command_not_allowed"), (response.status, json.loads(body)["error"])
        )
        response, _ = self.post(port, {"command": "stop"}, Origin="http://evil.example")
        self.assertEqual(403, response.status)
        response, _ = self.post(
            port, {"command": "stop"}, **{"Content-Type": "text/plain"}
        )
        self.assertEqual(415, response.status)
        response, _ = self.post(
            port, {"command": "stop"}, **{"Sec-Fetch-Site": "cross-site"}
        )
        self.assertEqual(403, response.status)
        self.assertEqual([], self.api.received)
        response, _ = self.post(port, {"command": "stop"})
        self.assertEqual(202, response.status)
        response, body = self.post(port, {"command": "stop"})
        self.assertEqual(429, response.status)  # one command per second
        self.context.commands_enabled = False
        self.context._last_command_at = -10
        response, body = self.post(port, {"command": "stop"})
        self.assertEqual(
            (403, "commands_disabled"), (response.status, json.loads(body)["error"])
        )
        response, _ = self.request(port, "DELETE", "/api/v1/robot/commands")
        self.assertEqual(405, response.status)

    def test_lan_listener_requires_basic_auth(self):
        auth = BasicAuth("admin", hash_password("correct horse", iterations=60_000))
        port = self.serve(ListenerPolicy("lan", "127.0.0.1", 0, auth=auth))
        response, _ = self.request(
            port, "GET", "/api/v1/status", headers={"Host": "base.lan"}
        )
        self.assertEqual(401, response.status)
        self.assertIn("Basic", response.getheader("WWW-Authenticate"))
        bad = base64.b64encode(b"admin:wrong").decode()
        response, _ = self.request(
            port, "GET", "/", headers={"Authorization": f"Basic {bad}"}
        )
        self.assertEqual(401, response.status)
        good = base64.b64encode(b"admin:correct horse").decode()
        response, _ = self.request(
            port,
            "GET",
            "/api/v1/status",
            headers={"Authorization": f"Basic {good}", "Host": "base.lan"},
        )
        self.assertEqual(200, response.status)

    def test_connect_listener_serves_only_allowed_peers(self):
        allowed = ListenerPolicy(
            "connect",
            "127.0.0.1",
            0,
            allowed_peers=[ipaddress.ip_network("127.0.0.0/8")],
        )
        port = self.serve(allowed)
        response, body = self.request(
            port, "GET", "/api/v1/status", headers={"Host": "base.example"}
        )
        self.assertEqual(200, response.status)
        self.assertEqual("connect", json.loads(body)["server"]["listener"])
        denied = ListenerPolicy(
            "connect",
            "127.0.0.1",
            0,
            allowed_peers=[ipaddress.ip_network("172.16.0.0/12")],
        )
        port = self.serve(denied)
        response, _ = self.request(port, "GET", "/", headers={"Host": "base.example"})
        self.assertEqual(403, response.status)


if __name__ == "__main__":
    unittest.main()
