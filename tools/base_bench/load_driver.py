"""Drive a running base app with RTCM readers and HTTP pollers; sample its cost.

Opens ``--tcp-readers`` clients on the RTCM fan-out port (each counts bytes)
and ``--http-pollers`` clients that GET each ``--path`` every
``--poll-interval`` seconds, then samples the target process (``--pid``) or
container cgroup (``--container``) with tools.base_bench.procstat.
"""

from __future__ import annotations

import argparse
import http.client
import json
import socket
import threading
import time

from .procstat import cgroup_dir_for_container, cgroup_sample, measure, process_sample


def _reader(host: str, port: int, counter: list[int], stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            with socket.create_connection((host, port), timeout=2) as client:
                client.settimeout(1)
                while not stop.is_set():
                    try:
                        data = client.recv(65536)
                    except TimeoutError:
                        continue
                    if not data:
                        break
                    counter[0] += len(data)
        except OSError:
            time.sleep(0.5)


def _poller(
    host: str,
    port: int,
    paths: list[str],
    interval: float,
    headers: dict[str, str],
    stats: dict[str, int],
    stop: threading.Event,
) -> None:
    conn = None
    while not stop.is_set():
        started = time.monotonic()
        for path in paths:
            try:
                if conn is None:
                    conn = http.client.HTTPConnection(host, port, timeout=5)
                conn.request("GET", path, headers=headers)
                response = conn.getresponse()
                body = response.read()
                stats["requests"] += 1
                stats["bytes"] += len(body)
                if response.status >= 400:
                    stats["errors"] += 1
            except (OSError, http.client.HTTPException):
                stats["errors"] += 1
                conn = None
        stop.wait(max(0.0, interval - (time.monotonic() - started)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--pid", type=int)
    target.add_argument("--container")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--tcp-port", type=int, default=2101)
    parser.add_argument("--tcp-readers", type=int, default=1)
    parser.add_argument("--http-port", type=int, default=8080)
    parser.add_argument("--http-pollers", type=int, default=1)
    parser.add_argument("--path", action="append", default=[])
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--header", action="append", default=[], help="Name: value")
    parser.add_argument("--duration", type=float, default=30.0)
    parser.add_argument("--warmup", type=float, default=3.0)
    args = parser.parse_args()
    paths = args.path or ["/api/status"]
    headers = dict(item.split(": ", 1) for item in args.header)
    stop = threading.Event()
    counters = [[0] for _ in range(args.tcp_readers)]
    stats = {"requests": 0, "bytes": 0, "errors": 0}
    for counter in counters:
        threading.Thread(
            target=_reader,
            args=(args.host, args.tcp_port, counter, stop),
            daemon=True,
        ).start()
    for _ in range(args.http_pollers):
        threading.Thread(
            target=_poller,
            args=(
                args.host,
                args.http_port,
                paths,
                args.poll_interval,
                headers,
                stats,
                stop,
            ),
            daemon=True,
        ).start()
    time.sleep(args.warmup)
    for counter in counters:
        counter[0] = 0
    stats.update(requests=0, bytes=0, errors=0)
    if args.pid:
        result = measure(lambda: process_sample(args.pid), args.duration)
    else:
        directory = cgroup_dir_for_container(args.container)
        if directory is None:
            raise SystemExit("cgroup for container not found")
        result = measure(lambda: cgroup_sample(directory), args.duration)
    stop.set()
    result.update(
        tcp_readers=args.tcp_readers,
        tcp_bytes_per_s_per_reader=round(
            sum(c[0] for c in counters) / max(1, args.tcp_readers) / args.duration, 1
        ),
        http_pollers=args.http_pollers,
        http_requests=stats["requests"],
        http_errors=stats["errors"],
        http_bytes=stats["bytes"],
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
