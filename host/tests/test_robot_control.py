import os
import socket
import stat
import tempfile
import unittest
from collections import deque
from pathlib import Path

from host.mowgli_lora.commands import FakeExecutor
from host.mowgli_lora.control_ipc import LocalControlClient, LocalControlServer
from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.robot_control import (
    RobotControl,
    UplinkWindow,
    msm_multiple_message_bit,
)
from host.mowgli_lora.uplink_sim import _with_multiple_message_bit
from host.tests.secure_support import Clock
from host.tests.test_service_integration import SimulatedRadio, SimulatedTransport
from tools.lora_usb import application
from tools.lora_usb.profiles import (
    BAND_2G4_PROFILE_ID,
    DEFAULT_LINK_TIMING,
    PROFILE_PHY,
    link_timing_for,
)

LAST_MSM = _with_multiple_message_bit(application.synthetic_rtcm(1097, 120, 1), 0)


class MultipleMessageBitTest(unittest.TestCase):
    def test_reads_df393_from_msm_frames_only(self):
        for message_type in (1074, 1077, 1087, 1097, 1127, 1137, 1071):
            raw = application.synthetic_rtcm(message_type, 120, 3)
            for bit in (0, 1):
                with self.subTest(message_type=message_type, bit=bit):
                    frame = _with_multiple_message_bit(raw, bit)
                    self.assertEqual(bit, msm_multiple_message_bit(frame))
        for message_type in (1005, 1033, 1230, 1070, 1078, 1138):
            raw = application.synthetic_rtcm(message_type, 40, 1)
            self.assertIsNone(msm_multiple_message_bit(raw))

    def test_rejects_malformed_frames(self):
        raw = _with_multiple_message_bit(application.synthetic_rtcm(1077, 120, 3), 0)
        for bad in (b"", raw[:12], raw[:-1], b"\x00" + raw[1:], raw + b"\x00"):
            self.assertIsNone(msm_multiple_message_bit(bad))


class UplinkWindowTest(unittest.TestCase):
    def test_opens_after_last_msm_or_quiet_period(self):
        window = UplinkWindow()
        self.assertTrue(window.is_open(0.0, 60))
        window.on_base_packet(1.0, 200)
        self.assertFalse(window.is_open(1.05, 60))
        more = _with_multiple_message_bit(application.synthetic_rtcm(1077, 120, 1), 1)
        window.on_rtcm_frame(more, 1.0)
        self.assertFalse(window.is_open(1.05, 60))
        last = _with_multiple_message_bit(application.synthetic_rtcm(1127, 120, 1), 0)
        window.on_base_packet(1.06, 200)
        window.on_rtcm_frame(last, 1.06)
        self.assertTrue(window.is_open(1.061, 60))
        window.on_base_packet(1.5, 200)  # next burst starts
        self.assertFalse(window.is_open(1.6, 60))
        quiet_s = DEFAULT_LINK_TIMING.uplink_quiet_s
        self.assertTrue(window.is_open(1.5 + quiet_s, 60))

    def test_quiet_time_exceeds_the_longest_packet_on_every_profile(self):
        for profile_id in PROFILE_PHY:
            timing = link_timing_for(profile_id)
            longest = timing.airtime_s(application.MAX_FRAME_SIZE)
            self.assertGreater(timing.uplink_quiet_s, longest + 0.05, profile_id)

    def epochs(self, count, *, burst_s=0.35, interval_s=1.0):
        """A window that has heard ``count`` bursts of two 200-byte packets."""
        window = UplinkWindow(link_timing_for(BAND_2G4_PROFILE_ID))
        airtime = window.timing.airtime_s(200)
        for epoch in range(count):
            start = 10.0 + epoch * interval_s
            window.on_base_packet(start + airtime, 200)
            window.on_base_packet(start + burst_s, 200)
            window.on_rtcm_frame(LAST_MSM, start + burst_s)
        return window, start

    def test_keeps_clear_of_the_predicted_next_burst(self):
        window, start = self.epochs(4)
        airtime = window.timing.airtime_s(60)
        latest = start + 1.0 - airtime - window.GUARD_S
        self.assertTrue(window.is_open(start + 0.36, 60))
        self.assertTrue(window.is_open(latest - 0.01, 60))
        self.assertFalse(window.is_open(latest + 0.01, 60))
        # The burst may be on air: wait until its first packet would be heard.
        quiet_s = window.timing.uplink_quiet_s
        self.assertFalse(window.is_open(start + 1.1, 60))
        self.assertTrue(window.is_open(start + 1.0 + quiet_s + 0.06, 60))
        self.assertFalse(window.is_open(start + 1.97, 60))

    def test_prediction_needs_history_and_expires_when_the_base_is_silent(self):
        window, start = self.epochs(3)
        self.assertTrue(window.is_open(start + 0.98, 60))
        window, start = self.epochs(4)
        self.assertFalse(window.is_open(start + 4.98, 60))
        self.assertTrue(window.is_open(start + 5.98, 60))

    def test_long_bursts_never_starve_the_uplink(self):
        window, start = self.epochs(6, burst_s=0.95)
        self.assertTrue(window.is_open(start + 0.951, 60))


class _StubHandler:
    def __init__(self):
        self.responses = deque()
        self.challenge = None
        self.sent_challenges = []
        self.requests = []

    def challenge_body(self, now):
        return self.challenge

    def challenge_sent(self, value, now):
        self.sent_challenges.append(value)
        self.challenge = None

    def poll(self, now):
        return None

    def handle_request(self, body, now):
        self.requests.append(body)


class _StubLocal:
    def __init__(self):
        self.sample = None

    def poll(self, now):
        return None

    def telemetry(self, now):
        return None if self.sample is None else (self.sample, 0.25)


class RobotControlTest(unittest.TestCase):
    def setUp(self):
        radio = SimulatedRadio()
        self.transport = SimulatedTransport(radio, 9)
        self.base = SimulatedTransport(radio, 10)
        radio.connect(self.transport, self.base)
        self.handler = _StubHandler()
        self.local = _StubLocal()
        self.metrics = Metrics()
        self.control = RobotControl(
            self.transport,
            self.metrics,
            handler=self.handler,
            local=self.local,
            telemetry_interval_s=2.0,
        )

    def sent_types(self):
        frames = [application.decode(raw) for raw in self.base.tick()]
        return [frame.typ for frame in frames]

    def test_priority_is_ack_then_challenge_then_telemetry(self):
        self.handler.responses.append((b"\x01" * 8, b"ack-body"))
        challenge = application.encode_challenge(
            application.Challenge(1, bytes(8), 1000, 1)
        )
        self.handler.challenge = (bytes(8), challenge)
        self.local.sample = application.TelemetryV2()
        order = []
        for step in range(3):
            self.control.poll(10.0 + step)
            order.extend(self.sent_types())
        self.assertEqual(
            [
                application.SECURE_RESPONSE,
                application.CHALLENGE,
                application.TELEMETRY_V2,
            ],
            order,
        )
        self.assertEqual([bytes(8)], self.handler.sent_challenges)

    def test_one_packet_in_flight_and_telemetry_rate(self):
        self.local.sample = application.TelemetryV2()
        self.control.poll(10.0)
        self.control.poll(10.1)
        self.assertEqual([application.TELEMETRY_V2], self.sent_types())
        self.control.poll(11.0)
        self.assertEqual([], self.sent_types())
        self.control.poll(12.0)
        self.assertEqual([application.TELEMETRY_V2], self.sent_types())
        frame_age = None
        self.control.poll(14.0)
        for raw in self.base.tick():
            frame_age = application.decode(raw).source_age_ms
        self.assertEqual(250, frame_age)

    def test_window_defers_uplink_during_a_burst(self):
        self.local.sample = application.TelemetryV2()
        self.control.on_radio_packet(10.0, 200)
        self.control.poll(10.05)
        self.assertEqual([], self.sent_types())
        self.assertEqual(1, self.metrics.snapshot()["uplink_window_deferrals"])
        last = _with_multiple_message_bit(application.synthetic_rtcm(1077, 120, 1), 0)
        self.control.on_rtcm_frame(last, 10.06)
        self.control.poll(10.06)
        self.assertEqual([application.TELEMETRY_V2], self.sent_types())

    def test_quiet_time_follows_the_modem_profile(self):
        self.local.sample = application.TelemetryV2()
        self.transport.profile_id = BAND_2G4_PROFILE_ID
        self.control.poll(9.0)
        self.assertEqual([application.TELEMETRY_V2], self.sent_types())
        self.control.poll(9.1)
        self.control.on_radio_packet(20.0, 200)
        self.control.poll(20.18)  # the next full packet may still be on air
        self.assertEqual([], self.sent_types())
        self.control.poll(20.23)
        self.assertEqual([application.TELEMETRY_V2], self.sent_types())

    def test_secure_requests_are_routed_and_other_frames_are_not(self):
        request = application.Frame(application.SECURE_REQUEST, 1, 1, 0, b"x")
        other = application.Frame(application.TELEMETRY, 1, 2, 0, b"y")
        self.assertTrue(self.control.on_frame(request, 1.0))
        self.assertFalse(self.control.on_frame(other, 1.0))
        self.assertEqual([b"x"], self.handler.requests)
        disabled = RobotControl(self.transport, self.metrics, telemetry_interval_s=2.0)
        self.assertTrue(disabled.on_frame(request, 1.0))
        self.assertEqual(
            1, self.metrics.snapshot()["command_requests_ignored_disabled"]
        )


class LocalControlIpcTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "control.sock"
        self.clock = Clock()
        self.metrics = Metrics()
        self.server = LocalControlServer(self.path, self.metrics, monotonic=self.clock)
        self.addCleanup(self.server.close)
        self.executor = FakeExecutor(monotonic=self.clock)
        self.snapshot = {
            "battery_mv": 25000,
            "battery_percent": 80,
            "latitude": 59.3,
            "longitude": 18.0,
            "speed_m_s": 0.3,
            "fix_type": 3,
            "satellites": 20,
            "rtcm_age_ms": 800,
            "high_level_state": 2,
            "state_name": "AUTONOMOUS",
            "emergency": False,
        }
        self.client = LocalControlClient(
            self.path,
            self.executor,
            lambda now: self.snapshot,
            telemetry_interval_s=1.0,
            monotonic=self.clock,
        )
        self.addCleanup(self.client.close)

    def pump(self, rounds=5):
        for _ in range(rounds):
            self.client.poll(self.clock.now)
            self.server.poll(self.clock.now)

    def test_socket_is_private(self):
        info = os.lstat(self.path)
        self.assertTrue(stat.S_ISSOCK(info.st_mode))
        self.assertEqual(0o600, stat.S_IMODE(info.st_mode))

    def test_refuses_to_replace_a_regular_file(self):
        regular = Path(self._tmp.name) / "file"
        regular.write_text("keep")
        with self.assertRaises(ValueError):
            LocalControlServer(regular, Metrics())
        self.assertEqual("keep", regular.read_text())

    def test_command_and_telemetry_round_trip(self):
        self.assertFalse(self.server.available)
        self.pump()
        self.assertTrue(self.server.available)
        sample, age = self.server.telemetry(self.clock.now)
        self.assertEqual(25000, sample.battery_mv)
        self.assertEqual("AUTONOMOUS", sample.state_name)
        self.assertEqual(0.0, age)
        self.assertTrue(
            self.server.submit("0123456789abcdef", "stop", self.clock.now + 3)
        )
        self.pump()
        self.assertEqual([("0123456789abcdef", "stop")], self.executor.calls)
        self.assertEqual([("0123456789abcdef", "applied")], self.server.take_results())
        self.clock.advance(6.0)
        self.assertIsNone(self.server.telemetry(self.clock.now))

    def test_expired_and_invalid_commands_never_reach_the_executor(self):
        self.pump()
        self.assertTrue(
            self.server.submit("00000000000000aa", "home", self.clock.now - 1)
        )
        self.assertFalse(
            self.server.submit("00000000000000ab", "reset", self.clock.now + 3)
        )
        self.pump()
        self.assertEqual([], self.executor.calls)
        self.assertEqual([("00000000000000aa", "expired")], self.server.take_results())

    def test_adapter_disconnect_reports_unconfirmed_commands(self):
        self.executor.delay_s = 10.0
        self.pump()
        self.server.submit("0123456789abcdef", "stop", self.clock.now + 3)
        self.pump()
        self.client.close()
        self.pump(2)
        self.assertEqual(
            [("0123456789abcdef", "failed_service_call")], self.server.take_results()
        )
        self.assertFalse(self.server.available)

    def test_unanswered_commands_are_bounded(self):
        self.executor.delay_s = 1e6
        self.pump()
        for index in range(LocalControlServer.MAX_UNANSWERED):
            self.assertTrue(self.server.submit(f"{index:016x}", "stop", 1e9))
        self.assertFalse(self.server.submit("00000000000000ff", "stop", 1e9))

    def test_unsolicited_results_are_ignored(self):
        self.pump()
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(raw.close)
        raw.connect(str(self.path))
        raw.sendall(
            b'{"v":1,"type":"hello"}\n'
            b'{"v":1,"type":"result","id":"0123456789abcdef","result":"applied"}\n'
        )
        for _ in range(5):
            self.server.poll(self.clock.now)
        self.assertEqual([], self.server.take_results())
        self.assertEqual(1, self.metrics.snapshot()["control_results_unexpected"])

    def test_malformed_adapter_messages_do_not_raise(self):
        self.pump()
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(raw.close)
        raw.connect(str(self.path))
        raw.sendall(
            b'{"v":1,"type":"hello"}\n'
            b'{"v":1,"type":"result","id":[1],"result":"applied"}\n'
            b'{"v":1,"type":"result","id":"0123456789abcdef","result":{}}\n'
            b'{"v":1,"type":"telemetry","data":{"battery_mv":"x"}}\n'
        )
        for _ in range(5):
            self.server.poll(self.clock.now)
        self.assertEqual([], self.server.take_results())

    def test_adapter_honours_the_absolute_deadline(self):
        # A command that sat in the socket buffer past its deadline must not
        # execute, even though the relative deadline_ms still looks valid.
        self.pump()
        self.executor.delay_s = 0.0
        self.assertTrue(
            self.server.submit("0123456789abcdef", "stop", self.clock.now + 1.0)
        )
        self.server.poll(self.clock.now)
        self.clock.advance(1.5)
        self.pump()
        self.assertEqual([], self.executor.calls)
        self.assertEqual([("0123456789abcdef", "expired")], self.server.take_results())


if __name__ == "__main__":
    unittest.main()
