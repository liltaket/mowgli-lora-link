import json
import os
import pty
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from host.mowgli_base import detect
from host.mowgli_base.detect import ListenResult, PortInfo
from host.tests.rtcm_builders import msm_frame, plain_frame


def nmea(body: str) -> bytes:
    checksum = 0
    for byte in body.encode("ascii"):
        checksum ^= byte
    return f"${body}*{checksum:02X}\r\n".encode("ascii")


def ubx(cls: int, msg_id: int, payload: bytes) -> bytes:
    body = bytes((cls, msg_id, len(payload) & 0xFF, len(payload) >> 8)) + payload
    ck_a = ck_b = 0
    for byte in body:
        ck_a = (ck_a + byte) & 0xFF
        ck_b = (ck_b + ck_a) & 0xFF
    return b"\xb5\x62" + body + bytes((ck_a, ck_b))


RTCM = msm_frame(1074) + msm_frame(1094) + plain_frame(1005, 25)


class ClassifyTest(unittest.TestCase):
    def test_known_identities(self):
        self.assertEqual("modem", detect.classify(0x303A, 0x1001)[0])
        self.assertEqual("gnss", detect.classify(0x1546, 0x01A9)[0])
        self.assertEqual("gnss", detect.classify(0x1546, 0x1234)[0])
        self.assertEqual("bridge", detect.classify(0x1A86, 0x7523)[0])
        self.assertEqual("unknown", detect.classify(0xABCD, 0x0001)[0])
        self.assertEqual("unknown", detect.classify(None, None)[0])


class DiscoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def port(self, name: str) -> str:
        path = self.root / name
        path.touch()
        return str(path)

    def test_stable_names_identities_and_legacy_ports(self):
        modem = self.port("ttyACM0")
        bridge = self.port("ttyUSB0")
        legacy = self.port("ttyS5")
        uart = self.port("ttyAMA0")
        serial0 = self.root / "serial0"
        serial0.symlink_to(uart)
        items = [
            SimpleNamespace(device=modem, vid=0x303A, pid=0x1001, product="x"),
            SimpleNamespace(device=bridge, vid=0x1A86, pid=0x7523),
            SimpleNamespace(device=legacy, vid=None, pid=None),
            SimpleNamespace(device=uart, vid=None, pid=None),
        ]
        links = {modem: "/dev/serial/by-id/usb-Espressif-if00"}
        ports = detect.discover(lambda: items, links, pi_uarts=(str(serial0),))
        by_device = {p.device: p for p in ports}
        self.assertNotIn(legacy, by_device)
        self.assertEqual(
            "/dev/serial/by-id/usb-Espressif-if00", by_device[modem].stable_path
        )
        self.assertEqual("modem", by_device[modem].role)
        self.assertTrue(by_device[modem].usb_cdc)
        self.assertEqual("bridge", by_device[bridge].role)
        self.assertFalse(by_device[bridge].usb_cdc)
        self.assertEqual(str(serial0), by_device[uart].stable_path)
        self.assertEqual("Raspberry Pi GPIO UART", by_device[uart].description)

    def test_pi_uart_listed_even_when_pyserial_misses_it(self):
        uart = self.port("ttyAMA0")
        serial0 = self.root / "serial0"
        serial0.symlink_to(uart)
        ports = detect.discover(list, {}, pi_uarts=(str(serial0),))
        self.assertEqual([str(serial0)], [p.stable_path for p in ports])

    def test_by_id_links_resolve(self):
        target = self.port("ttyACM3")
        links_dir = self.root / "by-id"
        links_dir.mkdir()
        (links_dir / "usb-Thing-if00").symlink_to(target)
        self.assertEqual(
            {os.path.realpath(target): str(links_dir / "usb-Thing-if00")},
            detect.by_id_links(links_dir),
        )
        self.assertEqual({}, detect.by_id_links(self.root / "missing"))


class RecogniseTest(unittest.TestCase):
    def test_rtcm_nmea_and_ubx(self):
        data = (
            b"\x00garbage"
            + RTCM
            + nmea("GNGGA,123519,4807.038,N,01131.000,E,4,08,0.9,545.4,M,,M,,")
            + ubx(0x01, 0x07, bytes(92))
        )
        result = detect.recognise(data, 115200)
        self.assertEqual("gnss", result.status)
        self.assertEqual({1005: 1, 1074: 1, 1094: 1}, result.rtcm_types)
        self.assertEqual({"GNGGA": 1}, result.nmea_sentences)
        self.assertEqual(1, result.ubx_frames)
        self.assertEqual(115200, result.baudrate)

    def test_corrupt_checksums_are_not_recognised(self):
        bad_nmea = nmea("GNGGA,1")[:-4] + b"00\r\n"
        bad_ubx = ubx(0x01, 0x07, bytes(4))[:-1] + b"\x00"
        bad_rtcm = RTCM[:-1] + bytes([RTCM[-1] ^ 1])
        result = detect.recognise(bad_nmea + bad_ubx + bad_rtcm[-40:], 9600)
        self.assertEqual("unrecognised", result.status)
        self.assertEqual("silent", detect.recognise(b"", 9600).status)


class FakePort:
    def __init__(self, data: bytes):
        self.data = data
        self.writes = 0

    def read(self, size: int) -> bytes:
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk

    def write(self, data):  # pragma: no cover - must never be called
        self.writes += 1
        raise AssertionError("detect must never write")

    def close(self):
        pass


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 0.5
        return self.now


class ListenTest(unittest.TestCase):
    def test_modem_is_never_opened(self):
        def opener(device, baudrate):
            raise AssertionError("modem opened")

        port = PortInfo("/dev/ttyACM0", "/dev/ttyACM0", role="modem")
        self.assertEqual("skipped", detect.listen(port, 1.0, opener).status)

    def test_bridge_tries_rates_until_gnss_is_seen(self):
        opened = []

        def opener(device, baudrate):
            opened.append(baudrate)
            return FakePort(RTCM if baudrate == 460800 else b"\xff\x13\x88" * 40)

        port = PortInfo("/dev/ttyUSB0", "/dev/ttyUSB0", role="bridge")
        result = detect.listen(port, 1.0, opener, clock=FakeClock())
        self.assertEqual("gnss", result.status)
        self.assertEqual(460800, result.baudrate)
        self.assertEqual([115200, 460800], opened)

    def test_usb_cdc_gets_one_pass_without_a_rate(self):
        opened = []

        def opener(device, baudrate):
            opened.append(baudrate)
            return FakePort(b"")

        port = PortInfo("/dev/ttyACM1", "/dev/ttyACM1", role="gnss", usb_cdc=True)
        result = detect.listen(port, 1.0, opener, clock=FakeClock())
        self.assertEqual("silent", result.status)
        self.assertEqual([115200], opened)

    def test_busy_port_is_reported_not_forced(self):
        def opener(device, baudrate):
            raise OSError("[Errno 11] Could not exclusively lock port: Resource busy")

        port = PortInfo("/dev/ttyUSB0", "/dev/ttyUSB0", role="bridge")
        self.assertEqual("busy", detect.listen(port, 1.0, opener).status)

    def test_listens_on_a_real_pseudo_terminal(self):
        master, slave = pty.openpty()
        try:
            device = os.ttyname(slave)
            stop = threading.Event()

            def feed():
                while not stop.is_set():
                    os.write(master, RTCM)
                    time.sleep(0.05)

            writer = threading.Thread(target=feed, daemon=True)
            writer.start()
            port = PortInfo(device, device, role="unknown", usb_cdc=True)
            try:
                result = detect.listen(port, 0.4)
            finally:
                stop.set()
                writer.join(timeout=2)
            self.assertEqual("gnss", result.status, result)
            self.assertIn(1074, result.rtcm_types)
        finally:
            os.close(master)
            os.close(slave)


class ReportTest(unittest.TestCase):
    def ports(self):
        return [
            PortInfo(
                "/dev/ttyACM0",
                "/dev/serial/by-id/usb-Espressif-if00",
                vid=0x303A,
                pid=0x1001,
                role="modem",
                description="modem",
            ),
            PortInfo(
                "/dev/ttyUSB0",
                "/dev/serial/by-id/usb-1a86-if00",
                vid=0x1A86,
                pid=0x7523,
                role="bridge",
                description="bridge",
            ),
        ]

    def test_suggests_both_devices(self):
        results = {
            "/dev/ttyACM0": ListenResult("skipped", detail="never opened"),
            "/dev/ttyUSB0": ListenResult(
                "gnss", baudrate=115200, rtcm_types={1005: 1, 1074: 2}
            ),
        }
        text = detect.report(self.ports(), results)
        self.assertIn("gnss.source.device: /dev/serial/by-id/usb-1a86-if00", text)
        self.assertIn("gnss.source.baudrate: 115200", text)
        self.assertIn("modem.device: /dev/serial/by-id/usb-Espressif-if00", text)
        self.assertIn("RTCM3 1005,1074", text)
        data = json.loads(detect.report(self.ports(), results, as_json=True))
        self.assertEqual(2, len(data["ports"]))
        self.assertEqual("gnss", data["ports"][1]["listen"]["status"])

    def test_listing_only_and_empty(self):
        text = detect.run_detect(0, ports=self.ports())
        self.assertIn("modem.device", text)
        self.assertNotIn("gnss.source.device", text)
        self.assertIn("No serial ports found", detect.run_detect(0, ports=[]))


if __name__ == "__main__":
    unittest.main()
