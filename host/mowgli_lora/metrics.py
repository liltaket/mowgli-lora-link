"""Small dependency-free Prometheus text and JSON metrics registry."""

from __future__ import annotations

import json
import os
import re
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Metrics:
    def __init__(self) -> None:
        self._values: Counter[str] = Counter()
        self._details: dict[str, object] = {}
        self._warnings: dict[str, str] = {}
        self._lock = threading.Lock()

    def set_detail(self, name: str, value: object) -> None:
        """Publish a JSON-serialisable state object under ``/healthz``."""
        with self._lock:
            self._details[name] = value

    def set_warning(self, name: str, message: str | None) -> None:
        """Raise (or clear, with ``None``) a non-fatal health warning."""
        with self._lock:
            if message is None:
                self._warnings.pop(name, None)
            else:
                self._warnings[name] = message

    def health_extras(self) -> tuple[dict[str, object], dict[str, str]]:
        with self._lock:
            return dict(self._details), dict(self._warnings)

    def add(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._values[name] += amount

    def set(self, name: str, value: float) -> None:
        with self._lock:
            self._values[name] = value

    def snapshot(self) -> dict[str, int | float]:
        with self._lock:
            return dict(self._values)

    def prometheus(self) -> str:
        return "".join(
            f"mowgli_lora_{key} {value}\n" for key, value in self.snapshot().items()
        )


def health_for_role(metrics: Metrics, role: str) -> tuple[bool, dict[str, bool]]:
    """Return conservative process health, distinct from detailed metrics."""
    values = metrics.snapshot()
    modem = bool(values.get("modem_connected", 0))
    handshake = bool(values.get("modem_handshake_complete", 0))
    radio_ready = bool(values.get("modem_radio_ready", 0))
    checks = {
        "modem_connected": modem,
        "modem_handshake_complete": handshake,
        "modem_radio_ready": radio_ready,
    }
    # Set only when INFO reports a profile outside radio.allowed_profiles.
    checks["radio_profile_allowed"] = not values.get("modem_profile_blocked", 0)
    if role == "base":
        # A base process without an RTCM source is alive but cannot perform its
        # sole transport job, therefore report degraded rather than healthy.
        checks["rtcm_source_connected"] = bool(values.get("rtcm_source_connected", 0))
        # A connected source whose frames are all filtered away transmits
        # nothing; report that rather than a misleading ``ok``.
        checks["rtcm_forwarding"] = not values.get("rtcm_filter_starved", 0)
    return all(checks.values()), checks


def serve_metrics(
    metrics: Metrics,
    bind: str,
    port: int,
    *,
    role: str | None = None,
    api: object | None = None,
) -> ThreadingHTTPServer:
    """Serve /metrics, /healthz and, when given, the local ``/v1/`` API.

    ``api`` provides ``MAX_BODY`` and ``handle(method, path, headers, body)``
    returning ``(status, json_document)``.
    """
    # Capture the producer's systemd identity once, not per HTTP receipt. It is
    # intentionally absent for manually launched/legacy services.
    invocation_id = os.environ.get("INVOCATION_ID", "")
    if not re.fullmatch(r"[a-f0-9]{32}", invocation_id):
        invocation_id = ""

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def _send_json(self, status: int, document: object) -> None:
            payload = json.dumps(document).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _api(self, method: str) -> None:
            body = b""
            if method == "POST":
                if self.headers.get("Transfer-Encoding"):
                    self.close_connection = True
                    self._send_json(400, {"error": "invalid_request"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    self.close_connection = True
                    self._send_json(411, {"error": "length_required"})
                    return
                if not 0 <= length <= api.MAX_BODY:
                    self.close_connection = True
                    self._send_json(413, {"error": "request_too_large"})
                    return
                body = self.rfile.read(length)
            status, document = api.handle(method, self.path, self.headers, body)
            self._send_json(status, document)

        def do_POST(self) -> None:
            if api is not None and self.path.startswith("/v1/"):
                self._api("POST")
            else:
                self.send_error(404)

        def do_GET(self) -> None:
            if api is not None and self.path.startswith("/v1/"):
                self._api("GET")
                return
            if self.path == "/metrics":
                content_type, body = "text/plain; version=0.0.4", metrics.prometheus()
            elif self.path == "/healthz":
                content_type = "application/json"
                if role is None:
                    healthy, checks = True, {}
                else:
                    healthy, checks = health_for_role(metrics, role)
                health = {
                    "status": "ok" if healthy else "degraded",
                    "role": role,
                    "checks": checks,
                }
                if not checks.get("radio_profile_allowed", True):
                    health["reason"] = "radio_profile_not_allowed"
                details, warnings = metrics.health_extras()
                health.update(details)
                if warnings:
                    health["warnings"] = warnings
                if invocation_id:
                    health["invocation_id"] = invocation_id
                body = json.dumps(health)
            else:
                self.send_error(404)
                return
            payload = body.encode()
            self.send_response(200 if self.path == "/metrics" or healthy else 503)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer((bind, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
