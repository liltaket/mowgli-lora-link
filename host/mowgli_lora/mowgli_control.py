"""Optional ROS 2 executor and telemetry collector for MowgliNext.

Runs inside the existing ``mowgli-lora-mowgli-rtcm`` adapter process, which
already has the ROS environment. Commands arrive over the robot service's
local control socket only after OSCORE verification, freshness, target and
allowlist checks. The executor calls exactly one interface,
``/behavior_tree_node/high_level_control`` (``HighLevelControl``), with one
of three fixed values. It never publishes ``/cmd_vel``, motor or blade
commands, never calls emergency services, and never sends reset, delete-map,
manual-mow, goto or recording commands. STOP is a behaviour request, not a
safety-rated emergency stop.

Interface names and constants were checked against MowgliNext 888cd0ba5:
``ros2/src/mowgli_interfaces/srv/HighLevelControl.srv`` and
``ros2/src/mowgli_behavior/src/behavior_tree_node.cpp``.
"""

from __future__ import annotations

import time

from .telemetry import TelemetryCollector

HIGH_LEVEL_CONTROL_SERVICE = "/behavior_tree_node/high_level_control"
# HighLevelControl.srv: COMMAND_START=1, COMMAND_HOME=2, COMMAND_STOP=8.
HIGH_LEVEL_COMMANDS = {"start": 1, "home": 2, "stop": 8}
TELEMETRY_TOPICS = {
    "power": "/hardware_bridge/power",
    "emergency": "/hardware_bridge/emergency",
    "fix": "/gps/fix",
    "gnss_status": "/gps/status",
    "odometry": "/wheel_odom",
    "high_level_status": "/behavior_tree_node/high_level_status",
}


class RosHighLevelExecutor:
    """Call HighLevelControl asynchronously so RTCM publishing never blocks."""

    def __init__(
        self,
        node,
        *,
        service_type=None,
        service_name: str = HIGH_LEVEL_CONTROL_SERVICE,
        timeout_s: float = 1.0,
        monotonic=time.monotonic,
    ) -> None:
        if service_type is None:  # pragma: no cover - requires ROS
            from mowgli_interfaces.srv import HighLevelControl as service_type
        self._type = service_type
        self._client = node.create_client(service_type, service_name)
        self.timeout_s = timeout_s
        self._monotonic = monotonic
        self._active: tuple[str, object, float] | None = None
        self._results: list[tuple[str, str]] = []
        self.calls: list[tuple[str, int]] = []

    @property
    def available(self) -> bool:
        return True

    def submit(self, command_id: str, command: str, deadline: float) -> bool:
        value = HIGH_LEVEL_COMMANDS.get(command)
        if value is None:
            self._results.append((command_id, "rejected_not_allowed"))
            return True
        if self._active is not None:
            return False
        now = self._monotonic()
        if now > deadline:
            self._results.append((command_id, "expired"))
            return True
        if not self._client.service_is_ready():
            self._results.append((command_id, "failed_service_call"))
            return True
        request = self._type.Request()
        request.command = value
        self.calls.append((command_id, value))
        self._active = (command_id, self._client.call_async(request), now)
        return True

    def take_results(self) -> list[tuple[str, str]]:
        if self._active is not None:
            command_id, future, started = self._active
            if future.done():
                self._active = None
                # A service-side exception leaves the outcome unconfirmed.
                success = future.exception() is None and bool(future.result().success)
                self._results.append(
                    (command_id, "applied" if success else "failed_service_call")
                )
            elif self._monotonic() - started > self.timeout_s:
                # The request may still be processed; report it unconfirmed.
                self._active = None
                future.cancel()
                remove = getattr(self._client, "remove_pending_request", None)
                if remove is not None:
                    remove(future)
                self._results.append((command_id, "failed_service_call"))
        results, self._results = self._results, []
        return results


def attach_telemetry(node, collector: TelemetryCollector, *, modules=None) -> int:
    """Subscribe to typed Mowgli state with QoS compatible with any publisher."""
    if modules is None:  # pragma: no cover - requires ROS
        from mowgli_interfaces.msg import (
            Emergency,
            GnssStatus,
            HighLevelStatus,
            Power,
        )
        from nav_msgs.msg import Odometry
        from rclpy.qos import (
            DurabilityPolicy,
            HistoryPolicy,
            QoSProfile,
            ReliabilityPolicy,
        )
        from sensor_msgs.msg import NavSatFix

        qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=5,
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
        )
        modules = {
            "power": Power,
            "emergency": Emergency,
            "fix": NavSatFix,
            "gnss_status": GnssStatus,
            "odometry": Odometry,
            "high_level_status": HighLevelStatus,
            "qos": qos,
        }
    handlers = {
        "power": lambda message: collector.on_power(message.v_battery),
        "emergency": lambda message: collector.on_emergency(
            message.active_emergency, message.latched_emergency
        ),
        "fix": lambda message: collector.on_fix(
            message.status.status, message.latitude, message.longitude
        ),
        "gnss_status": lambda message: collector.on_gnss_status(
            message.fix_type,
            message.value_flags,
            message.satellites_used,
            message.correction_age_s,
        ),
        "odometry": lambda message: collector.on_odometry(message.twist.twist.linear.x),
        "high_level_status": lambda message: collector.on_high_level_status(
            message.state,
            message.state_name,
            message.battery_percent,
            message.emergency,
        ),
    }
    for name, topic in TELEMETRY_TOPICS.items():
        node.create_subscription(modules[name], topic, handlers[name], modules["qos"])
    return len(TELEMETRY_TOPICS)
