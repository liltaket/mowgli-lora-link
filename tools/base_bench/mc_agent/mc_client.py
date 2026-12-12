"""Browser stand-in for the local Mowgli Connect benchmark.

Redeems a grant from the fake relay at the real agent (``POST
/_connect/session``), runs functional checks through the agent's generic
profile (session required, Origin rule on unsafe methods, HTML shim
injection, optional SSE and POST), then polls for ``--duration`` seconds.
Prints one JSON object.
"""

from __future__ import annotations

import argparse
import http.client
import json
import threading
import time
import urllib.request


def _grant(relay: str, timeout_s: float = 60.0) -> tuple[str, str]:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with urllib.request.urlopen(f"{relay}/test/grant", timeout=5) as response:
                body = json.load(response)
                return body["grant"], body["hostname"]
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


class Browser:
    def __init__(self, agent: str, hostname: str) -> None:
        host, _, port = agent.rpartition(":")
        self.host, self.port, self.hostname = host, int(port), hostname
        self.cookie = ""

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        origin: bool = True,
        cookie: bool = True,
        extra: dict[str, str] | None = None,
        read: bool = True,
    ):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        headers = {"Host": self.hostname, "Accept": "*/*"}
        if origin:
            headers["Origin"] = f"https://{self.hostname}"
        if cookie and self.cookie:
            headers["Cookie"] = self.cookie
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers.update(extra or {})
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        if not read:
            return conn, response
        data = response.read()
        conn.close()
        return response, data

    def login(self, grant: str) -> None:
        response, data = self.request(
            "POST", "/_connect/session", json.dumps({"grant": grant}).encode()
        )
        if response.status != 200 and response.status != 204:
            raise SystemExit(f"session failed: {response.status} {data[:200]!r}")
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and value.startswith("__Host-mc_session="):
                self.cookie = value.split(";", 1)[0]
        if not self.cookie:
            raise SystemExit("no session cookie")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--relay", default="http://relay:8080")
    parser.add_argument("--agent", default="agent:4007")
    parser.add_argument("--status-path", default="/api/status")
    parser.add_argument("--post-path", help="JSON POST to check, e.g. /api/x")
    parser.add_argument("--post-body", default="{}")
    parser.add_argument("--sse-path", help="text/event-stream path to check")
    parser.add_argument("--poll-path", action="append", default=[])
    parser.add_argument("--pollers", type=int, default=1)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--duration", type=float, default=60.0)
    args = parser.parse_args()

    grant, hostname = _grant(args.relay)
    browser = Browser(args.agent, hostname)
    checks: dict[str, object] = {}
    response, _ = browser.request("GET", args.status_path, cookie=False)
    checks["no_session_status"] = response.status
    browser.login(grant)
    response, data = browser.request("GET", args.status_path)
    checks["status_code"] = response.status
    checks["status_content_type"] = response.getheader("Content-Type")
    response, data = browser.request(
        "GET", "/", extra={"Accept": "text/html", "Sec-Fetch-Dest": "document"}
    )
    checks["index_code"] = response.status
    checks["index_shim_injected"] = b"/_connect/ws.js" in data
    checks["index_headers"] = {
        key: response.getheader(key)
        for key in (
            "Cache-Control",
            "X-Frame-Options",
            "Content-Security-Policy",
            "Strict-Transport-Security",
        )
    }
    if args.post_path:
        body = args.post_body.encode()
        response, data = browser.request("POST", args.post_path, body, origin=False)
        checks["post_without_origin"] = [response.status, data[:120].decode()]
        response, data = browser.request("POST", args.post_path, body)
        checks["post_with_origin"] = [response.status, data[:200].decode()]
    if args.sse_path:
        started = time.monotonic()
        conn, response = browser.request(
            "GET", args.sse_path, extra={"Accept": "text/event-stream"}, read=False
        )
        line = response.fp.readline()
        checks["sse"] = {
            "status": response.status,
            "content_type": response.getheader("Content-Type"),
            "first_line": line[:80].decode(errors="replace"),
            "first_event_s": round(time.monotonic() - started, 3),
        }
        conn.close()

    paths = args.poll_path or [args.status_path]
    stats = {"requests": 0, "errors": 0, "bytes": 0, "latency_s": 0.0}
    lock = threading.Lock()
    stop = time.monotonic() + args.duration

    def poll() -> None:
        while time.monotonic() < stop:
            started = time.monotonic()
            for path in paths:
                t0 = time.monotonic()
                try:
                    response, data = browser.request("GET", path)
                    ok = response.status < 400
                except OSError:
                    ok, data = False, b""
                with lock:
                    stats["requests"] += 1
                    stats["errors"] += 0 if ok else 1
                    stats["bytes"] += len(data)
                    stats["latency_s"] += time.monotonic() - t0
            time.sleep(max(0.0, args.interval - (time.monotonic() - started)))

    threads = [threading.Thread(target=poll) for _ in range(args.pollers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    stats["mean_latency_ms"] = round(
        1000 * stats.pop("latency_s") / max(1, stats["requests"]), 2
    )
    print(json.dumps({"checks": checks, "load": stats}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
