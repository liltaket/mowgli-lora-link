"""Base and robot services over a simulated link with real OSCORE contexts.

Covers the whole path without hardware or ROS: local HTTP API -> base
controller -> SECURE_REQUEST over the simulated radio -> robot verification
-> local control socket -> fake executor -> authenticated ACK -> API state,
alongside RTCM and telemetry v2.
"""

import json
import tempfile
import unittest
from pathlib import Path

from host.mowgli_lora.commands import (
    BaseCommandController,
    FakeExecutor,
    RobotCommandHandler,
)
from host.mowgli_lora.config import ModemConfig, ServiceConfig
from host.mowgli_lora.control_api import BaseApi
from host.mowgli_lora.control_ipc import LocalControlClient, LocalControlServer
from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.robot_control import RobotControl
from host.mowgli_lora.service import BaseService, RobotService
from host.mowgli_lora.uplink_sim import msm_epoch
from host.tests.secure_support import Clock, PairedContextDirs, requires_aiocoap
from host.tests.test_service_integration import (
    CaptureOutput,
    SimulatedRadio,
    SimulatedTransport,
)
from tools.lora_usb import application
from tools.lora_usb.profiles import BAND_2G4_PROFILE_ID, link_timing_for

HEADERS = {
    "Host": "127.0.0.1",
    "Content-Type": "application/json",
    "Authorization": "Bearer " + "a" * 64,
}
SNAPSHOT = {
    "battery_mv": 25120,
    "battery_percent": 87,
    "latitude": 59.329321,
    "longitude": 18.068581,
    "speed_m_s": 0.35,
    "fix_type": 3,
    "satellites": 24,
    "rtcm_age_ms": 900,
    "high_level_state": 2,
    "state_name": "AUTONOMOUS",
    "emergency": False,
}


class RecordingRadio(SimulatedRadio):
    """Captures command frames and can drop the next frame of one type."""

    def __init__(self):
        super().__init__()
        self.requests = []
        self.drop_type = None
        self.dropped = 0

    def transmit(self, sender, sequence, payload):
        frame = application.decode(payload)
        if frame.typ == application.SECURE_REQUEST:
            self.requests.append(payload)
        if frame.typ == self.drop_type:
            self.drop_type = None
            self.dropped += 1
            sender.outcomes.append((sequence, True))
            return
        super().transmit(sender, sequence, payload)


class HalfDuplexRadio(RecordingRadio):
    """Packets take their real time on air; overlapping ones are both lost."""

    HOST_GAP_S = 0.013

    def __init__(self, clock, profile_id):
        super().__init__()
        self.clock, self.profile_id = clock, profile_id
        self.timing = link_timing_for(profile_id)
        self.on_air = []
        self.collisions = 0

    def connect(self, left, right):
        super().connect(left, right)
        left.profile_id = right.profile_id = self.profile_id

    def transmit(self, sender, sequence, payload):
        start = self.clock.now + self.HOST_GAP_S
        packet = {
            "sender": sender,
            "sequence": sequence,
            "payload": payload,
            "start": start,
            "end": start + self.timing.airtime_s(len(payload)),
            "lost": False,
        }
        for other in self.on_air:
            if start < other["end"] and other["start"] < packet["end"]:
                self.collisions += 1
                other["lost"] = packet["lost"] = True
        self.on_air.append(packet)

    def poll(self):
        for packet in [p for p in self.on_air if p["end"] <= self.clock.now]:
            self.on_air.remove(packet)
            if packet["lost"]:
                packet["sender"].outcomes.append((packet["sequence"], True))
            else:
                super().transmit(
                    packet["sender"], packet["sequence"], packet["payload"]
                )


class SecureLinkHarness:
    STEP_S = 0.002

    def __init__(self, dirs, socket_path, *, profile_id=None):
        from host.mowgli_lora.secure import SecureContext

        self.clock = Clock(100.0)
        self.timed = profile_id is not None
        self.radio = (
            HalfDuplexRadio(self.clock, profile_id) if self.timed else RecordingRadio()
        )
        self.base_transport = SimulatedTransport(self.radio, 100)
        self.robot_transport = SimulatedTransport(self.radio, 200)
        self.radio.connect(self.base_transport, self.robot_transport)
        self.base_metrics, self.robot_metrics = Metrics(), Metrics()
        self.contexts = [
            SecureContext(dirs.base_dir, "base"),
            SecureContext(dirs.robot_dir, "robot"),
        ]
        self.controller = BaseCommandController(
            self.contexts[0],
            ("stop", "home"),
            4000,
            self.base_metrics,
            monotonic=self.clock,
            wall=self.clock,
        )
        self.base = BaseService(
            ServiceConfig("base", ModemConfig("/dev/serial/by-id/base")),
            self.base_transport,
            self.base_metrics,
            controller=self.controller,
        )
        self.api = BaseApi(token=b"a" * 64, monotonic=self.clock)
        self.api.attach(self.base.status_document, self.base.link, self.controller)
        self.local = LocalControlServer(
            socket_path, self.robot_metrics, monotonic=self.clock
        )
        self.executor = FakeExecutor(monotonic=self.clock)
        self.adapter = LocalControlClient(
            socket_path,
            self.executor,
            lambda now: SNAPSHOT,
            telemetry_interval_s=1.0,
            monotonic=self.clock,
        )
        self.handler = RobotCommandHandler(
            self.contexts[1], ("stop", "home"), self.local, self.robot_metrics
        )
        self.output = CaptureOutput()
        self.robot = RobotService(
            self.robot_transport,
            self.output,
            self.robot_metrics,
            control=RobotControl(
                self.robot_transport,
                self.robot_metrics,
                handler=self.handler,
                local=self.local,
                telemetry_interval_s=2.0,
            ),
        )
        self.expected_rtcm = []
        self.epoch = 0
        self.next_epoch_at = self.clock.now

    def close(self):
        self.adapter.close()
        self.local.close()
        for context in self.contexts:
            context.close()

    def run(self, seconds):
        end = self.clock.now + seconds
        while self.clock.now < end:
            now = self.clock.now
            if now >= self.next_epoch_at:
                self.epoch += 1
                self.next_epoch_at += 1.0
                for raw in (
                    msm_epoch(self.epoch, profile="msm4-2c-2f")
                    if self.timed
                    else application.synthetic_epoch(self.epoch)
                ):
                    self.expected_rtcm.append(raw)
                    self.base.ingest(raw, now=now)
            self.base.step(now)
            self.robot.step(now)
            self.adapter.poll(now)
            if self.timed:
                self.radio.poll()
            self.clock.advance(self.STEP_S)

    def api_call(self, method, path, body=b""):
        return self.api.handle(method, path, HEADERS, body)

    def command(self, name):
        status, document = self.api_call(
            "POST", "/v1/robot/commands", json.dumps({"command": name}).encode()
        )
        assert status == 202, (status, document)
        return document["id"]

    def record(self, record_id):
        return self.api_call("GET", f"/v1/robot/commands/{record_id}")[1]

    def metric(self, metrics, name):
        return metrics.snapshot().get(name, 0)


def run_scenario(dirs, socket_path):
    """Return the observations the test asserts; also usable as a demo."""
    harness = SecureLinkHarness(dirs, socket_path)
    try:
        harness.run(5.0)
        telemetry = harness.api_call("GET", "/v1/robot/telemetry")[1]

        applied_id = harness.command("stop")
        harness.run(2.0)
        applied = harness.record(applied_id)
        calls_after_apply = list(harness.executor.calls)

        harness.radio.drop_type = application.SECURE_RESPONSE
        retry_id = harness.command("home")
        harness.run(2.0)
        retried = harness.record(retry_id)
        calls_after_retry = list(harness.executor.calls)
        attempts = len(harness.radio.requests)

        harness.robot_transport.events.append(harness.radio.requests[0])
        harness.run(1.0)

        harness.run(3.0)
        harness.next_epoch_at = float("inf")  # stop the source, then drain
        harness.run(0.5)
        status = harness.api_call("GET", "/v1/status")[1]
        return {
            "telemetry": telemetry,
            "applied": applied,
            "calls_after_apply": calls_after_apply,
            "retried": retried,
            "calls_after_retry": calls_after_retry,
            "calls_final": list(harness.executor.calls),
            "secure_requests_on_air": attempts,
            "responses_dropped": harness.radio.dropped,
            "robot_duplicates": harness.metric(
                harness.robot_metrics, "command_requests_duplicate"
            ),
            "robot_replays_rejected": harness.metric(
                harness.robot_metrics, "command_requests_replayed"
            ),
            "telemetry_frames": harness.metric(
                harness.base_metrics, "robot_telemetry_received"
            ),
            "challenges": harness.metric(
                harness.base_metrics, "robot_challenges_received"
            ),
            "rtcm_expected": len(harness.expected_rtcm),
            "rtcm_delivered": len(harness.output.frames),
            "rtcm_byte_exact": harness.output.frames == harness.expected_rtcm,
            "status": status,
        }
    finally:
        harness.close()


@requires_aiocoap
class SecureEndToEndTest(unittest.TestCase):
    def test_commands_telemetry_and_rtcm_share_the_link(self):
        dirs = PairedContextDirs()
        self.addCleanup(dirs.cleanup)
        with tempfile.TemporaryDirectory() as runtime:
            result = run_scenario(dirs, Path(runtime) / "control.sock")
        self.assertTrue(result["telemetry"]["available"])
        self.assertEqual("AUTONOMOUS", result["telemetry"]["telemetry"]["state"])
        self.assertEqual(87, result["telemetry"]["telemetry"]["battery_percent"])
        self.assertGreaterEqual(result["challenges"], 2)
        # Applied exactly once.
        self.assertEqual(("acked", "applied"), _state(result["applied"]))
        self.assertEqual(
            [(result["applied"]["id"], "stop")], result["calls_after_apply"]
        )
        # The first ACK was lost; the retry is answered from the cache.
        self.assertEqual(1, result["responses_dropped"])
        self.assertEqual(("acked", "applied"), _state(result["retried"]))
        self.assertEqual(
            [
                (result["applied"]["id"], "stop"),
                (result["retried"]["id"], "home"),
            ],
            result["calls_after_retry"],
        )
        self.assertEqual(3, result["secure_requests_on_air"])
        self.assertEqual(1, result["robot_duplicates"])
        # A replay of a captured request is rejected without side effect.
        self.assertEqual(1, result["robot_replays_rejected"])
        self.assertEqual(result["calls_after_retry"], result["calls_final"])
        # RTCM is unaffected.
        self.assertTrue(result["rtcm_byte_exact"])
        self.assertEqual(result["rtcm_expected"], result["rtcm_delivered"])
        self.assertEqual(
            result["rtcm_expected"], result["status"]["rtcm"]["frames_sent"]
        )
        self.assertGreaterEqual(result["telemetry_frames"], 5)
        self.assertIsNotNone(result["status"]["robot_link"]["last_rx_age_s"])

    def test_2g4_lane_carries_everything_in_real_time(self):
        """Corrections, commands, ACKs and telemetry at SF9/BW812 airtimes."""
        dirs = PairedContextDirs()
        self.addCleanup(dirs.cleanup)
        with tempfile.TemporaryDirectory() as runtime:
            harness = SecureLinkHarness(
                dirs, Path(runtime) / "control.sock", profile_id=BAND_2G4_PROFILE_ID
            )
            self.addCleanup(harness.close)
            harness.run(6.0)
            records, expected_calls = [], []
            # Submit at a different point of the epoch each time.
            for index in range(8):
                name = ("stop", "home")[index % 2]
                records.append(harness.command(name))
                expected_calls.append((records[-1], name))
                harness.run(3.13)
            harness.next_epoch_at = float("inf")
            harness.run(1.0)
            for record_id in records:
                self.assertEqual(
                    ("acked", "applied"), _state(harness.record(record_id))
                )
            self.assertEqual(expected_calls, harness.executor.calls)
            delivered, sent = harness.output.frames, harness.expected_rtcm
            self.assertGreaterEqual(len(delivered), 0.9 * len(sent))
            self.assertTrue(set(delivered) <= set(sent))
            self.assertEqual(
                0, harness.metric(harness.base_metrics, "rtcm_fragments_dropped_stale")
            )
            telemetry = harness.metric(harness.base_metrics, "robot_telemetry_received")
            self.assertGreaterEqual(telemetry, 10)


def _state(record):
    return record["state"], record["result"]


if __name__ == "__main__":
    unittest.main()
