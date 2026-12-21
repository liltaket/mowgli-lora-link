import struct
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from .client import ModemClient
from .protocol import *

FIRMWARE = Path(__file__).resolve().parents[2] / "firmware/lora_radio/src/main.cpp"


class ProtocolTests(unittest.TestCase):
    def test_crc_golden(self):
        self.assertEqual(crc16(b"123456789"), 0x29B1)

    def test_cobs_zero_and_long(self):
        for value in (b"\0\x01\0", bytes(range(1, 256)) * 2):
            self.assertEqual(cobs_decode(cobs_encode(value)), value)

    def test_frame_roundtrip_and_negative_metrics(self):
        raw = encode_frame(RADIO_RX, 4, 8, b"x")
        self.assertEqual(decode_frame(raw[:-1]), (RADIO_RX, 4, 8, b"x"))
        self.assertEqual(
            decode_frame(
                encode_frame(ERROR, 1, 2, struct.pack(">HhB", 1, -12, 2))[:-1]
            )[3][2:4],
            b"\xff\xf4",
        )

    def test_corrupt_truncated_overlong_recovery(self):
        good = encode_frame(HELLO, 1, 1)
        decoder = StreamDecoder()
        frames = []
        frames += decoder.feed(b"bad\0" + good[:-2])
        frames += decoder.feed(b"\0" + b"x" * 500)
        frames += decoder.feed(b"x" * 40)
        frames += decoder.feed(b"\0" + good)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].msg_type, HELLO)

    def test_radio_and_mock_parser(self):
        packet = encode_radio(3, 4, b"a")
        self.assertEqual(decode_radio(packet), (3, 4, b"a"))
        self.assertEqual(parse_mock_app(make_mock_app(2, 9, b"ok")), (2, 9, b"ok"))
        with self.assertRaises(ProtocolError):
            parse_mock_app(b"MB\x01\x01\0\0\0\0\x02")

    def test_typed_payload_parsers(self):
        self.assertEqual(
            parse_info(b"123456" + struct.pack(">I I H B B I", 2, 3, 200, 1, 4, 5))[1],
            2,
        )
        self.assertEqual(parse_tx_result(struct.pack(">III", 1, 2, 3)), (1, 2, 3))
        rx = parse_radio_rx(struct.pack(">IIhhI", 1, 2, -5234, -125, 8) + b"x")
        self.assertEqual(rx[2:4], (-52.34, -1.25))
        self.assertEqual(rx[-1], b"x")
        status = parse_link_status(struct.pack(">IIB3xIIIIII", *range(1, 10)))
        self.assertEqual(status, (1, 2, 3, 4, 5, 6, 7, 8, 9))
        self.assertEqual(
            parse_diagnostics(struct.pack(">IIIIIIIIII", *range(10))),
            tuple(range(10)),
        )
        self.assertEqual(parse_error(struct.pack(">HhB", 2, -4, 3)), (2, -4, 3))

    def test_radio_config_golden_vector(self):
        # Mirrors firmware/lora_radio/src/main.cpp radioConfigPayload() for the
        # default `modem` build (profile 2, +4 dBm, 215 cdBi, no cable loss).
        golden = bytes.fromhex(
            "33 d8 db 90"  # 869_850_000 Hz
            "00 03 d0 90"  # 250_000 Hz
            "05 05"  # SF5, CR 4/5
            "00 0c"  # 12 preamble symbols
            "04 00"  # +4 dBm, reserved
            "00 d7"  # 215 cdBi
            "00 00"  # 0 cdB cable loss
            "01 90"  # 400 cdBm e.r.p.
        )
        config = parse_radio_config(golden)
        self.assertEqual(
            config,
            RadioConfig(869_850_000, 250_000, 5, 5, 12, 4, 215, 0, 400),
        )
        self.assertEqual(encode_radio_config(config), golden)
        self.assertEqual(len(golden), RADIO_CONFIG_SIZE)

    def test_radio_config_signed_fields_and_rejections(self):
        config = RadioConfig(869_850_000, 250_000, 6, 5, 12, -9, -150, 300, -1234)
        self.assertEqual(parse_radio_config(encode_radio_config(config)), config)
        with self.assertRaises(ProtocolError):
            parse_radio_config(b"\0" * 19)
        with self.assertRaises(ProtocolError):
            parse_radio_config(b"\0" * 21)
        bad = bytearray(encode_radio_config(config))
        bad[13] = 1  # reserved byte must be zero
        with self.assertRaises(ProtocolError):
            parse_radio_config(bytes(bad))

    def test_radio_config_request_and_capability_constants(self):
        self.assertEqual((GET_RADIO_CONFIG, RADIO_CONFIG), (0x05, 0x85))
        self.assertEqual(CAP_BENCH_PROFILE, 1 << 3)
        self.assertEqual(CAP_REGULATED_PROFILE, 1 << 4)
        self.assertEqual(CAP_RADIO_CONFIG, 1 << 5)
        raw = encode_frame(GET_RADIO_CONFIG, 7, 3)
        self.assertEqual(decode_frame(raw[:-1]), (GET_RADIO_CONFIG, 7, 3, b""))

    def test_airtime_golden_vector(self):
        # Mirrors firmware/lora_radio/src/main.cpp airtimeStatus() for the
        # `modem_band_o` build: 3600 s window, 10 s buckets, 360 s limit,
        # 324 s budget.
        golden = bytes.fromhex(
            "0e 10"  # window 3600 s
            "00 0a"  # bucket 10 s
            "00 05 7e 40"  # limit 360 000 ms
            "00 04 f1 a0"  # budget 324 000 ms
            "00 00 30 39"  # used 12 345 ms
            "00 04 c1 67"  # remaining 311 655 ms
            "00 00 00 00"  # warm-up over
            "00 00 00 07"  # 7 sends refused
            "00 00 00 01"  # 1 overrun
            "00 01 e2 40"  # 123 456 ms charged since boot
        )
        status = parse_airtime(golden)
        self.assertEqual(
            status,
            AirtimeStatus(
                3600, 10, 360_000, 324_000, 12_345, 311_655, 0, 7, 1, 123_456
            ),
        )
        self.assertEqual(encode_airtime(status), golden)
        self.assertEqual(len(golden), AIRTIME_SIZE)

    def test_airtime_ledger_golden_vector(self):
        # Mirrors firmware/lora_radio/src/main.cpp airtimeStatus(): the 36-byte
        # payload followed by the ledger extension.
        base = bytes.fromhex(
            "0e 10 00 0a 00 05 7e 40 00 04 f1 a0"
            "00 00 30 39 00 04 c1 67 00 00 00 00"
            "00 00 00 07 00 00 00 01 00 01 e2 40"
        )
        golden = base + bytes.fromhex(
            "01"  # restored from the ledger
            "00"  # reserved
            "27 10"  # reservation 10 000 ms
            "00 00 00 21"  # 33 records stored
            "00 00 00 02"  # 2 failed writes
        )
        self.assertEqual(len(golden), AIRTIME_LEDGER_SIZE)
        status = parse_airtime(golden)
        self.assertEqual(
            status,
            AirtimeStatus(
                3600,
                10,
                360_000,
                324_000,
                12_345,
                311_655,
                0,
                7,
                1,
                123_456,
                LEDGER_RESTORED,
                10_000,
                33,
                2,
            ),
        )
        self.assertEqual(encode_airtime(status), golden)
        # The 36-byte payload of firmware without the ledger still parses.
        short = parse_airtime(base)
        self.assertIsNone(short.ledger_state)
        self.assertIsNone(short.ledger_write_failures)
        self.assertEqual(encode_airtime(short), base)
        self.assertEqual((LEDGER_NONE, LEDGER_RESTORED, LEDGER_REJECTED), (0, 1, 2))

    def test_airtime_rejections(self):
        status = AirtimeStatus(3600, 10, 360_000, 324_000, 0, 0, 3_600_000, 0, 0, 0)
        raw = encode_airtime(status)
        self.assertEqual(parse_airtime(raw), status)
        for bad in (raw[:-1], raw + b"\0"):
            with self.assertRaises(ProtocolError):
                parse_airtime(bad)
        ledger = encode_airtime(
            AirtimeStatus(
                3600, 10, 360_000, 324_000, 0, 0, 0, 0, 0, 0, LEDGER_NONE, 10_000, 0, 0
            )
        )
        self.assertEqual(len(ledger), AIRTIME_LEDGER_SIZE)
        reserved = bytearray(ledger)
        reserved[AIRTIME_SIZE + 1] = 1
        for bad in (ledger[:-1], ledger + b"\0", bytes(reserved)):
            with self.assertRaises(ProtocolError):
                parse_airtime(bad)
        for broken in (
            AirtimeStatus(0, 10, 360_000, 324_000, 0, 0, 0, 0, 0, 0),
            AirtimeStatus(3600, 0, 360_000, 324_000, 0, 0, 0, 0, 0, 0),
            AirtimeStatus(3600, 10, 360_000, 360_001, 0, 0, 0, 0, 0, 0),
        ):
            with self.assertRaises(ProtocolError):
                parse_airtime(encode_airtime(broken))

    def test_band_o_profile_and_airtime_constants(self):
        self.assertEqual((GET_AIRTIME, AIRTIME), (0x06, 0x86))
        self.assertEqual(CAP_AIRTIME_GOVERNOR, 1 << 6)
        self.assertEqual(ERROR_CODE_AIRTIME_EXHAUSTED, 9)
        self.assertEqual(PROFILE_O_SF5_BW125, 4)
        self.assertEqual(PROFILE_NAMES[4], "O_SF5_BW125")
        self.assertEqual(DUTY_LIMITED_PROFILES, frozenset({4}))
        self.assertNotIn(4, BENCH_ALLOWED_PROFILES)
        with self.assertRaisesRegex(ProtocolError, "duty-cycle"):
            check_bench_profile("base", 4)
        with self.assertRaisesRegex(ProtocolError, "duty-cycle"):
            check_bench_profile("base", 4, allow_legacy=True)

    def test_2g4_profile_has_no_duty_limit(self):
        self.assertEqual(PROFILE_G_SF9_BW812, 5)
        self.assertEqual(PROFILE_NAMES[5], "G_SF9_BW812")
        self.assertNotIn(5, DUTY_LIMITED_PROFILES)
        check_bench_profile("base", 5)

    def test_firmware_declares_the_same_protocol_constants(self):
        source = FIRMWARE.read_text()
        for pattern in (
            r"GET_RADIO_CONFIG = 5,\s+GET_AIRTIME = 6,",
            r"RADIO_CONFIG = 0x85, AIRTIME = 0x86,",
            r"CAP_AIRTIME_GOVERNOR = 1u << 6;",
            r"RADIO_CONFIG_LEN = 20, AIRTIME_LEN = 48;",
            r"E_RADIO = 8, E_AIRTIME = 9;",
            r"MOWGLI_LORA_PROFILE_ID == 4\n// O_SF5_BW125",
            r"MOWGLI_LORA_PROFILE_ID == 5\n// G_SF9_BW812",
        ):
            self.assertRegex(source, pattern)
        self.assertEqual((AIRTIME_SIZE, AIRTIME_LEDGER_SIZE), (36, 48))

    def test_client_preserves_event_and_filters_sessions(self):
        class FakeSerial:
            def __init__(self, *a, **k):
                self.rx = bytearray()
                self.closed = False

            def write(self, data):
                if data == b"\0":
                    return
                typ, session, seq, _payload = decode_frame(data[:-1])
                if typ == RADIO_SEND:
                    self.rx.extend(
                        encode_frame(
                            RADIO_RX,
                            session,
                            0,
                            struct.pack(">IIhhI", 1, 2, -5000, -100, 3) + b"event",
                        )
                    )
                    self.rx.extend(
                        encode_frame(
                            RADIO_TX_RESULT, session, seq, struct.pack(">III", 1, 2, 3)
                        )
                    )
                    self.rx.extend(
                        encode_frame(
                            RADIO_TX_RESULT,
                            session + 1,
                            seq,
                            struct.pack(">III", 9, 9, 9),
                        )
                    )

            def read(self, n):
                out = bytes(self.rx)
                self.rx.clear()
                return out

            def close(self):
                self.closed = True

        fake = types.SimpleNamespace(Serial=FakeSerial)
        with patch.dict(sys.modules, {"serial": fake}):
            client = ModemClient("fake")
            result, _ = client.send(b"x")
            events = client.events()
        self.assertEqual(parse_tx_result(result.payload), (1, 2, 3))
        self.assertEqual(len(events), 1)
        self.assertEqual(client.counters["wrong_session"], 1)
        self.assertEqual(client.counters["radio_rx_events"], 1)
        self.assertEqual(client.counters["radio_rx_events_matched"], 0)

    def test_take_radio_event_preserves_unmatched_event(self):
        client = ModemClient.__new__(ModemClient)
        first = Frame(RADIO_RX, 1, 0, b"first")
        second = Frame(RADIO_RX, 1, 0, b"second")
        client.inbox = [first, second]
        client.counters = {}
        client.poll = lambda: client.inbox

        found = client.take_radio_event(lambda frame: frame.payload == b"second")

        self.assertEqual(found, second)
        self.assertEqual(client.inbox, [first])


if __name__ == "__main__":
    unittest.main()
