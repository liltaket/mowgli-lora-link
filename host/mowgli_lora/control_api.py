"""Local base-station HTTP API served on the metrics server.

Contract (all JSON; unknown values are ``null``):

* ``GET /v1/status``
* ``GET /v1/robot/telemetry``
* ``POST /v1/robot/commands`` with ``{"command": "stop"|"home"|"start"}``
* ``GET /v1/robot/commands/<id>``

The API is loopback-only unless explicitly configured otherwise. Requests
must name a loopback ``Host`` (DNS-rebinding guard) and POST bodies must be
``application/json`` (a browser cannot send that cross-origin without a CORS
preflight, which this server never grants).

Loopback TCP cannot tell local users apart, so ``POST /v1/robot/commands``
additionally requires ``Authorization: Bearer <token>``. The token lives in a
``0600`` file owned by the service user (default
``/var/lib/mowgli-lora/api-token``); the base service creates it on first
start when commands are enabled. Other local accounts cannot read it.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Mapping

from tools.lora_usb.application import TelemetryV2

from .telemetry import sample_to_api

LOG = logging.getLogger(__name__)
TOKEN_HEX_CHARS = 64
TOKEN_PATTERN = re.compile(r"[0-9a-f]{64}")


def load_or_create_api_token(path: str) -> bytes | None:
    """Return the command API token, creating a ``0600`` file if absent.

    Returns ``None`` (commands refused) when the file cannot be created or is
    not a private regular file owned by this user with a valid token.
    """
    try:
        try:
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "w") as output:
                output.write(secrets.token_hex(TOKEN_HEX_CHARS // 2) + "\n")
                output.flush()
                os.fsync(output.fileno())
            LOG.info("created command API token file %s", path)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor) as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                LOG.error("%s must be a 0600 file owned by this user", path)
                return None
            token = handle.read(TOKEN_HEX_CHARS + 2).strip()
    except OSError as exc:
        LOG.error("command API token unavailable (%s): %s", path, exc)
        return None
    if not TOKEN_PATTERN.fullmatch(token):
        LOG.error("%s does not contain a %d-character hex token", path, TOKEN_HEX_CHARS)
        return None
    return token.encode()


COMMAND_PATH = re.compile(r"/v1/robot/commands/([0-9a-f]{16})")
LOOPBACK_HOSTS = re.compile(r"(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?")


def is_loopback_bind(bind: str) -> bool:
    if bind == "localhost":
        return True
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return False


class RobotLinkState:
    """Latest robot packet metrics and telemetry; written by the service loop."""

    TELEMETRY_RETAIN_S = 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_rx_at: float | None = None
        self.rssi_dbm: float | None = None
        self.snr_db: float | None = None
        self._telemetry: tuple[TelemetryV2, float] | None = None

    def on_packet(
        self, now: float, rssi_dbm: float | None, snr_db: float | None
    ) -> None:
        with self._lock:
            self.last_rx_at = now
            self.rssi_dbm, self.snr_db = rssi_dbm, snr_db

    def on_telemetry(self, sample: TelemetryV2, now: float, source_age_ms: int) -> None:
        with self._lock:
            self._telemetry = (sample, now - source_age_ms / 1000)

    def link_document(self, now: float) -> dict[str, object]:
        with self._lock:
            return {
                "last_rx_age_s": None
                if self.last_rx_at is None
                else round(max(0.0, now - self.last_rx_at), 3),
                "rssi_dbm": self.rssi_dbm,
                "snr_db": self.snr_db,
            }

    def telemetry_document(self, now: float) -> dict[str, object]:
        with self._lock:
            telemetry = self._telemetry
        if telemetry is None or now - telemetry[1] > self.TELEMETRY_RETAIN_S:
            return {"available": False, "age_s": None, "telemetry": None}
        sample, sampled_at = telemetry
        return {
            "available": True,
            "age_s": round(max(0.0, now - sampled_at), 3),
            "telemetry": sample_to_api(sample),
        }


class BaseApi:
    MAX_BODY = 1024

    def __init__(
        self,
        *,
        enabled: bool = True,
        allow_any_host: bool = False,
        token: bytes | None = None,
        monotonic=None,
    ) -> None:
        self.enabled = enabled
        self.allow_any_host = allow_any_host
        self.token = token
        self._monotonic = monotonic or time.monotonic
        self.status: Callable[[float], dict[str, object]] | None = None
        self.link: RobotLinkState | None = None
        self.controller = None

    def attach(self, status, link: RobotLinkState, controller=None) -> None:
        self.status, self.link, self.controller = status, link, controller

    def handle(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes
    ) -> tuple[int, dict[str, object]]:
        if not self.enabled:
            return 403, {"error": "api_loopback_only"}
        if not self.allow_any_host and not LOOPBACK_HOSTS.fullmatch(
            headers.get("Host") or ""
        ):
            return 403, {"error": "forbidden_host"}
        if self.status is None or self.link is None:
            return 503, {"error": "starting"}
        path = path.split("?", 1)[0]
        now = self._monotonic()
        if method == "GET" and path == "/v1/status":
            document = self.status(now)
            document["robot_link"] = self.link.link_document(now)
            return 200, document
        if method == "GET" and path == "/v1/robot/telemetry":
            return 200, self.link.telemetry_document(now)
        if path == "/v1/robot/commands":
            if method != "POST":
                return 405, {"error": "method_not_allowed"}
            return self._post_command(headers, body)
        match = COMMAND_PATH.fullmatch(path)
        if match and method == "GET":
            record = None if self.controller is None else self.controller.get(match[1])
            if record is None:
                return 404, {"error": "not_found"}
            return 200, record
        return 404, {"error": "not_found"}

    def _post_command(
        self, headers: Mapping[str, str], body: bytes
    ) -> tuple[int, dict[str, object]]:
        content_type = (headers.get("Content-Type") or "").split(";", 1)[0]
        if content_type.strip().lower() != "application/json":
            return 415, {"error": "unsupported_media_type"}
        if self.controller is None or not self.controller.enabled or not self.token:
            return 403, {"error": "commands_disabled"}
        supplied = (headers.get("Authorization") or "").encode("latin-1", "replace")
        if not hmac.compare_digest(supplied, b"Bearer " + self.token):
            return 401, {"error": "unauthorized"}
        try:
            document = json.loads(body)
        except ValueError:
            return 400, {"error": "invalid_request"}
        if not isinstance(document, dict) or set(document) != {"command"}:
            return 400, {"error": "invalid_request"}
        return self.controller.submit(document["command"])
