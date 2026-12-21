"""Measure the CPU and memory of the unmodified mowgli-lora-base service loop.

Runs ``host.mowgli_lora.service._run_base`` (TCP RTCM ingress, real parser,
fragmenter, real ModemTransport and the metrics HTTP server) against an
emulated modem that completes each RADIO_SEND after its LoRa time on air.
The RTCM source runs in a separate process so only the service is counted.

Prints one JSON object. Every figure is from this host; scale it to another
CPU only with a stated calibration.
"""

from __future__ import annotations

import argparse
import json
import platform
import resource
import socket
import subprocess
import sys
import threading
import time

from host.mowgli_lora.config import ModemConfig, ServiceConfig
from host.mowgli_lora.metrics import Metrics, serve_metrics
from host.mowgli_lora.modem import ModemTransport
from host.mowgli_lora.service import _run_base
from tools.lora_usb.airtime import LoRaPhy
from tools.lora_usb.rf_budget import RTCM_SCENARIOS

from .emulated_modem import EmulatedModemSerial

_SCRAPER = """
import sys, time, urllib.request
port, hz = sys.argv[1], float(sys.argv[2])
while True:
    for path in ("/healthz", "/metrics"):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2).read()
        except OSError:
            pass
    time.sleep(1 / hz)
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_for_listener(port: int, timeout_s: float = 30.0) -> None:
    """Under a small CPU quota the source needs seconds just to start."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.2)
    raise SystemExit("RTCM source did not start")


def run(
    scenario: str, duration_s: float, bandwidth_hz: float, scrape_hz: float
) -> dict:
    port = _free_port()
    metrics_port = _free_port()
    source = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tools.base_bench.rtcm_source",
            "--scenario",
            scenario,
            "--tcp-listen",
            f"127.0.0.1:{port}",
        ],
        stderr=subprocess.DEVNULL,
    )
    _wait_for_listener(port)
    phy = LoRaPhy(spreading_factor=5, bandwidth_hz=bandwidth_hz)
    modems: list[EmulatedModemSerial] = []

    def serial_factory(*_args, **_kwargs):
        modem = EmulatedModemSerial(phy)
        modems.append(modem)
        return modem

    def transport_factory(device, metrics, baudrate, reconnect_seconds):
        return ModemTransport(
            device, metrics, baudrate, reconnect_seconds, serial_factory=serial_factory
        )

    config = ServiceConfig(
        role="base",
        modem=ModemConfig("/dev/serial/by-id/emulated"),
        metrics_port=metrics_port,
        rtcm_input={"type": "tcp", "host": "127.0.0.1", "port": port},
    )
    metrics = Metrics()
    server = serve_metrics(metrics, "127.0.0.1", metrics_port, role="base")
    stopped = [False]
    scraper = None
    if scrape_hz > 0:
        # A separate process, so the HTTP client is not counted as service CPU.
        scraper = subprocess.Popen(
            [sys.executable, "-c", _SCRAPER, str(metrics_port), str(scrape_hz)],
            stderr=subprocess.DEVNULL,
        )
    threading.Timer(duration_s, lambda: stopped.__setitem__(0, True)).start()
    before = resource.getrusage(resource.RUSAGE_SELF)
    started = time.monotonic()
    try:
        _run_base(config, metrics, stopped, transport_factory=transport_factory)
    finally:
        wall = time.monotonic() - started
        after = resource.getrusage(resource.RUSAGE_SELF)
        server.shutdown()
        if scraper:
            scraper.terminate()
        source.terminate()
        source.wait(timeout=5)
    cpu = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    values = metrics.snapshot()
    air = sum(modem.air_seconds for modem in modems)
    keys = (
        "rtcm_input_bytes",
        "rtcm_frames_ingested",
        "rtcm_fragments_usb_accepted",
        "rtcm_fragments_tx_completed",
        "rtcm_frames_dropped_stale",
        "rtcm_fragments_dropped_stale",
        "rtcm_frames_dropped_queue_full",
        "radio_send_timeouts",
        "rtcm_crc_failures",
    )
    return {
        "scenario": scenario,
        "bandwidth_hz": bandwidth_hz,
        "duration_s": round(wall, 2),
        "python": platform.python_version(),
        "machine": platform.machine(),
        "cpu_s": round(cpu, 3),
        "cpu_percent_of_one_core": round(100 * cpu / wall, 3),
        "max_rss_kib": after.ru_maxrss,
        "voluntary_ctx_switches": after.ru_nvcsw - before.ru_nvcsw,
        "emulated_airtime_fraction": round(air / wall, 3),
        "metrics_scrape_hz": scrape_hz,
        **{key: values.get(key, 0) for key in keys},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--scenario",
        default="msm4-4c",
        choices=[s.key for s in RTCM_SCENARIOS],
    )
    parser.add_argument("--duration", type=float, default=60.0)
    parser.add_argument("--bandwidth-hz", type=float, default=250_000)
    parser.add_argument(
        "--scrape-hz",
        type=float,
        default=0.5,
        help="poll /healthz and /metrics like the base app would (0 = off)",
    )
    args = parser.parse_args()
    print(
        json.dumps(
            run(args.scenario, args.duration, args.bandwidth_hz, args.scrape_hz),
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
