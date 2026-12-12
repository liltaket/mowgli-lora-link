"""Minimal stand-in for the planned base-station app, for Phase 1 sizing only.

Same building blocks the real app is planned to use: a TCP client to the GNSS
source, the repository's incremental RTCM3 parser, the existing bounded
``TcpRtcmOutput`` fan-out on a local port, and a stdlib ThreadingHTTPServer
answering a small JSON status document and a static page. No receiver
configuration, NMEA parsing or LoRa client.
"""

from __future__ import annotations

import argparse
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from host.mowgli_lora.rtcm import RtcmStreamParser
from host.mowgli_lora.service import TcpRtcmOutput

PAGE = ("<!doctype html><title>base</title>" + "<p>status</p>" * 400).encode()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", default="127.0.0.1:2102")
    parser.add_argument("--fanout-port", type=int, default=2101)
    parser.add_argument("--http-bind", default="127.0.0.1")
    parser.add_argument("--http-port", type=int, default=8080)
    args = parser.parse_args()
    host, _, port = args.source.rpartition(":")
    output = TcpRtcmOutput("127.0.0.1", args.fanout_port)
    rtcm = RtcmStreamParser()
    lock = threading.Lock()
    state = {"frames": 0, "bytes": 0, "last_frame_at": None, "types": {}}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path == "/api/status":
                with lock:
                    snapshot = dict(state)
                    snapshot["types"] = dict(state["types"])
                last = snapshot.pop("last_frame_at")
                snapshot["age_s"] = None if last is None else time.monotonic() - last
                body = json.dumps(snapshot).encode()
                kind = "application/json"
            elif self.path == "/":
                body, kind = PAGE, "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    http = ThreadingHTTPServer((args.http_bind, args.http_port), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    while True:
        try:
            source = socket.create_connection((host, int(port)), timeout=2)
        except OSError:
            time.sleep(1)
            continue
        source.settimeout(0.2)
        rtcm.reset()
        with source:
            while True:
                try:
                    chunk = source.recv(4096)
                except TimeoutError:
                    output.flush()
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                now = time.monotonic()
                for frame in rtcm.feed(chunk, now):
                    output.publish(frame.raw, now)
                    with lock:
                        state["frames"] += 1
                        state["bytes"] += len(frame.raw)
                        state["last_frame_at"] = now
                        key = str(frame.message_type)
                        state["types"][key] = state["types"].get(key, 0) + 1


if __name__ == "__main__":
    raise SystemExit(main())
