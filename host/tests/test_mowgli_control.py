import math
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from host.mowgli_lora import mowgli_control
from host.mowgli_lora.mowgli_control import (
    HIGH_LEVEL_COMMANDS,
    HIGH_LEVEL_CONTROL_SERVICE,
    RosHighLevelExecutor,
    attach_telemetry,
)
from host.mowgli_lora.telemetry import (
    TelemetryCollector,
    sample_from_fields,
    sample_to_api,
)
from host.tests.secure_support import Clock
from tools.lora_usb import application


class _Future:
    def __init__(self):
        self._done = False
        self._result = None
        self._exception = None
        self.cancelled = False

    def finish(self, success=True, exception=None):
        self._done = True
        self._result = NS(success=success)
        self._exception = exception

    def done(self):
        return self._done

    def result(self):
        return self._result

    def exception(self):
        return self._exception

    def cancel(self):
        self.cancelled = True


class _Client:
    def __init__(self):
        self.ready = True
        self.requests = []
        self.futures = []
        self.removed = []

    def service_is_ready(self):
        return self.ready

    def call_async(self, request):
        self.requests.append(request.command)
        future = _Future()
        self.futures.append(future)
        return future

    def remove_pending_request(self, future):
        self.removed.append(future)


class _ServiceType:
    class Request:
        command = None


class _Node:
    def __init__(self):
        self.client = _Client()
        self.clients = []
        self.subscriptions = []

    def create_client(self, service_type, name):
        self.clients.append((service_type, name))
        return self.client

    def create_subscription(self, message_type, topic, callback, qos):
        self.subscriptions.append((message_type, topic, callback, qos))


class RosHighLevelExecutorTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.node = _Node()
        self.executor = RosHighLevelExecutor(
            self.node, service_type=_ServiceType, monotonic=self.clock
        )

    def test_only_high_level_control_with_three_fixed_values(self):
        self.assertEqual(
            [(_ServiceType, "/behavior_tree_node/high_level_control")],
            self.node.clients,
        )
        self.assertEqual(HIGH_LEVEL_CONTROL_SERVICE, self.node.clients[0][1])
        self.assertEqual({"start": 1, "home": 2, "stop": 8}, HIGH_LEVEL_COMMANDS)
        for index, command in enumerate(("stop", "home", "start")):
            self.assertTrue(self.executor.submit(f"{index:016x}", command, 1e9))
            self.node.client.futures[-1].finish(True)
            self.assertEqual(
                [(f"{index:016x}", "applied")], self.executor.take_results()
            )
        self.assertEqual([8, 2, 1], self.node.client.requests)

    def test_unknown_commands_never_reach_ros(self):
        for command in ("reset_emergency", "delete_maps", "goto", "mow", "254"):
            self.assertTrue(self.executor.submit("00000000000000aa", command, 1e9))
            self.assertEqual(
                [("00000000000000aa", "rejected_not_allowed")],
                self.executor.take_results(),
            )
        self.assertEqual([], self.node.client.requests)

    def test_failures_expiry_busy_and_timeout(self):
        self.node.client.ready = False
        self.executor.submit("0000000000000001", "stop", 1e9)
        self.assertEqual(
            [("0000000000000001", "failed_service_call")],
            self.executor.take_results(),
        )
        self.node.client.ready = True
        self.executor.submit("0000000000000002", "stop", self.clock.now - 0.1)
        self.assertEqual(
            [("0000000000000002", "expired")], self.executor.take_results()
        )
        self.executor.submit("0000000000000003", "home", 1e9)
        self.assertFalse(self.executor.submit("0000000000000004", "stop", 1e9))
        self.node.client.futures[-1].finish(False)
        self.assertEqual(
            [("0000000000000003", "failed_service_call")],
            self.executor.take_results(),
        )
        self.executor.submit("0000000000000005", "stop", 1e9)
        self.node.client.futures[-1].finish(True, exception=RuntimeError("x"))
        self.assertEqual(
            [("0000000000000005", "failed_service_call")],
            self.executor.take_results(),
        )
        self.executor.submit("0000000000000006", "stop", 1e9)
        self.assertEqual([], self.executor.take_results())
        self.clock.advance(1.5)
        self.assertEqual(
            [("0000000000000006", "failed_service_call")],
            self.executor.take_results(),
        )
        self.assertTrue(self.node.client.futures[-1].cancelled)
        self.assertEqual([self.node.client.futures[-1]], self.node.client.removed)

    def test_module_never_names_low_level_or_destructive_interfaces(self):
        source = Path(mowgli_control.__file__).read_text()
        code = source.split('"""', 2)[2]  # skip the module docstring
        for forbidden in (
            "cmd_vel",
            "emergency_stop",
            "/hardware_bridge/emergency_stop",
            "mower_control",
            "blade",
            "joy",
            "COMMAND_RESET_EMERGENCY",
            "COMMAND_DELETE_MAPS",
            "255",
            "254",
        ):
            self.assertNotIn(forbidden, code)


class TelemetryCollectionTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.collector = TelemetryCollector(monotonic=self.clock)
        self.node = _Node()
        modules = {name: name for name in mowgli_control.TELEMETRY_TOPICS}
        modules["qos"] = "qos"
        self.assertEqual(
            6, attach_telemetry(self.node, self.collector, modules=modules)
        )
        self.callbacks = {topic: cb for _, topic, cb, _ in self.node.subscriptions}

    def publish(self, topic, message):
        self.callbacks[topic](message)

    def test_subscribes_to_typed_state_only(self):
        self.assertEqual(
            {
                "/hardware_bridge/power",
                "/hardware_bridge/emergency",
                "/gps/fix",
                "/gps/status",
                "/wheel_odom",
                "/behavior_tree_node/high_level_status",
            },
            set(self.callbacks),
        )
        self.assertIsNone(self.collector.snapshot())

    def test_messages_become_telemetry_v2(self):
        self.publish("/hardware_bridge/power", NS(v_battery=25.12))
        self.publish(
            "/gps/fix", NS(status=NS(status=2), latitude=59.329321, longitude=18.068581)
        )
        self.publish("/wheel_odom", NS(twist=NS(twist=NS(linear=NS(x=0.35)))))
        self.publish(
            "/gps/status",
            NS(
                fix_type=3,
                value_flags=128 | 4096,
                satellites_used=24,
                correction_age_s=0.9,
            ),
        )
        self.publish(
            "/behavior_tree_node/high_level_status",
            NS(state=2, state_name="AUTONOMOUS", battery_percent=87.0, emergency=False),
        )
        self.publish(
            "/hardware_bridge/emergency",
            NS(active_emergency=False, latched_emergency=False),
        )
        sample = sample_from_fields(self.collector.snapshot())
        self.assertEqual(
            application.TelemetryV2(
                25120, 87, 593293210, 180685810, 350, 3, 24, 900, 2, 0, "AUTONOMOUS"
            ),
            sample,
        )
        self.assertEqual("rtk_fixed", sample_to_api(sample)["fix_type"])

    def test_missing_flags_nan_and_stale_values_are_unknown(self):
        self.publish(
            "/gps/status",
            NS(fix_type=0, value_flags=0, satellites_used=9, correction_age_s=1.0),
        )
        self.publish("/hardware_bridge/power", NS(v_battery=math.nan))
        self.publish("/gps/fix", NS(status=NS(status=-1), latitude=1.0, longitude=2.0))
        sample = sample_from_fields(self.collector.snapshot())
        self.assertEqual(application.UNKNOWN_U8, sample.satellites)
        self.assertEqual(application.UNKNOWN_U16, sample.rtcm_age_ms)
        self.assertEqual(application.UNKNOWN_U16, sample.battery_mv)
        self.assertEqual(application.UNKNOWN_I32, sample.latitude_e7)
        self.assertEqual(0, sample.fix_type)
        self.clock.advance(TelemetryCollector.STALE_S + 0.1)
        self.assertIsNone(self.collector.snapshot())

    def test_emergency_prefers_hardware_bridge_and_falls_back_to_status(self):
        self.publish(
            "/behavior_tree_node/high_level_status",
            NS(state=1, state_name="IDLE", battery_percent=50.0, emergency=True),
        )
        self.assertIs(True, self.collector.snapshot()["emergency"])
        self.publish(
            "/hardware_bridge/emergency",
            NS(active_emergency=False, latched_emergency=True),
        )
        self.assertIs(True, self.collector.snapshot()["emergency"])
        self.publish(
            "/hardware_bridge/emergency",
            NS(active_emergency=False, latched_emergency=False),
        )
        self.assertIs(False, self.collector.snapshot()["emergency"])

    def test_untrusted_local_fields_are_sanitised(self):
        sample = sample_from_fields(
            {
                "battery_mv": "25000",
                "battery_percent": 250,
                "latitude": 95.0,
                "longitude": 18.0,
                "speed_m_s": math.inf,
                "fix_type": True,
                "satellites": -3,
                "rtcm_age_ms": 1e9,
                "high_level_state": 2.5,
                "state_name": "mowing!",
                "emergency": 1,
            }
        )
        self.assertEqual(
            application.TelemetryV2(
                battery_percent=100, satellites=0, rtcm_age_ms=0xFFFE
            ),
            sample,
        )
        application.encode_telemetry_v2(sample)


class RosAdapterOptionalControlTest(unittest.TestCase):
    def test_missing_message_packages_leave_rtcm_running(self):
        from host.mowgli_lora import mowgli_ros

        args = NS(control_socket="/nonexistent/control.sock", telemetry_period=1.0)
        with self.assertLogs("host.mowgli_lora.mowgli_ros", level="ERROR"):
            self.assertIsNone(mowgli_ros._start_control(_Node(), args))


if __name__ == "__main__":
    unittest.main()
