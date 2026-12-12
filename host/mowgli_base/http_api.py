"""HTTP API and web UI.

Three listener policies:

- ``local``: loopback only, no authentication. The Host header must name the
  loopback interface, which defeats DNS-rebinding pages in a local browser.
- ``lan``: explicit opt-in, HTTP Basic authentication on every request.
  Plain HTTP: credentials and status are visible to anyone on the LAN.
- ``connect``: for the Mowgli Connect agent container, which authenticates
  users before proxying. Only peers inside ``allowed_peers`` (the Docker
  bridge networks) are served; the agent itself enforces session, role and
  Origin checks.

State-changing requests additionally need ``Content-Type: application/json``
and, when the browser sends ``Origin``, an Origin whose host matches Host.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import urlsplit

from host.mowgli_base import __version__
from host.mowgli_base.auth import BasicAuth
from host.mowgli_base.lora_client import COMMAND_ID, COMMANDS, LoraClient, LoraPoller

LOG = logging.getLogger(__name__)
IP_FREEBIND = getattr(socket, "IP_FREEBIND", 15)
MAX_BODY_BYTES = 1024
COMMAND_MIN_INTERVAL_S = 1.0
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
STATIC_FILES = {
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "icon.svg": "image/svg+xml",
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


@dataclass
class ListenerPolicy:
    name: str
    bind: str
    port: int
    auth: BasicAuth | None = None
    allowed_peers: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = field(
        default_factory=list
    )
    loopback_host_only: bool = False
    freebind: bool = False


class AppContext:
    """Everything the handlers read; built by the application."""

    def __init__(
        self,
        *,
        status: Any,
        source: Any,
        lora_client: LoraClient,
        lora_poller: LoraPoller,
        commands_enabled: bool,
        receiver: str,
        outputs: dict[str, Any],
    ) -> None:
        self.status, self.source = status, source
        self.lora_client, self.lora_poller = lora_client, lora_poller
        self.commands_enabled, self.receiver = commands_enabled, receiver
        self.outputs = outputs
        self.started_at = time.monotonic()
        self._command_lock = threading.Lock()
        self._last_command_at = -COMMAND_MIN_INTERVAL_S
        self.static = {
            name: resources.files("host.mowgli_base")
            .joinpath("static", name)
            .read_bytes()
            for name in ("index.html", *STATIC_FILES)
        }

    def health(self) -> dict[str, Any]:
        age = self.status.last_frame_age()
        source = self.source.snapshot()
        fresh = age is not None and age < 5.0
        return {
            "ok": bool(self.source.alive and source["connected"] and fresh),
            "gnss_connected": source["connected"],
            "rtcm_fresh": fresh,
            "last_rtcm_age_s": age,
        }

    def output_summary(self) -> dict[str, Any]:
        summary = {}
        for name, output in self.outputs.items():
            if output is None:
                summary[name] = None
                continue
            host, port = output.socket.getsockname()[:2]
            summary[name] = {"bind": host, "port": port, "clients": len(output.clients)}
        return summary

    def take_command_slot(self) -> bool:
        with self._command_lock:
            now = time.monotonic()
            if now - self._last_command_at < COMMAND_MIN_INTERVAL_S:
                return False
            self._last_command_at = now
            return True

    def combined(self, listener: str) -> dict[str, Any]:
        lora = self.lora_poller.snapshot()
        return {
            "server": {
                "version": __version__,
                "uptime_s": round(time.monotonic() - self.started_at, 1),
                "listener": listener,
                "receiver": self.receiver,
                "commands_enabled": self.commands_enabled,
            },
            "health": self.health(),
            "gnss": {"source": self.source.snapshot(), **self.status.gnss()},
            "rtcm": {**self.status.rtcm(), "outputs": self.output_summary()},
            "lora": {
                "health": lora["health"],
                "status": lora["status"],
                "polled_age_s": lora["polled_age_s"],
            },
            "robot": lora["telemetry"],
        }


def _host_only(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


class Handler(BaseHTTPRequestHandler):
    server_version = "mowgli-base-station"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 15  # close idle keep-alive connections so they do not pin threads
    policy: ListenerPolicy
    context: AppContext

    def log_message(self, format: str, *args: Any) -> None:
        LOG.debug("%s %s - " + format, self.policy.name, self.client_address[0], *args)

    # --- responses ----------------------------------------------------------
    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache: str = "no-store",
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(
        self, status: int, payload: object, extra: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        self._send(status, body, "application/json", extra=extra)

    # --- guards ------------------------------------------------------------
    def _guard(self) -> bool:
        policy = self.policy
        if policy.allowed_peers:
            try:
                peer = ipaddress.ip_address(self.client_address[0])
            except ValueError:
                peer = None
            if peer is None or not any(
                peer in network for network in policy.allowed_peers
            ):
                self._json(403, {"error": "peer_not_allowed"})
                return False
        if policy.loopback_host_only:
            host = _host_only(self.headers.get("Host", ""))
            if host not in LOOPBACK_HOSTS:
                self._json(403, {"error": "host_not_allowed"})
                return False
        if policy.auth is not None and not policy.auth.check(
            self.headers.get("Authorization")
        ):
            self._json(
                401,
                {"error": "unauthenticated"},
                extra={
                    "WWW-Authenticate": 'Basic realm="Mowgli base station", charset="UTF-8"'
                },
            )
            return False
        path = urlsplit(self.path).path
        if "//" in path or "/../" in path or path.endswith("/..") or "\\" in path:
            self._json(400, {"error": "bad_path"})
            return False
        return True

    def _same_origin_json(self) -> bool:
        if (
            not self.headers.get("Content-Type", "")
            .lower()
            .startswith("application/json")
        ):
            self._json(415, {"error": "json_required"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None:
            host = self.headers.get("Host", "").lower()
            if origin == "null" or urlsplit(origin).netloc.lower() != host:
                self._json(403, {"error": "cross_origin"})
                return False
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            self._json(403, {"error": "cross_origin"})
            return False
        return True

    # --- methods -----------------------------------------------------------
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if not self._guard():
            return
        path = urlsplit(self.path).path
        context = self.context
        if path in ("/", "/index.html"):
            self._send(
                200,
                context.static["index.html"],
                "text/html; charset=utf-8",
                cache="no-cache",
                extra={"Content-Security-Policy": CSP},
            )
        elif path.startswith("/static/") and path[8:] in STATIC_FILES:
            name = path[8:]
            self._send(200, context.static[name], STATIC_FILES[name], cache="no-cache")
        elif path == "/healthz":
            health = context.health()
            self._json(200 if health["ok"] else 503, health)
        elif path == "/api/v1/status":
            self._json(200, context.combined(self.policy.name))
        elif path == "/api/v1/gnss":
            self._json(
                200, {"source": context.source.snapshot(), **context.status.gnss()}
            )
        elif path == "/api/v1/rtcm":
            self._json(
                200, {**context.status.rtcm(), "outputs": context.output_summary()}
            )
        elif path == "/api/v1/lora":
            lora = context.lora_poller.snapshot()
            self._json(
                200, {key: lora[key] for key in ("health", "status", "polled_age_s")}
            )
        elif path == "/api/v1/robot/telemetry":
            self._json(200, context.lora_poller.snapshot()["telemetry"])
        elif path.startswith("/api/v1/robot/commands/"):
            command_id = path.rsplit("/", 1)[1]
            if not COMMAND_ID.match(command_id):
                self._json(400, {"error": "bad_command_id"})
                return
            status, body = context.lora_client.command_state(command_id)
            self._json(status, body)
        else:
            self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if not self._guard():
            return
        path = urlsplit(self.path).path
        if path != "/api/v1/robot/commands":
            self._json(404, {"error": "not_found"})
            return
        if not self._same_origin_json():
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 < length <= MAX_BODY_BYTES:
            self._json(413 if length > MAX_BODY_BYTES else 400, {"error": "bad_body"})
            self.close_connection = True
            return
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": "bad_json"})
            return
        command = body.get("command") if isinstance(body, dict) else None
        if command not in COMMANDS:
            self._json(400, {"error": "command_not_allowed"})
            return
        if not self.context.commands_enabled:
            self._json(403, {"error": "commands_disabled", "where": "base_station"})
            return
        if not self.context.take_command_slot():
            self._json(429, {"error": "too_many_commands"})
            return
        LOG.info(
            "robot command %s requested via %s listener from %s",
            command,
            self.policy.name,
            self.client_address[0],
        )
        status, response = self.context.lora_client.send_command(command)
        LOG.info("robot command %s: HTTP %s %s", command, status, response)
        self._json(status, response)

    def _method_not_allowed(self) -> None:
        if self._guard():
            self._json(
                405, {"error": "method_not_allowed"}, extra={"Allow": "GET, HEAD, POST"}
            )

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _method_not_allowed


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(
        self, address: tuple[str, int], handler: type, *, freebind: bool
    ) -> None:
        self._freebind = freebind
        super().__init__(address, handler)

    def server_bind(self) -> None:
        if self._freebind:
            # Bind the Docker gateway address even before docker0 exists.
            self.socket.setsockopt(socket.IPPROTO_IP, IP_FREEBIND, 1)
        super().server_bind()


def make_server(policy: ListenerPolicy, context: AppContext) -> ThreadingHTTPServer:
    handler = type(
        f"Handler_{policy.name}", (Handler,), {"policy": policy, "context": context}
    )
    server = _Server((policy.bind, policy.port), handler, freebind=policy.freebind)
    server.timeout = 1
    return server


def serve_in_thread(server: ThreadingHTTPServer, name: str) -> threading.Thread:
    thread = threading.Thread(
        target=server.serve_forever, name=f"http-{name}", daemon=True
    )
    thread.start()
    return thread
