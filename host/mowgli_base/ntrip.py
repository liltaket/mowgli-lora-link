"""Minimal NTRIP caster for one mountpoint (off by default).

Serves the same RTCM3 frames as the local TCP output to authenticated
NTRIP clients. NTRIP 1 clients get ``ICY 200 OK``; clients that send
``Ntrip-Version: Ntrip/2.0`` get an HTTP/1.1 200 response without chunked
transfer encoding (accepted by common rovers, not strictly NTRIP 2.0).
Plain TCP, no TLS: put it behind a VPN or a TLS proxy for internet use.
"""

from __future__ import annotations

import socket
import time
from collections import deque
from dataclasses import dataclass, field

from host.mowgli_base.auth import BasicAuth
from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.service import TcpRtcmOutput

MAX_REQUEST_BYTES = 4096
HANDSHAKE_TIMEOUT_S = 5.0
MAX_PENDING = 8


@dataclass
class _Pending:
    accepted_at: float
    data: bytearray = field(default_factory=bytearray)


class NtripCaster(TcpRtcmOutput):
    """``TcpRtcmOutput`` whose clients must pass an NTRIP handshake first."""

    def __init__(
        self,
        bind: str,
        port: int,
        mountpoint: str,
        auth: BasicAuth,
        metrics: Metrics | None = None,
        *,
        latitude: float = 0.0,
        longitude: float = 0.0,
    ) -> None:
        super().__init__(bind, port, metrics or Metrics())
        self.mountpoint, self.auth = mountpoint, auth
        self.latitude, self.longitude = latitude, longitude
        self.pending: dict[socket.socket, _Pending] = {}

    def sourcetable(self) -> bytes:
        entry = (
            f"STR;{self.mountpoint};{self.mountpoint};RTCM 3.3;"
            "1005(10),1074(1),1084(1),1094(1),1124(1),1230(10);2;GPS+GLO+GAL+BDS;"
            f"SNIP;XXX;{self.latitude:.2f};{self.longitude:.2f};0;0;mowgli-base-station;"
            "none;B;N;0;\r\n"
        )
        return entry.encode("ascii")

    def _accept(self) -> None:
        now = time.monotonic()
        try:
            while True:
                client, _ = self.socket.accept()
                if (
                    len(self.pending) >= MAX_PENDING
                    or len(self.clients) >= self.MAX_CLIENTS
                ):
                    client.close()
                    self.metrics.add("ntrip_clients_rejected_limit")
                    continue
                client.setblocking(False)
                self.pending[client] = _Pending(now)
        except BlockingIOError:
            pass
        self._handshake(now)

    def _finish(self, client: socket.socket, response: bytes, *, stream: bool) -> None:
        self.pending.pop(client, None)
        try:
            client.setblocking(True)
            client.settimeout(1.0)
            client.sendall(response)
            client.setblocking(False)
        except OSError:
            client.close()
            return
        if stream:
            self.clients[client] = deque()
            self.metrics.add("ntrip_clients_connected")
        else:
            client.close()

    def _handshake(self, now: float) -> None:
        for client, pending in list(self.pending.items()):
            if now - pending.accepted_at > HANDSHAKE_TIMEOUT_S:
                self.pending.pop(client, None)
                client.close()
                self.metrics.add("ntrip_handshake_timeouts")
                continue
            try:
                chunk = client.recv(MAX_REQUEST_BYTES)
            except BlockingIOError:
                continue
            except OSError:
                self.pending.pop(client, None)
                client.close()
                continue
            if not chunk:
                self.pending.pop(client, None)
                client.close()
                continue
            pending.data += chunk
            if len(pending.data) > MAX_REQUEST_BYTES:
                self._finish(
                    client,
                    b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n",
                    stream=False,
                )
                continue
            if b"\r\n\r\n" not in pending.data:
                continue
            self._respond(client, bytes(pending.data))

    def _respond(self, client: socket.socket, request: bytes) -> None:
        head = request.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        lines = head.split("\r\n")
        parts = lines[0].split()
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        version2 = headers.get("ntrip-version", "").lower() == "ntrip/2.0"
        if len(parts) < 2 or parts[0] != "GET":
            self._finish(client, b"HTTP/1.1 400 Bad Request\r\n\r\n", stream=False)
            return
        path = parts[1]
        if path in ("/", ""):
            table = self.sourcetable() + b"ENDSOURCETABLE\r\n"
            if version2:
                response = (
                    b"HTTP/1.1 200 OK\r\nNtrip-Version: Ntrip/2.0\r\n"
                    b"Content-Type: gnss/sourcetable\r\n"
                    + f"Content-Length: {len(table)}\r\nConnection: close\r\n\r\n".encode()
                    + table
                )
            else:
                response = (
                    b"SOURCETABLE 200 OK\r\nContent-Type: text/plain\r\n"
                    + f"Content-Length: {len(table)}\r\n\r\n".encode()
                    + table
                )
            self._finish(client, response, stream=False)
            self.metrics.add("ntrip_sourcetable_requests")
            return
        if path.lstrip("/") != self.mountpoint:
            self._finish(client, b"HTTP/1.1 404 Not Found\r\n\r\n", stream=False)
            return
        if not self.auth.check(headers.get("authorization")):
            self.metrics.add("ntrip_auth_failures")
            self._finish(
                client,
                b'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm="NTRIP"\r\n'
                b"Content-Length: 0\r\n\r\n",
                stream=False,
            )
            return
        if version2:
            response = (
                b"HTTP/1.1 200 OK\r\nNtrip-Version: Ntrip/2.0\r\n"
                b"Content-Type: gnss/data\r\nCache-Control: no-store\r\n\r\n"
            )
        else:
            response = b"ICY 200 OK\r\n\r\n"
        self._finish(client, response, stream=True)

    def close(self) -> None:
        for client in self.pending:
            client.close()
        self.pending.clear()
        super().close()
