# MowgliNext integration contract

Status: code-level integration analysis against the current MowgliNext checkout
and its pinned Universal GNSS dependency. No physical mower or GNSS receiver
was connected for this analysis.

The LoRa sidecar remains outside Mowgli's motor, blade, STM32, and local safety
paths. Receiver-specific behavior stays in Universal GNSS.

## RTCM ingress

The robot-side service must publish validated, complete RTCM3 frames to:

| Field | Value |
| --- | --- |
| Topic | `/universal_gnss_receiver/rtcm` |
| Type | `universal_gnss_msgs/msg/RtcmFrame` |
| QoS | reliable, keep-last 50 |
| Message fields | `stamp`, `message_type`, `data` |

By default the robot service publishes MSM observations only as complete
epochs: an epoch with a constellation missing is dropped whole, because a
partial epoch can cause a wrong RTK fix (see
[the robot epoch gate](../host/README.md#robot-epoch-gate)). Other RTCM
messages pass unchanged. Every consumer of the TCP output, the ROS adapter
included, gets the same gated stream.

Mowgli's GPS launcher remaps Universal GNSS `receiver_node` topic `rtcm` to
this internal name. The receiver node writes `message.data` byte-for-byte to
the configured GNSS transport.

Do not inject corrections through public `/rtcm`. That topic uses
`rtcm_msgs/msg/Message` and is an observer/UI projection published by
`mowgli_gnss_bridge` from the internal Universal GNSS stream.

A generic TCP output remains the default integration point so the radio link
can be verified without ROS 2. The optional `mowgli-lora-mowgli-rtcm` adapter
then reads that validated localhost stream and publishes `RtcmFrame` with
reliable keep-last-50 QoS. It imports ROS dependencies lazily, so the base and
non-ROS verification tools do not require a ROS installation.

## Typed telemetry sources

With `--control-socket`, the `mowgli-lora-mowgli-rtcm` adapter also
subscribes to typed state (best-effort, volatile, depth 5, compatible with any
publisher) and forwards the latest values to the robot service, which sends
[telemetry v2](lora/APPLICATION_PROTOCOL.md#telemetry-v2-body):

| Telemetry v2 field | Topic and type | Source field |
| --- | --- | --- |
| `battery_mv` | `/hardware_bridge/power`, `mowgli_interfaces/Power` | `v_battery` |
| `battery_percent` | `/behavior_tree_node/high_level_status`, `mowgli_interfaces/HighLevelStatus` | `battery_percent` |
| `latitude`, `longitude` | `/gps/fix`, `sensor_msgs/NavSatFix` | unknown when `status.status < 0` |
| `speed_mm_s` | `/wheel_odom`, `nav_msgs/Odometry` | `twist.twist.linear.x` |
| `fix_type`, `satellites`, `rtcm_age_ms` | `/gps/status`, `mowgli_interfaces/GnssStatus` | `fix_type`, `satellites_used`, `correction_age_s` |
| `high_level_state`, `state_name` | `/behavior_tree_node/high_level_status` | `state`, `state_name` |
| `emergency` | `/hardware_bridge/emergency`, `mowgli_interfaces/Emergency` | `active_emergency` or `latched_emergency`; falls back to `HighLevelStatus.emergency` |

`/battery_state.percentage` is not used: the hardware bridge fills it from
`battery_percentage_from_firmware()`, which returns NaN at the checked
revision. `GnssStatus` value flags are authoritative: satellite count and
correction age are unknown unless their value bits (`128`, `4096`) are set.
A source older than 5 s is reported as unknown. Blade and localization state
are not part of telemetry v2.

Telemetry is unauthenticated radio data (it includes the robot position). It
is for display only and must not drive automation or safety decisions.

## Control boundary

Current high-level behavior requests use
`/behavior_tree_node/high_level_control` with
`mowgli_interfaces/srv/HighLevelControl`:

- `COMMAND_STOP=8` stops motion and blade and remains in place. Current PAUSE
  has the same behavior-level semantics.
- `COMMAND_HOME=2` is a distinct request that sends the mower to dock.
- `COMMAND_START=1` starts or resumes mowing.

The firmware emergency latch is a separate local safety interface and is not
a radio-control target. Never map LoRa directly to `/cmd_vel`, PWM, wheel
motors, the blade motor, or `/hardware_bridge/emergency_stop`.

Authenticated commands are implemented and off by default. When enabled:

1. The base accepts `stop`, `home` or `start` on its loopback HTTP API and
   sends an OSCORE-protected request bound to the robot's current challenge
   and process target.
2. The robot service verifies OSCORE, replay state, the persisted peer
   sequence high-water mark, target, challenge freshness, expiry (at most
   5 s) and its own allowlist (`commands.allow`, default `[stop, home]`;
   `start` must be added explicitly). Any failure stops before a side effect.
3. The verified logical command crosses a `0600` Unix socket, checked with
   `SO_PEERCRED`, to the adapter process, which calls only
   `HighLevelControl` with 8, 2 or 1 and a 1 s timeout.
4. The authenticated ACK reports `applied` only after the service returned
   `success=true`; a timeout or a lost adapter reports
   `failed_service_call`, meaning "not confirmed", not "not executed".

The executor and the telemetry collector live in the adapter because it is
the one optional process that already has the ROS and MowgliNext environment.
The robot service stays ROS-free and keeps delivering RTCM when the adapter,
ROS or the message packages are missing; commands then return
`failed_service_call`. No code path sends `COMMAND_RESET_EMERGENCY` (254),
`COMMAND_DELETE_MAPS` (255), `COMMAND_MANUAL_MOW` (7), `COMMAND_GOTO` (9) or
the recording commands.

STOP is a behaviour request delivered over a lossy radio link. It is not a
safety-rated emergency stop, and local robot safety stays authoritative.
MowgliNext's own handler refuses everything except STOP while in maintenance.

## Current source evidence

The integration contract was checked against these MowgliNext paths:

- `install/compose/docker-compose.gps.yml`
- `sensors/gps/mowgli_gnss_bridge/src/universal_gnss_topic_bridge.cpp`
- `ros2/src/mowgli_interfaces/msg/GnssStatus.msg`
- `ros2/src/mowgli_interfaces/srv/HighLevelControl.srv`
- `ros2/src/mowgli_hardware/src/hardware_bridge_node.cpp`
- `ros2/src/mowgli_behavior/trees/main_tree.xml`
- `ros2/src/mowgli_bringup/launch/mowgli.launch.py`

The control and telemetry interfaces (`HighLevelControl.srv`,
`HighLevelStatus.msg`, `GnssStatus.msg`, `Emergency.msg`, `Power.msg`,
`behavior_tree_node.cpp`, `hardware_bridge_node.cpp`) were checked against
MowgliNext `888cd0ba5`.

The RTCM contract was checked against MowgliNext
`b5e46ed4917c8f11cd71a2b6bc4b63cec19ffd98` and Universal GNSS
`d02e23f17d34e58f75f4c7a7f72f8d34ea766bfa`. The earlier `3495ffb9...`
baseline used another message package and internal topic. Re-check these
interfaces whenever MowgliNext updates that dependency.

The supplied systemd unit sources ROS and a workspace on the **host**. A
container-only MowgliNext installation does not provide these host paths.
The generic localhost TCP output remains usable; do not enable the ROS unit
until its dependencies, network/discovery settings and message contract are
available in the actual adapter runtime. No container packaging is implied by
this import/topic correction.

## Sparser corrections: what the robot tolerates

Longer-range radio profiles may deliver base observations every 2–5 s
instead of every second (see
[research/RANGE_OPTIONS.md](research/RANGE_OPTIONS.md)). Read from
MowgliNext `main` at 888cd0ba and Universal GNSS v0.7.4-rc6; re-check after
updates.

**What the robot requires**

- **Blade-on coverage** (default settings) needs RTK Fixed *and* horizontal
  accuracy of at most 5 cm, and pauses the blade at once otherwise. It
  resumes after 2 s of good status
  (`ros2/src/mowgli_behavior`: `precision_coverage_support.hpp`,
  `gnss_status_utils.hpp`, `coverage_nodes.cpp`).
- **Localization guard.** Accuracy worse than 0.30 m for 3 s stops the robot;
  better than 0.15 m for 2 s resumes it. GNSS status older than 5 s also
  stops it (`localization_health.hpp`, `behavior_tree_node.cpp`). Homing,
  docking and manual modes are exempt.
- **No age limit of its own.** MowgliNext does not act on correction age.
  `GnssStatus.correction_age_s` is filled only for Unicore receivers. What
  matters is whether the receiver keeps reporting Fixed with good accuracy.
- **Receiver age limits.**
  - ZED-F9P: uses corrections up to 60 s old by default
    (`CFG-NAVSPG-CONSTR_DGNSSTO`).
  - Universal GNSS's Unicore profile: sets `RTK TIMEOUT 120`. The UM982
    factory default is 600 s.
  - Leave these as they are. Lowering them hurts; raising them gains nothing
    for 2–5 s intervals.
- **Content.**
  - Complete epochs, with one MSM type per constellation. The robot service
    drops incomplete ones before they reach the receiver.
  - 1005/1006 with the same station ID (every 10–20 s is enough).
  - 1230 or 1033 if GLONASS is sent.
  - Universal GNSS's correction monitor counts a station position once seen
    (`rtcm_correction_monitor.cpp`).

**Settings to change when the interval is longer than 1 s**

- `rtcm_forwarding_activity_timeout_s` in Universal GNSS reports forwarding
  as stale after 5 s without a frame (`receiver_node.cpp`). Set it to about
  three intervals (15 s at 5 s), or the diagnostic will flap.

**Limits in this link today**

- **Source age.** The link drops RTCM older than 1 s at the source
  (`RTCM_TRANSPORT_TTL_MS` in `tools/lora_usb/application.py`, enforced in
  `host/mowgli_lora/service.py` and `mowgli_ros.py`).
- **Reassembly.** A fragmented frame must reassemble within 0.6 s
  (`REASSEMBLY_TIMEOUT_S`).
- **Epoch gate.** An epoch's MSMs wait for its last one. The whole epoch must
  arrive before its oldest MSM is 1 s old from its source time, or it is
  dropped. The wait adds the epoch's time on air, a few hundred milliseconds,
  to the age of all but the last MSM; the receiver's reported correction age
  includes it.
- **Effect on the profiles.**
  - Band O at SF5/BW125 sends a capped epoch in about 0.4 s, with one
    fragment per frame, so it fits.
  - The slow band P profiles (SF7/SF8 at BW125) take 1–2.5 s per epoch
    burst. Their later frames would be dropped as stale, and with the epoch
    gate their whole epochs, so those profiles need a longer,
    profile-dependent age limit.

## Hardware proof still required

Publishing a valid `RtcmFrame` proves only the software ingress. Final HIL
must also show Universal GNSS forwarding diagnostics, bytes reaching the
configured receiver transport, and the receiver actually using corrections.

The command and telemetry path is tested only with fake executors, fake ROS
nodes and a simulated radio. It has not run against a real robot; behaviour
of `HighLevelControl` on a mower, adapter QoS against live publishers, and
command latency over the air remain to be shown.
