"""Client for the LoRa base service's local HTTP API (default 127.0.0.1:9608).

Contract (endpoints after ``/healthz`` may not exist yet; a 404 means
"not available", never an error):

- ``GET /healthz`` -> JSON health (exists today)
- ``GET /v1/status`` -> {modem{...}, rtcm{...}, robot_link{...}}
- ``GET /v1/robot/telemetry`` -> {"available", "age_s", "telemetry"}
- ``POST /v1/robot/commands`` {"command": "stop"|"home"|"start"}
  -> 202 {"id","command","state"} | 403 commands_disabled | 400 command_not_allowed
- ``GET /v1/robot/commands/<id>`` -> {"id","command","state","result",
  "created_at","updated_at"}

The service is always on loopback: the client refuses any other address,
ignores proxy settings and never follows redirects, so the command token
cannot leave the host. Each request has one deadline for connect, send and
the whole response.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import stat
import threading
import time
from typing import Any
from urllib.parse import urlsplit

LOG = logging.getLogger(__name__)

COMMANDS = ("stop", "home", "start")
COMMAND_STATES = ("pending", "sent", "acked", "rejected", "expired", "failed")
COMMAND_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TELEMETRY_FIELDS = (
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
)
STATUS_FIELDS = {
    "modem": (
        "connected",
        "radio_ready",
        "profile_id",
        "profile_name",
        "airtime_budget_ms",
        "airtime_used_ms",
        "airtime_remaining_ms",
        "airtime_warmup_remaining_ms",
    ),
    "rtcm": ("source_connected", "frames_sent", "bytes_per_s", "last_frame_age_s"),
    "robot_link": ("last_rx_age_s", "rssi_dbm", "snr_db"),
}
MAX_RESPONSE_BYTES = 64 * 1024
MAX_TOKEN_FILE_BYTES = 256


def loopback_endpoint(url: str) -> tuple[str, int]:
    """Return (host, port) of ``http://<loopback IP>[:port]``; else ValueError."""
    parts = urlsplit(url)
    if (
        parts.scheme != "http"
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/")
    ):
        raise ValueError("the LoRa service URL must look like http://127.0.0.1:9608")
    host = parts.hostname or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError(
            "the LoRa service URL must name a loopback address (127.0.0.1 or [::1]); "
            "the command token must not leave this host"
        )
    try:
        port = parts.port or 80
    except ValueError as exc:
        raise ValueError("the LoRa service URL has a bad port") from exc
    return host, port


class _DeadlineSocket(socket.socket):
    """A socket whose reads share one absolute deadline (no slow-trickle hang)."""

    deadline = float("inf")

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("LoRa service response deadline passed")
        self.settimeout(remaining)
        return super().recv_into(buffer, nbytes, flags)


class _Connection(http.client.HTTPConnection):
    """Plain HTTP to a loopback address: no proxy, no redirect, one deadline."""

    def __init__(self, host: str, port: int, deadline: float) -> None:
        super().__init__(host, port, timeout=max(0.01, deadline - time.monotonic()))
        self._deadline = deadline

    def connect(self) -> None:
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        sock = _DeadlineSocket(family, socket.SOCK_STREAM)
        sock.deadline = self._deadline
        try:
            sock.settimeout(max(0.01, self._deadline - time.monotonic()))
            sock.connect((self.host, self.port))
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def _scalar(value: object) -> object:
    return (
        value if isinstance(value, (str, int, float, bool)) or value is None else None
    )


def _pick(source: object, names: tuple[str, ...]) -> dict[str, object]:
    data = source if isinstance(source, dict) else {}
    return {name: _scalar(data.get(name)) for name in names}


def normalize_status(body: object) -> dict[str, Any]:
    data = body if isinstance(body, dict) else {}
    return {
        section: _pick(data.get(section), names)
        for section, names in STATUS_FIELDS.items()
    }


def normalize_telemetry(body: object) -> dict[str, Any]:
    data = body if isinstance(body, dict) else {}
    telemetry = data.get("telemetry")
    age = data.get("age_s")
    return {
        "available": data.get("available") is True,
        "age_s": age
        if isinstance(age, (int, float)) and not isinstance(age, bool)
        else None,
        "telemetry": _pick(telemetry, TELEMETRY_FIELDS)
        if isinstance(telemetry, dict)
        else None,
    }


def normalize_command(body: object) -> dict[str, Any] | None:
    if not isinstance(body, dict):
        return None
    command_id, command, state = body.get("id"), body.get("command"), body.get("state")
    if not isinstance(command_id, str) or not COMMAND_ID.match(command_id):
        return None
    if command not in COMMANDS or state not in COMMAND_STATES:
        return None
    result = body.get("result")
    return {
        "id": command_id,
        "command": command,
        "state": state,
        "result": result if isinstance(result, str) else None,
        "created_at": _scalar(body.get("created_at")),
        "updated_at": _scalar(body.get("updated_at")),
    }


class LoraClient:
    def __init__(
        self, base_url: str, timeout: float = 2.0, token_file: str | None = None
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.host, self.port = loopback_endpoint(self.base_url)
        self.timeout = timeout
        self.token_file = token_file
        self._token_problem: str | None = None

    def _token(self) -> str | None:
        """Read the command token on each use; the LoRa service creates it.

        Only a regular file without group or other permissions is used: a
        token anyone else could read is treated as leaked, not sent.
        """
        if not self.token_file:
            return None
        problem, token = None, None
        try:
            fd = os.open(self.token_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as exc:
            problem = f"unreadable: {exc.strerror or exc}"
        else:
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    problem = "not a regular file"
                elif info.st_mode & 0o077:
                    problem = (
                        f"mode {stat.S_IMODE(info.st_mode):04o} lets other users "
                        "read it; expected 0600"
                    )
                else:
                    try:
                        text = handle.read(MAX_TOKEN_FILE_BYTES).decode("ascii")
                    except UnicodeDecodeError:
                        problem = "not ASCII"
                    else:
                        token = text.strip() or None
                        problem = None if token else "empty"
        if problem != self._token_problem:  # log each new problem once
            if problem:
                LOG.warning("LoRa command token %s %s", self.token_file, problem)
            self._token_problem = problem
        return token

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int | None, object]:
        """Return (HTTP status, decoded JSON or None); status None = unreachable."""
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
            token = self._token()
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
        connection = _Connection(self.host, self.port, time.monotonic() + self.timeout)
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            status, raw = response.status, response.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            LOG.debug("LoRa service %s %s unreachable: %s", method, path, exc)
            return None, None
        finally:
            connection.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            return status, None
        try:
            return status, json.loads(raw) if raw else None
        except (ValueError, UnicodeDecodeError):
            return status, None

    def healthz(self) -> dict[str, Any]:
        status, body = self._request("GET", "/healthz")
        if status is None:
            return {"reachable": False, "healthy": None, "detail": None}
        return {
            "reachable": True,
            "healthy": status == 200,
            "detail": body if isinstance(body, dict) else None,
        }

    def status(self) -> dict[str, Any]:
        status, body = self._request("GET", "/v1/status")
        if status is None:
            return {"available": False, "reason": "unreachable"}
        if status == 404:
            return {"available": False, "reason": "not_implemented"}
        if status != 200 or not isinstance(body, dict):
            return {"available": False, "reason": f"http_{status}"}
        return {"available": True, **normalize_status(body)}

    def telemetry(self) -> dict[str, Any]:
        status, body = self._request("GET", "/v1/robot/telemetry")
        if status is None:
            return {
                "available": False,
                "age_s": None,
                "telemetry": None,
                "reason": "unreachable",
            }
        if status == 404:
            return {
                "available": False,
                "age_s": None,
                "telemetry": None,
                "reason": "not_implemented",
            }
        if status != 200:
            return {
                "available": False,
                "age_s": None,
                "telemetry": None,
                "reason": f"http_{status}",
            }
        return {**normalize_telemetry(body), "reason": None}

    def send_command(self, command: str) -> tuple[int, dict[str, Any]]:
        if command not in COMMANDS:
            return 400, {"error": "command_not_allowed"}
        status, body = self._request("POST", "/v1/robot/commands", {"command": command})
        if status is None:
            return 503, {"error": "lora_service_unreachable"}
        if status == 404:
            return 501, {"error": "commands_not_available"}
        if status == 401:
            # The LoRa service's token file is missing, unreadable or rotated.
            return 503, {"error": "lora_command_token_rejected"}
        if status == 202:
            normalized = normalize_command(body)
            if normalized is None:
                return 502, {"error": "bad_lora_response"}
            return 202, normalized
        if status in (400, 403) and isinstance(body, dict):
            error = body.get("error")
            if error in ("commands_disabled", "command_not_allowed"):
                return status, {"error": error}
        return 502, {"error": f"lora_http_{status}"}

    def command_state(self, command_id: str) -> tuple[int, dict[str, Any]]:
        if not COMMAND_ID.match(command_id):
            return 400, {"error": "bad_command_id"}
        status, body = self._request("GET", f"/v1/robot/commands/{command_id}")
        if status is None:
            return 503, {"error": "lora_service_unreachable"}
        if status == 404:
            return 404, {"error": "unknown_command"}
        if status != 200:
            return 502, {"error": f"lora_http_{status}"}
        normalized = normalize_command(body)
        if normalized is None:
            return 502, {"error": "bad_lora_response"}
        return 200, normalized


class LoraPoller:
    """Poll status, telemetry and health in the background; serve cached copies."""

    def __init__(self, client: LoraClient, interval: float = 2.0) -> None:
        self.client, self.interval = client, interval
        #: A snapshot older than this means polling itself is stuck.
        self.stale_after_s = 2 * interval + 3 * client.timeout + 1.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._cache: dict[str, Any] = {
            "health": {"reachable": False, "healthy": None, "detail": None},
            "status": {"available": False, "reason": "not_polled_yet"},
            "telemetry": {
                "available": False,
                "age_s": None,
                "telemetry": None,
                "reason": "not_polled_yet",
            },
        }
        self._polled_at: float | None = None
        self._thread = threading.Thread(
            target=self._run, name="lora-poller", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def poll_once(self) -> None:
        health = self.client.healthz()
        if health["reachable"]:
            status, telemetry = self.client.status(), self.client.telemetry()
        else:
            status = {"available": False, "reason": "unreachable"}
            telemetry = {
                "available": False,
                "age_s": None,
                "telemetry": None,
                "reason": "unreachable",
            }
        with self._lock:
            self._cache = {"health": health, "status": status, "telemetry": telemetry}
            self._polled_at = time.monotonic()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:  # never let a poll failure kill the thread
                LOG.exception("LoRa poll failed")
            self._stop.wait(self.interval)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            age = (
                None if self._polled_at is None else time.monotonic() - self._polled_at
            )
            return {
                **self._cache,
                "polled_age_s": None if age is None else round(age, 2),
            }

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()
