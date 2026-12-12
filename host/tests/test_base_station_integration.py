import base64
import json
import socket
import threading
import time
import unittest
import urllib.request

from host.mowgli_base.app import BaseStationApp
from host.mowgli_base.auth import hash_password
from host.mowgli_base.config import parse
from host.mowgli_base.status import encode_rtcm_1005, lla_to_ecef
from host.mowgli_base.stream import nmea_checksum
from host.mowgli_lora.rtcm import RtcmStreamParser
from tools.lora_usb.application import synthetic_rtcm


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def nmea(body: str) -> bytes:
    return f"${body}*{nmea_checksum(body.encode()):02X}\r\n".encode()


def epoch(index: int) -> tuple[bytes, list[bytes]]:
    frames = [synthetic_rtcm(t, n, seed=index * 10 + t % 7) for t, n in
              ((1074, 180), (1084, 140), (1094, 200), (1124, 220))]  # fmt: skip
    if index % 10 == 0:
        frames.insert(0, encode_rtcm_1005(1, *lla_to_ecef(59.0, 18.0, 30.0)))
    gga = nmea("GNGGA,120000.00,5900.0000,N,01800.0000,E,1,28,0.6,5.0,M,25.0,M,,")
    wire = (
        frames[0]
        + gga
        + b"".join(frames[1:])
        + nmea("GNRMC,120000.00,A,,,,,,,121226,,,A")
    )
    return wire, frames


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class FakeReceiverServer:
    """TCP server that plays receiver output to the first client."""

    def __init__(self) -> None:
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(1)
        self.port = self.socket.getsockname()[1]
        self.client = None
        self.received = b""
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        self.client, _ = self.socket.accept()
        self.client.settimeout(0.05)
        while True:
            try:
                data = self.client.recv(1024)
            except TimeoutError:
                continue
            except OSError:
                return
            if not data:
                return
            self.received += data

    def close(self) -> None:
        if self.client:
            self.client.close()
        self.socket.close()


class BaseStationIntegrationTest(unittest.TestCase):
    def make_app(self, extra=None, gnss=None):
        receiver = FakeReceiverServer()
        self.addCleanup(receiver.close)
        self.output_port, self.http_port = free_port(), free_port()
        data = {
            "gnss": gnss or {"source": {"type": "tcp", "host": "127.0.0.1", "port": receiver.port},
                             "reconnect_seconds": 0.2},
            "rtcm_output": {"bind": "127.0.0.1", "port": self.output_port},
            "http": {"local": {"bind": "127.0.0.1", "port": self.http_port}},
            "lora": {"url": f"http://127.0.0.1:{free_port()}", "timeout_seconds": 0.3},
            **(extra or {}),
        }  # fmt: skip
        app = BaseStationApp(parse(data))
        app.start()
        self.addCleanup(app.close)
        return app, receiver

    def test_tcp_output_carries_byte_identical_frames(self):
        app, receiver = self.make_app()
        self.assertTrue(wait_for(lambda: receiver.client is not None))
        reader = socket.create_connection(("127.0.0.1", self.output_port), timeout=2)
        self.addCleanup(reader.close)
        self.assertTrue(wait_for(lambda: len(app.tcp_output.clients) == 1))
        expected = []
        for index in range(12):
            wire, frames = epoch(index)
            expected += frames
            receiver.client.sendall(wire)
            time.sleep(0.01)
        size = sum(map(len, expected))
        received = b""
        while len(received) < size:
            received += reader.recv(65536)
        self.assertEqual(b"".join(expected), received)
        self.assertEqual(
            b"", receiver.received, "the service must never write to the receiver"
        )
        parser = RtcmStreamParser()
        self.assertEqual(len(expected), len(parser.feed(received)))

        url = f"http://127.0.0.1:{self.http_port}/api/v1/status"
        with urllib.request.urlopen(url, timeout=3) as response:
            status = json.loads(response.read())
        # Receiver side healthy; overall not, because no LoRa service answers.
        self.assertTrue(status["health"]["gnss_ok"])
        self.assertFalse(status["health"]["ok"])
        self.assertEqual("unreachable", status["health"]["lora_state"])
        self.assertEqual(1, status["rtcm"]["outputs"]["tcp"]["clients"])
        self.assertEqual("single", status["gnss"]["fix"]["quality_name"])
        self.assertAlmostEqual(
            59.0, status["gnss"]["base_position"]["latitude"], places=6
        )
        self.assertEqual("unreachable", status["lora"]["status"]["reason"])
        self.assertFalse(status["server"]["commands_enabled"])

    def test_reconnects_after_receiver_drop(self):
        app, receiver = self.make_app()
        # The fake receiver records its client on its own accept thread, which
        # may run after the service already reports the connection.
        self.assertTrue(
            wait_for(
                lambda: (
                    receiver.client is not None and app.source.snapshot()["connected"]
                )
            )
        )
        receiver.client.close()
        receiver.socket.close()
        self.assertTrue(wait_for(lambda: not app.source.snapshot()["connected"]))
        self.assertIsNotNone(app.source.snapshot()["last_error"])
        self.assertTrue(app.healthy_for_watchdog())

    def test_ntrip_caster(self):
        ntrip_port = free_port()
        encoded = hash_password("rover-password", iterations=60_000)
        app, receiver = self.make_app(
            {"ntrip": {"enabled": True, "bind": "127.0.0.1", "port": ntrip_port,
                       "mountpoint": "BASE", "username": "rover", "password_hash": encoded}}
        )  # fmt: skip
        self.assertTrue(wait_for(lambda: receiver.client is not None))

        def ntrip(request: bytes) -> socket.socket:
            client = socket.create_connection(("127.0.0.1", ntrip_port), timeout=2)
            client.sendall(request)
            return client

        table = ntrip(b"GET / HTTP/1.0\r\nUser-Agent: NTRIP test\r\n\r\n")
        self.assertIn(b"STR;BASE;", table.recv(4096))
        table.close()
        denied = ntrip(b"GET /BASE HTTP/1.0\r\n\r\n")
        self.assertTrue(denied.recv(4096).startswith(b"HTTP/1.1 401"))
        denied.close()
        # Non-ASCII credentials used to raise on the receiver thread and drop
        # the receiver connection.
        malformed = ntrip(
            b"GET /BASE HTTP/1.0\r\nAuthorization: Basic \xe9\xe9\r\n\r\n"
        )
        self.assertTrue(malformed.recv(4096).startswith(b"HTTP/1.1 401"))
        malformed.close()
        token = base64.b64encode(b"rover:rover-password")
        rover = ntrip(
            b"GET /BASE HTTP/1.0\r\nAuthorization: Basic " + token + b"\r\n\r\n"
        )
        self.addCleanup(rover.close)
        self.assertEqual(b"ICY 200 OK\r\n\r\n", rover.recv(14))
        self.assertTrue(wait_for(lambda: len(app.ntrip.clients) == 1))
        wire, frames = epoch(1)
        receiver.client.sendall(wire)
        data = b""
        while len(data) < sum(map(len, frames)):
            data += rover.recv(65536)
        self.assertEqual(b"".join(frames), data)
        self.assertEqual(1, app.source.snapshot()["connects"])
        self.assertTrue(app.healthy_for_watchdog())


class SerialSourceTest(unittest.TestCase):
    def test_serial_source_is_opened_exclusively_and_never_written(self):
        opened = []
        wire, frames = epoch(1)

        class FakeSerial:
            def __init__(self, device, **kwargs):
                opened.append((device, kwargs))
                self.data = wire
                self.in_waiting = len(wire)

            def read(self, size):
                chunk, self.data = self.data[:size], self.data[size:]
                self.in_waiting = len(self.data)
                if not chunk:
                    time.sleep(0.01)
                return chunk

            def write(self, _data):
                raise AssertionError("the service must never write to the receiver")

            def close(self):
                pass

        config = parse(
            {
                "gnss": {
                    "source": {
                        "type": "serial",
                        "device": "/dev/ttyFAKE",
                        "baudrate": 460800,
                    }
                },
                "rtcm_output": {"bind": "127.0.0.1", "port": free_port()},
                "http": {"local": {"bind": "127.0.0.1", "port": free_port()}},
                "lora": {"url": f"http://127.0.0.1:{free_port()}"},
            }
        )
        app = BaseStationApp(config, serial_factory=FakeSerial)
        app.start()
        self.addCleanup(app.close)
        self.assertTrue(wait_for(lambda: app.status.rtcm()["frames"] == len(frames)))
        device, kwargs = opened[0]
        self.assertEqual("/dev/ttyFAKE", device)
        self.assertTrue(kwargs["exclusive"])
        self.assertEqual(460800, kwargs["baudrate"])


class DispatchGuardTest(unittest.TestCase):
    def test_status_failure_does_not_stop_forwarding(self):
        from host.mowgli_base.config import GnssSourceConfig
        from host.mowgli_base.gnss_source import GnssSource
        from host.mowgli_lora.metrics import Metrics
        from host.mowgli_lora.rtcm import RtcmFrame

        class BrokenStatus:
            def on_rtcm(self, frame):
                raise ZeroDivisionError("decoder bug")

        class Sink:
            def __init__(self):
                self.raw = []

            def publish(self, raw, now=None):
                self.raw.append(raw)
                return 1

            def flush(self, now=None):
                pass

            def close(self):
                pass

        sink, metrics = Sink(), Metrics()
        source = GnssSource(
            GnssSourceConfig("tcp", host="127.0.0.1", port=1),
            BrokenStatus(),
            [sink],
            metrics,
        )
        frames = [
            RtcmFrame(synthetic_rtcm(1074, 60, seed=i), 1074, float(i))
            for i in range(3)
        ]
        with self.assertLogs("host.mowgli_base.gnss_source", "ERROR"):
            source._dispatch(frames)
        self.assertEqual([frame.raw for frame in frames], sink.raw)
        self.assertEqual(3, metrics.snapshot()["status_update_errors"])


if __name__ == "__main__":
    unittest.main()
