"""Local stand-in for the Mowgli Connect relay, for benchmarks only.

Implements just enough of docs/protocol.md (Mowgli Connect) for one agent:
``GET /v1/robots/self`` answers "claimed" for whichever robot asks, with a
fixed hostname, one owner and this relay's Ed25519 key, and ``GET
/test/grant`` mints a 60 s owner grant for that robot. It does not verify
robot assertions, provision a tunnel or talk to Cloudflare: no tunnel token is
returned, so the agent never starts cloudflared.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .ed25519_ref import public_key, sign

ORIGIN = os.environ.get("RELAY_ORIGIN", "http://relay:8080").rstrip("/")
HOSTNAME = os.environ.get("ROBOT_HOSTNAME", "base.test")
OWNER = "gh:1"
KID = "bench1"
# Deterministic per process start; this key protects nothing.
SECRET = hashlib.sha256(b"mowgli-lora-link base_bench fake relay").digest()
PUBLIC = public_key(SECRET)
robot_ids: list[str] = []


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def jws(typ: str, claims: dict) -> str:
    header = {"alg": "EdDSA", "typ": typ, "kid": KID}
    signing_input = (
        b64(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + b64(json.dumps(claims, separators=(",", ":")).encode())
    )
    return signing_input + "." + b64(sign(SECRET, signing_input.encode()))


class Handler(BaseHTTPRequestHandler):
    def _json(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _robot_id(self) -> str | None:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("MC-Robot "):
            return None
        try:
            claims = json.loads(unb64(auth.split()[1].split(".")[1]))
        except (ValueError, IndexError):
            return None
        robot = claims.get("iss")
        return robot if isinstance(robot, str) else None

    def do_GET(self) -> None:
        if self.path == "/v1/robots/self":
            robot = self._robot_id()
            if robot is None:
                self._json(401, {"error": "unauthenticated"})
                return
            if robot not in robot_ids:
                robot_ids.append(robot)
            self._json(
                200,
                {
                    "robotId": robot,
                    "status": "claimed",
                    "hostname": HOSTNAME,
                    "tunnelToken": None,
                    "relayKeys": [{"kid": KID, "publicKey": b64(PUBLIC)}],
                    "sessionEpoch": 1,
                    "members": [{"userId": OWNER, "role": "owner"}],
                },
            )
        elif self.path == "/test/grant":
            if not robot_ids:
                self._json(503, {"error": "no_robot_yet"})
                return
            now = int(time.time())
            grant = jws(
                "mc-grant+jwt",
                {
                    "iss": ORIGIN,
                    "aud": f"mc-robot:{robot_ids[-1]}",
                    "sub": OWNER,
                    "name": "bench",
                    "role": "owner",
                    "epoch": 1,
                    "iat": now,
                    "exp": now + 60,
                    "jti": b64(secrets.token_bytes(18)),
                },
            )
            self._json(200, {"grant": grant, "hostname": HOSTNAME})
        else:
            self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.path == "/v1/robots/register":
            self._json(409, {"error": "already_claimed"})
        else:
            self._json(404, {"error": "not_found"})

    def log_message(self, *_args) -> None:
        return


def main() -> int:
    port = int(os.environ.get("RELAY_PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
