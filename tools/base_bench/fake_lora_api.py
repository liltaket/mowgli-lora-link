"""Fake LoRa base-service HTTP API (port 9608 contract) for tests and smoke runs.

Implements ``/healthz`` as the real service does today and the planned
``/v1/status``, ``/v1/robot/telemetry`` and ``/v1/robot/commands`` contract.
Commands advance pending -> sent -> acked on a timer (or ``--reject``).
``--legacy`` serves only ``/healthz`` and ``/metrics``, like the current
service, so clients can be tested against 404s.

Run: python -m tools.base_bench.fake_lora_api --port 19608 [--commands-disabled]
"""

from __future__ import annotations

import argparse
import itertools
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeLoraApi:
    def __init__(
        self,
        *,
        legacy: bool = False,
        commands_enabled: bool = True,
        step_s: float = 0.2,
        final_state: str = "acked",
    ) -> None:
        self.legacy, self.commands_enabled = legacy, commands_enabled
        self.step_s, self.final_state = step_s, final_state
        self.commands: dict[str, dict[str, Any]] = {}
        self.received: list[dict[str, Any]] = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.started = time.time()

    def command_view(self, command_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = self.commands.get(command_id)
            if record is None:
                return None
            elapsed = time.time() - record["created_at"]
            states = ["pending", "sent", self.final_state]
            index = min(int(elapsed / self.step_s), 2) if self.step_s > 0 else 2
            state = states[index]
            result = None
            if state == "rejected":
                result = "robot refused"
            return {
                "id": command_id,
                "command": record["command"],
                "state": state,
                "result": result,
                "created_at": record["created_at"],
                "updated_at": record["created_at"] + index * self.step_s,
            }

    def handler(self) -> type[BaseHTTPRequestHandler]:
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def _json(self, status: int, body: object) -> None:
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    checks = {
                        "modem_connected": True,
                        "modem_handshake_complete": True,
                        "modem_radio_ready": True,
                        "rtcm_source_connected": True,
                    }
                    self._json(200, {"status": "ok", "role": "base", "checks": checks})
                elif self.path == "/metrics":
                    payload = b"mowgli_lora_modem_connected 1\n"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif api.legacy:
                    self.send_error(404)
                elif self.path == "/v1/status":
                    self._json(
                        200,
                        {
                            "modem": {
                                "connected": True,
                                "radio_ready": True,
                                "profile_id": 3,
                                "profile_name": "eu868-869p85-sf5-bw250",
                            },
                            "rtcm": {
                                "source_connected": True,
                                "frames_sent": 1234,
                                "bytes_per_s": 973.0,
                                "last_frame_age_s": 0.4,
                            },
                            "robot_link": {
                                "last_rx_age_s": 1.2,
                                "rssi_dbm": -88,
                                "snr_db": 7.5,
                            },
                            "extra": {"ignored": True},
                        },
                    )
                elif self.path == "/v1/robot/telemetry":
                    self._json(
                        200,
                        {
                            "available": True,
                            "age_s": 1.2,
                            "telemetry": {
                                "battery_mv": 25200,
                                "battery_percent": 81,
                                "latitude": 59.32931,
                                "longitude": 18.06861,
                                "speed_m_s": 0.31,
                                "fix_type": "rtk fixed",
                                "satellites": 27,
                                "rtcm_age_ms": 650,
                                "state": "mowing",
                                "emergency": None,
                                "unexpected": "dropped",
                            },
                        },
                    )
                elif self.path.startswith("/v1/robot/commands/"):
                    view = api.command_view(self.path.rsplit("/", 1)[1])
                    if view is None:
                        self._json(404, {"error": "unknown_command"})
                    else:
                        self._json(200, view)
                else:
                    self.send_error(404)

            def do_POST(self) -> None:
                if api.legacy or self.path != "/v1/robot/commands":
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = {}
                api.received.append(body)
                if not api.commands_enabled:
                    self._json(403, {"error": "commands_disabled"})
                    return
                command = body.get("command") if isinstance(body, dict) else None
                if command not in ("stop", "home", "start"):
                    self._json(400, {"error": "command_not_allowed"})
                    return
                command_id = f"c{next(api._ids):06d}"
                with api._lock:
                    api.commands[command_id] = {
                        "command": command,
                        "created_at": time.time(),
                    }
                self._json(
                    202, {"id": command_id, "command": command, "state": "pending"}
                )

        return Handler

    def serve(self, bind: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer((bind, port), self.handler())
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=19608)
    parser.add_argument("--legacy", action="store_true")
    parser.add_argument("--commands-disabled", action="store_true")
    parser.add_argument("--reject", action="store_true")
    args = parser.parse_args()
    api = FakeLoraApi(
        legacy=args.legacy,
        commands_enabled=not args.commands_disabled,
        step_s=1.0,
        final_state="rejected" if args.reject else "acked",
    )
    server = api.serve(args.bind, args.port)
    print(f"fake LoRa API on {args.bind}:{server.server_address[1]}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
