import io
import struct
import unittest
from contextlib import redirect_stderr, redirect_stdout

from host.mowgli_base import receiver_config as rc
from host.mowgli_base.app import main
from host.mowgli_base.stream import (
    GnssStreamSplitter,
    UbxMessage,
    nmea_checksum,
    ubx_frame,
)

FORBIDDEN = ("RTCM1019", "RTCM1020", "RTCM1042", "RTCM1044", "RTCM1045", "RTCM1046")


def parse_valset(frame: bytes) -> tuple[int, dict[int, bytes]]:
    (message,) = GnssStreamSplitter().feed(frame, 0.0)
    assert isinstance(message, UbxMessage)
    assert (message.msg_class, message.msg_id) == (0x06, 0x8A)
    payload = message.payload
    layers, values, offset = payload[1], {}, 4
    while offset < len(payload):
        key = struct.unpack_from("<I", payload, offset)[0]
        size = rc._value_size(key)
        values[key] = payload[offset + 4 : offset + 4 + size]
        offset += 4 + size
    return layers, values


class PositionTest(unittest.TestCase):
    def test_exactly_one_position_source(self):
        with self.assertRaises(ValueError):
            rc.position_from_args()
        with self.assertRaises(ValueError):
            rc.position_from_args(survey_seconds=300, ecef=(1.0, 2.0, 3.0))
        with self.assertRaises(ValueError):
            rc.position_from_args(ecef=(1.0, 2.0, 3.0))  # not near the surface
        fixed = rc.position_from_args(lla=(59.0, 18.0, 30.0))
        self.assertEqual("fixed", fixed.mode)

    def test_high_precision_split(self):
        for metres in (3100773.27345, -1234567.89019, 0.00009, -0.0001):
            cm, hp = rc.split_high_precision(metres)
            self.assertLessEqual(abs(hp), 99)
            self.assertAlmostEqual(metres, cm / 100 + hp / 10000, places=4)


class UnicoreTest(unittest.TestCase):
    def test_survey_in_plan(self):
        plan = rc.unicore_plan(rc.position_from_args(survey_seconds=600), port="COM2")
        commands = plan.text_commands
        self.assertEqual("MODE BASE TIME 600", commands[0])
        self.assertIn("RTCM1005 COM2 10", commands)
        for message in (1074, 1084, 1094, 1124):
            self.assertIn(f"RTCM{message} COM2 1", commands)
        self.assertIn("RTCM1230 COM2 10", commands)
        for message in FORBIDDEN + ("RTCM1104", "RTCM1117", "RTCM1077"):
            self.assertIn(f"UNLOG COM2 {message}", commands)
            self.assertNotIn(f"{message} COM2 1", commands)
        self.assertNotIn("SAVECONFIG", commands)
        self.assertFalse(any(c.startswith("RTCM1033") for c in commands))

    def test_survey_in_is_limited_to_the_unicore_maximum(self):
        rc.unicore_plan(rc.position_from_args(survey_seconds=3600))
        with self.assertRaisesRegex(ValueError, "3600"):
            rc.unicore_plan(rc.position_from_args(survey_seconds=3601))
        rc.ublox_plan(rc.position_from_args(survey_seconds=7200))  # u-blox: U4 seconds

    def test_fixed_saved_without_port(self):
        plan = rc.unicore_plan(
            rc.position_from_args(ecef=(3100773.2734, 1011608.396, 5462777.7685)),
            with_1033=True,
            with_1230=False,
            save=True,
        )
        self.assertEqual(
            "MODE BASE 3100773.2734 1011608.3960 5462777.7685", plan.text_commands[0]
        )
        self.assertIn("RTCM1033 10", plan.text_commands)
        self.assertFalse(
            any(
                "RTCM1230" in c and not c.startswith("UNLOG")
                for c in plan.text_commands
            )
        )
        self.assertEqual("SAVECONFIG", plan.text_commands[-1])


class UbloxTest(unittest.TestCase):
    def test_survey_in_valset(self):
        plan = rc.ublox_plan(
            rc.position_from_args(survey_seconds=300, survey_accuracy_m=2.0)
        )
        self.assertEqual(1, len(plan.ubx_frames))  # one atomic VALSET
        layers, tmode = parse_valset(plan.ubx_frames[0])
        self.assertEqual(rc.LAYER_RAM, layers)
        self.assertEqual(b"\x01", tmode[0x20030001])
        self.assertEqual(300, int.from_bytes(tmode[0x40030010], "little"))
        self.assertEqual(20000, int.from_bytes(tmode[0x40030011], "little"))
        out = tmode
        self.assertEqual(b"\x01", out[0x10780001])  # CFG-USBOUTPROT-UBX
        self.assertEqual(b"\x01", out[0x10780004])  # CFG-USBOUTPROT-RTCM3X
        self.assertNotIn(0x10780002, out)  # NMEA output left alone
        self.assertEqual(b"\x0a", out[0x209102C0])  # 1005 on USB every 10 epochs
        for key in (0x20910361, 0x20910366, 0x2091036B, 0x20910370):  # MSM4 on USB
            self.assertEqual(b"\x01", out[key])
        for key in (0x209102CF, 0x209102D4, 0x2091031B, 0x209102D9):  # MSM7 off
            self.assertEqual(b"\x00", out[key])
        self.assertEqual(b"\x0a", out[0x20910306])  # 1230
        self.assertEqual(b"\x01", out[0x2091008B])  # NAV-SVIN

    def test_fixed_ecef_signed_high_precision(self):
        plan = rc.ublox_plan(
            rc.position_from_args(ecef=(3100773.27345, -1011608.39619, 5462777.7685)),
            port="UART2",
            save=True,
        )
        layers, tmode = parse_valset(plan.ubx_frames[0])
        self.assertEqual(rc.LAYER_RAM | rc.LAYER_BBR | rc.LAYER_FLASH, layers)
        self.assertEqual(b"\x02", tmode[0x20030001])
        y_cm = int.from_bytes(tmode[0x40030004], "little", signed=True)
        y_hp = int.from_bytes(tmode[0x20030007], "little", signed=True)
        self.assertEqual(-101160839, y_cm)
        self.assertEqual(-62, y_hp)
        out = tmode
        self.assertIn(0x209102BF, out)  # 1005 on UART2
        # NAV-SVIN on UART2 needs UBX output there, which is off by default.
        self.assertEqual(b"\x01", out[0x2091008A])
        self.assertEqual(b"\x01", out[0x10760001])  # CFG-UART2OUTPROT-UBX
        self.assertEqual(b"\x01", out[0x10760004])  # CFG-UART2OUTPROT-RTCM3X

    def test_rejects_bad_port(self):
        with self.assertRaises(ValueError):
            rc.ublox_plan(rc.position_from_args(survey_seconds=300), port="COM1")


class FakePort:
    def __init__(self, replies):
        self.replies, self.written, self.pending = replies, [], b""

    def write(self, data):
        self.written.append(data)
        self.pending += self.replies(data)

    def read(self, size):
        data, self.pending = self.pending[:size], self.pending[size:]
        return data


class ApplyTest(unittest.TestCase):
    def clock(self):
        self.now += 0.05
        return self.now

    def setUp(self):
        self.now = 0.0

    def test_ublox_ack_and_nak(self):
        def replies(frame):
            ack = 0x01 if len(self_frames) == 0 else 0x00
            self_frames.append(frame)
            return ubx_frame(0x05, ack, frame[2:4])

        self_frames = []
        plan = rc.ublox_plan(rc.position_from_args(survey_seconds=300))
        plan.ubx_frames.append(plan.ubx_frames[0])  # pretend a second step
        result = rc.apply(plan, FakePort(replies), clock=self.clock)
        self.assertEqual((2, 1, 1), (result.sent, result.acknowledged, result.rejected))
        self.assertFalse(result.ok)

    def test_ublox_stops_after_a_nak(self):
        def replies(frame):
            return ubx_frame(0x05, 0x00, frame[2:4])  # NAK

        plan = rc.ublox_plan(rc.position_from_args(survey_seconds=300), save=True)
        plan.ubx_frames.append(plan.ubx_frames[0])
        port = FakePort(replies)
        result = rc.apply(plan, port, clock=self.clock)
        self.assertEqual(1, len(port.written))
        self.assertEqual(["UBX frame 2"], result.skipped)
        self.assertFalse(result.ok)

    def test_unicore_never_saves_after_a_failure(self):
        def replies(data):
            command = data.decode().strip()
            verdict = "PARSING FAILED" if command.startswith("RTCM1230") else "OK"
            body = f"command,{command},response: {verdict}"
            return f"${body}*{nmea_checksum(body.encode()):02X}\r\n".encode()

        plan = rc.unicore_plan(rc.position_from_args(survey_seconds=300), save=True)
        self.assertEqual("SAVECONFIG", plan.text_commands[-1])
        port = FakePort(replies)
        result = rc.apply(plan, port, clock=self.clock)
        self.assertNotIn(b"SAVECONFIG\r\n", port.written)
        self.assertEqual(["SAVECONFIG"], result.skipped)
        self.assertEqual(1, result.rejected)
        self.assertFalse(result.ok)

    def test_unicore_responses(self):
        def replies(data):
            command = data.decode().strip()
            body = f"command,{command},response: OK"
            return f"${body}*{nmea_checksum(body.encode()):02X}\r\n".encode()

        plan = rc.unicore_plan(rc.position_from_args(survey_seconds=300))
        port = FakePort(replies)
        result = rc.apply(plan, port, clock=self.clock)
        self.assertTrue(result.ok)
        self.assertEqual(len(plan.text_commands), len(port.written))

    def test_cli_apply_refuses_without_yes(self):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = main(
                ["receiver", "apply", "--receiver", "um98x", "--survey-in", "300",
                 "--device", "/dev/does-not-exist"]
            )  # fmt: skip
        self.assertEqual(2, code)
        self.assertIn("refusing", err.getvalue())

    def test_cli_generate_prints_hex_frames(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = main(
                ["receiver", "generate", "--receiver", "zed-f9p", "--survey-in", "300"]
            )
        self.assertEqual(0, code)
        lines = out.getvalue().split("\n")
        self.assertTrue(lines[0].startswith("b5 62 06 8a"))


if __name__ == "__main__":
    unittest.main()
