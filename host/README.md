# Raspberry Pi host services

This package bridges validated RTCM3 bytes through the existing USB/LoRa
modem. It has two roles, selected only by configuration: `base` reads an RTCM3
byte stream and transmits application fragments; `robot` validates/reassembles
them and publishes complete frames to a TCP server. An optional ROS 2 adapter
publishes that TCP stream to MowgliNext's verified Universal GNSS ingress. It
does not implement remote mower control or a safety stop.

Install on each Pi into an isolated environment:

```bash
sudo useradd --system --home /nonexistent --shell /usr/sbin/nologin mowgli || true
sudo apt-get update
sudo apt-get install --yes python3-venv python3-dev
sudo install -d -o root -g mowgli -m 0750 /etc/mowgli-lora
sudo install -d -o "$USER" -g "$USER" -m 0755 /opt/mowgli-lora-link
python3 -m venv /opt/mowgli-lora-link/.venv
/opt/mowgli-lora-link/.venv/bin/pip install .
sudo chown -R root:root /opt/mowgli-lora-link
sudo install -D -m 0644 host/systemd/mowgli-lora-base.service /etc/systemd/system/mowgli-lora-base.service
sudo install -D -m 0644 host/config/base.example.yaml /etc/mowgli-lora/base.yaml
sudo systemctl daemon-reload
sudo systemctl enable --now mowgli-lora-base
```

Run the venv and `pip install .` commands as the normal project user from a
release checkout. The temporary user ownership makes that non-root build
possible; the final `chown` makes the installed runtime root-owned and
read-only to the service. The installed package does not depend on the checkout
being present on `PYTHONPATH`. Keep configuration files owned by root and
readable by the `mowgli` group. The units deliberately retain device access
through `dialout`, network access for the local TCP/ROS bridge, and read-only
access to the OS and application trees.

Use the robot unit/configuration analogously. Before enabling either service,
identify the correct board on that Pi:

```bash
ls -l /dev/serial/by-id/
```

Use the resulting `/dev/serial/by-id/...` path in the configuration. Do not
use unstable `/dev/ttyACM0` names. The service reconnects USB automatically;
an ESP boot-ID change clears pending host state and starts a new session.
The example units add the service user to the normal `dialout` device group.

The base ingress supports `stdin`, client `tcp`, and `serial`. The robot output
is a localhost TCP server, default port 2233. A basic non-ROS end-to-end check
looks like:

```bash
cat capture.rtcm3 | mowgli-lora-base --config /etc/mowgli-lora/base.yaml
nc 127.0.0.1 2233 > robot-output.rtcm3
mowgli-lora-rtcm-inspect robot-output.rtcm3
mowgli-lora-rtcm-compare capture.rtcm3 robot-output.rtcm3
```

TCP and serial inputs reconnect inside the daemon with bounded exponential
backoff. Each successful reopen starts a new input generation: parser state,
queued complete frames, and unsent fragments from the previous source session
are discarded. Source read timestamps travel with queued bytes so scheduler
freshness is measured from actual ingress rather than from when the main loop
eventually consumes them. A serial read timeout is treated as idle, not as a
disconnect.

When launched by systemd, `/healthz` additionally reports `invocation_id` from
the producer's `INVOCATION_ID`, captured once at HTTP server startup. This lets
a local observer compare the endpoint producer with the service invocation.
The optional field is absent outside systemd. It proves process identity, not
fresh corrections or downstream receiver use; the existing readiness checks
remain unchanged.

For a deliberately bounded bench with two directly attached modems, use the
same asynchronous services with generated RTCM3 transport fixtures:

```bash
mowgli-lora-service-bench \
  --base-port <BASE_PORT> --robot-port <ROBOT_PORT> \
  --duration-s 20 --rtcm-hz 0.75 \
  --report reports/physical-pi-service-075hz-20s.json
```

The command refuses durations above 30 seconds and rates above 1 Hz. Its input
is synthetic and must never be described as real GNSS corrections.

## Base RTCM filter

The base can thin the RTCM stream before it is fragmented, so the stream fits
the band-P channel with headroom (the live receiver output needs about 88 %
airtime at SF5/BW250; the `msm4` content about 36 %). It is configured under
`rtcm.filter` and is off (`preset: none`) when the key is absent. The example
config enables it:

```yaml
rtcm:
  filter:
    preset: msm4            # or none
    msm7_fallback: true
    msm7_fallback_after_s: 5
    types:                  # optional per-type overrides
      1005: {min_interval_s: 5}
      1019: {action: forward, min_interval_s: 60}
```

Preset `msm4` forwards MSM4 1074/1084/1094/1124 every epoch; 1005, 1006, 1033
and 1230 at most every 10 s; and drops the ephemerides (1019, 1020, 1042,
1044, 1045, 1046), SBAS/QZSS/NavIC MSMs and every other type. Rate limits use
the source receive time of each frame, and forwarded frames are never
modified. With `msm7_fallback`, a constellation that has had no MSM4 for
`msm7_fallback_after_s` seconds (counted from its first frame at start-up) has
its MSM7 forwarded instead, and the filter switches back as soon as its MSM4
returns. While any fallback is active `/healthz` carries a
`rtcm_filter_msm7_fallback` warning (the status stays `ok`) and
`rtcm_filter_fallback_active` is non-zero, because occupancy rises to about
60 % with four constellations (and host transaction utilisation to roughly
75 %, above the 70 % flag in `rf_budget`; modelled, not measured).

`/healthz` also reports the `rtcm_filter` state. Prometheus names:
`rtcm_filter_forwarded_type_<N>`, `rtcm_filter_dropped_type_<N>`,
`rtcm_filter_dropped_{unwanted,interval,standby}`,
`rtcm_filter_forwarded_bytes_per_second`, `rtcm_filter_fallback_switches`.
`rtcm_frames_ingested` and `rtcm_type_<N>` still count every source frame.

The base also detects the end of each epoch's MSM burst from the header's
multiple-message bit (`rtcm_epoch_bursts`, `rtcm_epoch_burst_last_duration_ms`,
`rtcm_epoch_burst_max_duration_ms`). `host/mowgli_lora/rtcm.py` has the header
parser (`parse_msm_header`, RTCM 10403.x layout) and `EpochTracker`; nothing
transmits on that signal yet. To see what a real capture costs after
filtering, use `python3 -m tools.lora_usb.rf_budget --rtcm-recording FILE
--filter msm4`.

## Soak test (two modems on one host)

`mowgli-lora-soak` replays an MLR1 capture in a loop through the real base and
robot services and writes a JSON report with delivery ratio, loss bursts,
per-type completeness per epoch, end-to-end latency, correction age at the
robot output, queue drops and modem errors:

```bash
mowgli-lora-soak --base-port <BASE_PORT> --robot-port <ROBOT_PORT> \
  --recording capture.mlr --filter msm4 --duration-s 3600 \
  --report reports/soak-1h.json
```

It reads each modem's `profile_id` first. The legacy 868.3 MHz profile 1 keeps
the 30 s / 1 Hz limits; they are lifted only for band-P profiles 2 and 3, and
unknown profiles are refused. `--synthetic` uses transport-valid fixtures, not
real corrections. The report is rewritten every `--checkpoint-s` seconds; only
a finished run can pass. The step-by-step procedure is in
[`docs/HIL_RUNBOOK.md`](../docs/HIL_RUNBOOK.md).

`mowgli-lora-rtcm-record` reads raw RTCM3 from stdin and stores only validated
frames with their arrival timestamps in the `MLR1` format. `mowgli-lora-rtcm-replay`
preserves timings by default; use `--speed 10` for acceleration and
`--drop-every N` for deterministic loss. Never label a synthetic fixture as a
real correction capture. `mowgli-lora-rtcm-inspect` emits one JSON object with
frame/type/size/CRC statistics. MLR1 captures additionally report duration and
average/peak bytes per second; raw streams explicitly report timing as
unavailable.
`mowgli-lora-rtcm-compare` exits nonzero unless both validated streams contain
the same complete frames in byte-exact order, and reports missing/unexpected
frame counts plus the delivery ratio as JSON.

On the robot, first verify the TCP stream independently. When the current
Mowgli ROS 2 environment and `universal_gnss_msgs` are available, publish the
same validated stream to the receiver ingress with:

```bash
source /opt/ros/$ROS_DISTRO/setup.bash
source /path/to/mowgli/install/setup.bash
mowgli-lora-mowgli-rtcm \
  --host 127.0.0.1 --port 2233 \
  --topic /universal_gnss_receiver/rtcm
```

The bridge uses reliable keep-last-50 QoS and preserves each complete RTCM3
frame byte-for-byte. Public `/rtcm` is an observation mirror, not the receiver
ingress. See [`docs/MOWGLI_INTEGRATION.md`](../docs/MOWGLI_INTEGRATION.md).

The supplied systemd ROS adapter needs ROS and the message package on the host.
Running MowgliNext in containers does not install those host dependencies.
Keep using the generic TCP modem service until the ROS adapter runtime is
explicitly provisioned; no receiver, motion or blade settings are changed here.

For normal robot boot, install `host/systemd/mowgli-lora-mowgli-rtcm.service`
and copy `host/config/mowgli-ros.example.env` to
`/etc/mowgli-lora/mowgli-ros.env`, adjusting the two setup paths. Then enable
both units once:

```bash
sudo systemctl enable --now \
  mowgli-lora-robot mowgli-lora-mowgli-rtcm
```

Metrics are local HTTP endpoints: `/metrics` is Prometheus text and `/healthz`
is JSON. The base default is `127.0.0.1:9608`, robot `127.0.0.1:9609`.
Examples include USB/air stages, RTCM parser errors, reassembly expiry, stale
queue drops, message types, bytes and output deliveries. Slow TCP readers have
frame-aware, byte-, count-, and freshness-bounded per-client queues and are
dropped with explicit metrics rather than receiving old corrections or
blocking other readers. The server also caps concurrent clients at 16 and
rejects excess connections. The client must reconnect after such a drop.

`/healthz` returns HTTP 200 with `status: ok` only when the modem is connected,
the USB handshake is complete, and the firmware reports its radio ready. The
base additionally requires its RTCM source to be connected. A temporary source
outage therefore returns HTTP 503 with `status: degraded` while the process
stays alive and reconnects. `/metrics` remains HTTP 200 independently.

The modem's radio profile is guarded. The service keeps `INFO.profile_id` and,
when the modem advertises it, fetches `RADIO_CONFIG` once per session. Set
`radio.allowed_profiles` in the YAML configuration (default `[2, 3]`, the band-P
profiles). If the connected modem reports another profile, for example id 1
from the retired 868.3 MHz firmware, the service sends nothing, `/healthz`
returns HTTP 503 with `reason: radio_profile_not_allowed`, and the counter
`radio_profile_not_allowed` increases. Gauges `modem_profile_id`,
`modem_profile_blocked`, `radio_frequency_hz`, `radio_bandwidth_hz`,
`radio_spreading_factor`, `radio_tx_power_dbm`, `radio_antenna_gain_cdbi`,
`radio_cable_loss_cdb` and `radio_erp_cdbm` (hundredths of dBm, computed by the
firmware from declared values, not measured) expose the active configuration.

Metrics such as `usb_reconnects`, `rtcm_frames_ingested`, parser failures, and
source connect/disconnect events are cumulative counters. Current-state values
such as `modem_connected`, `modem_handshake_complete`, `modem_radio_ready`,
`rtcm_source_connected`, queue depths, oldest queued age, and source last-data
age are gauges. All exported Prometheus names have the `mowgli_lora_` prefix.
Diagnostics polling is idle-only and is deferred during both pending RTCM work
and recent radio receive activity.

A missing `RADIO_TX_RESULT` after the bounded host deadline is an uncertain
outcome: the packet may already have gone over the air. The service never
retransmits it automatically. It abandons the remaining fragments of that RTCM
frame, continues with later fresh corrections, and keeps a small expiring
correlation set so a late terminal response is measured without completing or
disturbing a newer send.

The optional ROS bridge applies the same RTCM freshness deadline and discards
queued corrections across a robot-side TCP reconnect. Its systemd unit uses
`/run/mowgli-lora` for ROS logs so the service remains writable where required
while `ProtectSystem=strict` is active.

Set `logging.level` in the configuration to a standard Python level such as
`INFO` or `DEBUG`. View service logs via `journalctl -u mowgli-lora-base -f` or
`journalctl -u mowgli-lora-robot -f`.

## Safety and current limit

The modem protocol remains unauthenticated. This package only carries RTCM3;
it intentionally does not turn the prototype STOP message into mower control.
The nominal-rate failure is now traced to one stale synchronous correlation
plus offered load above the current packet transaction capacity. The new
service uses asynchronous RX and a strict one-command USB window. A bounded
20-second table-top run at 0.75 synthetic epochs per second delivered 62/62
RTCM3 frames byte-exactly, but it does not turn the failed physical 1 Hz result
into a pass. Use long physical tests only at the documented low-duty profile.
Continuous operation still requires the separate RF design and compliance work
in `docs/SECURITY_AND_EU868.md`.
