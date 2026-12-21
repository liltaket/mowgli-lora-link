# Raspberry Pi host services

This package bridges validated RTCM3 bytes through the existing USB/LoRa
modem. It has two roles, selected only by configuration: `base` reads an RTCM3
byte stream and transmits application fragments; `robot` validates/reassembles
them and publishes complete frames to a TCP server, MSM observations only as
[complete epochs](#robot-epoch-gate). An optional ROS 2 adapter
publishes that TCP stream to MowgliNext's verified Universal GNSS ingress.
Optional [authenticated high-level commands and telemetry](#authenticated-high-level-commands-and-telemetry)
are off by default. Nothing here is a safety stop.

On the base, `mowgli-base-station` (`host/mowgli_base`) owns the GNSS
receiver and feeds `mowgli-lora-base` on `127.0.0.1:2101`; it also serves a
status page. See [docs/BASE_STATION.md](../docs/BASE_STATION.md).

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

Preset `msm4` forwards MSM4 1074/1084/1094/1124 every epoch; 1005, 1006 and
1230 at most every 2 s; 1033 at most every 10 s; and drops the ephemerides
(1019, 1020, 1042, 1044, 1045, 1046), SBAS/QZSS/NavIC MSMs and every other
type. The rover attempts no ambiguity fix before it has the station position,
and fixes GLONASS ambiguities only with 1230 or 1033, so sending those every
2 s instead of every 10 s shortens a cold start by about 4 s on average, for
1.7 points of base airtime on band P SF5/BW250. Rate limits use the source
receive time of each frame; a frame up to 10 % of its interval early (at most
0.5 s) still counts as on time, so a source that sends at exactly the
interval does not lose every other frame to timing jitter. The preset forwards frames unchanged,
except that it keeps each epoch's end mark when the MSM that carried it is one
it drops, for example an MSM7 sent after the MSM4s (see the end mark under
[thinning](#thinning-for-lower-capacity-radio-profiles)). With `msm7_fallback`, a constellation that has had no MSM4 for
`msm7_fallback_after_s` seconds (counted from its first frame at start-up) has
its MSM7 forwarded instead, and the filter switches back as soon as its MSM4
returns. While any fallback is active `/healthz` carries a
`rtcm_filter_msm7_fallback` warning (the status stays `ok`) and
`rtcm_filter_fallback_active` is non-zero, because shared occupancy rises to
about 63 % with four constellations (above the 60 % planning ceiling) and
host transaction utilisation to roughly 75 % (above the 70 % flag in
`rf_budget`; modelled, not measured).

If the source keeps sending but the filter forwards nothing for 10 s (for
example a receiver that emits only MSM5/MSM6 or ephemerides), `/healthz`
returns 503 with the failed check `rtcm_forwarding`, a `rtcm_filter_starved`
warning, and the gauge `rtcm_filter_starved` set to 1. Per-type overrides
need a preset; `preset: none` forwards everything and rejects `types`.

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

### Thinning for lower-capacity radio profiles

A preset can be cut down further. All four settings are off by default and
need a preset. Any of them also returns 1005, 1006 and 1230 to every 10 s,
because a thinned profile (band O) has no room for them every 2 s; a per-type
`min_interval_s` still overrides that:

```yaml
rtcm:
  filter:
    preset: msm4
    epoch_interval_s: 3
    constellations: [GPS, Galileo, BeiDou]
    signals:
      GPS: [1C, 2W, 2L]
      Galileo: [1C, 7Q]
      BeiDou: [2I, 7I]
    max_satellites: 8          # or per constellation: {GPS: 10, BeiDou: 8}
```

- **`epoch_interval_s`** (at most 10, a divisor of one day) forwards an MSM
  epoch only when its GNSS time is a multiple of it, within 10 ms. All
  constellations of an epoch are kept or dropped together. GLONASS times are
  converted with GPS − UTC = 18 s, which a new leap second would change. Other
  messages keep their own `min_interval_s`. Do not use `min_interval_s` on MSM
  types to thin epochs: it is timed on arrival and can split one.
- **`constellations`** drops the MSMs of every other constellation. Without
  GLONASS, 1230 is of no use: add `types: {1230: {action: drop}}`.
- **`signals`** keeps the listed signals, as RINEX codes or MSM signal IDs
  (1..32); a constellation that is not listed keeps all of its signals. List
  every code your receiver may send for a band: a signal that is not listed is
  removed, and a constellation left with none disappears
  (`rtcm_filter_dropped_empty`).
- **`max_satellites`** keeps the satellites with the highest mean C/N0 over the
  kept signals. The choice is made anew each epoch, so satellites close to the
  cap can alternate; check fix stability on the rover.

`signals` and `max_satellites` re-encode MSM4 and MSM7 with a new length and
CRC. A frame is rewritten only when something is removed from it, the header
is preserved, and every kept value is copied bit for bit. Other MSM levels
pass unchanged (`rtcm_filter_unshaped_frames`).

The rover, the robot's uplink window and the robot's
[epoch gate](#robot-epoch-gate) need to know when an epoch is complete. If
any filter setting, the preset alone included, drops the MSM that ends the
receiver's epoch (multiple-message bit clear; often BeiDou, sent
last, or an MSM7 or QZSS MSM after the MSM4s), the base clears that bit on the
last MSM it kept for the epoch, provided that frame is still waiting in the queue. That
costs nothing on air, and with a typical receiver's order (GPS, GLONASS,
Galileo, BeiDou) and a GPS + Galileo diet the Galileo frame is still queued
behind GPS. Otherwise an MSM with no satellites is sent in its place: 28
bytes, one more short packet per epoch, about 23 ms at SF5/BW250, or roughly a
fifth on top of a GPS + Galileo diet. The offline sizing below always counts
that empty MSM, so it is an upper bound. pyrtcm parses both and RTKLIB's
decoder source accepts them; no GNSS receiver has been tested with either, or
with re-encoded frames.

Metrics: `rtcm_filter_decimated_epochs`, `rtcm_filter_reencoded_frames`,
`rtcm_filter_dropped_satellites`, `rtcm_filter_dropped_cells`,
`rtcm_filter_epoch_end_bits_cleared`, `rtcm_filter_epoch_end_frames` and
`rtcm_filter_dropped_{constellation,decimated,empty}`. The starvation window
grows by `epoch_interval_s`, and with any of these settings MSMs that arrive
while no observation goes out also count as starved.

To size a diet, record the real receiver, then apply a copy of the base
configuration to the recording with the same code the base runs:

```bash
timeout 1800 nc <GNSS_HOST> <GNSS_PORT> | mowgli-lora-rtcm-record base.mlr
python3 -m tools.lora_usb.rf_budget --rtcm-recording base.mlr \
  --filter-config base.yaml --plan p-sf6-bw250
```

The report gives the RTCM rate before and after, and the airtime for the plan.
There are no plans for SF7/SF8 or band O: multiply the rate by
`epoch_interval_s` and compare the bytes per epoch with the diets in
[the range options study](../docs/research/RANGE_OPTIONS.md#what-the-corrections-weigh).

## Robot epoch gate

The robot publishes MSM observations only as complete epochs, on every output
(the TCP server and so the ROS adapter). It is on by default; to switch it
off:

```yaml
rtcm:
  epoch_gate:
    enabled: false
```

Each RTCM frame crosses the radio as its own message, so a loss removes one
constellation from an epoch. In the
[RTK simulation](../docs/research/RTK_CORRECTION_SIM.md#lost-constellation-packets)
such partial epochs were the one harmful kind of loss: at 2.8 km with 5 s
epochs, losing each constellation's packet with 30 % probability lowered the
fix rate to 83.8 % and gave 1.5 % wrong single-epoch fixes, while dropping
every incomplete epoch (66 % of epochs) kept 98.9 % fix and gave no wrong fix.
Blade-on mowing runs on RTK Fixed, so a wrong fix is worse than a lost epoch.

- **Holding.** MSMs are held per epoch (station ID and GPS time of day). The
  MSM with the multiple-message bit clear, the end mark, releases the held
  frames together, in arrival order, if the epoch is complete; otherwise all
  of them are dropped. Other messages (1005, 1006, 1033, 1230, ...) and MSMs
  whose header cannot be parsed pass at once and are never held.
- **Incomplete** means: an MSM of another epoch arrived before the end mark
  (`next_epoch`); no end mark before the oldest held frame is 1 s old from its
  source time, the link's `RTCM_TRANSPORT_TTL_MS` (`timeout`, or `stale` when
  the end mark comes too late); a hole in the base's message IDs between the
  epoch's first MSM and its end mark (`gap`); an expected constellation has no
  MSM with satellites (`missing_constellation`); or a loss just before the
  epoch cannot be ruled out because no whole epoch has been seen since the
  robot started (`startup`). An MSM of an epoch already released or dropped is
  dropped too.
- **Message IDs.** The base numbers every message it transmits, RTCM and
  commands, so a frame lost on air leaves a hole in the IDs the robot
  receives. A hole inside an epoch drops it without any history. A hole just
  before an epoch is ambiguous, and the expected constellations decide.
- **Expected constellations.** A constellation is expected as soon as an MSM
  with satellites arrives for it; empty MSMs (the base's end mark) do not
  count. It stops being expected after it is missing from 5 consecutive
  gap-free epochs, that is with the end mark received and no hole in the IDs
  from the frame before the epoch through its end mark. Loss on air always
  leaves a hole, so it never removes a constellation, at any loss rate. When
  the base stops sending one (a configuration change, or the receiver lost
  it), four epochs are dropped (4 s at 1 Hz, 20 s at a 5 s interval) and the
  fifth goes out without it. Frames the base itself drops before numbering
  them (a stale or full queue) leave no hole: if they hit one constellation
  independently 30 % of the time, five misses in a row happen in about
  0.24 % of gap-free epochs, and the constellation is expected again from its
  next MSM. A constellation the base sends in some epochs only makes the gate
  drop the epochs without it.
- **Latency and freshness.** Every MSM except the end mark waits for the rest
  of its epoch: the epoch's time on air, a few hundred milliseconds. The
  receiver derives the correction age from the epoch time, so the age it
  reports includes the hold. No frame is released 1 s or more after its source
  time, the limit the link already applies; such an epoch is dropped whole.
- **Uplink window.** The robot's uplink window still sees each frame when it
  completes on air, whether the gate releases its epoch or not.

The base keeps each epoch's end mark when its filter drops the MSM that
carried it (see [the base filter](#thinning-for-lower-capacity-radio-profiles)).
A source that never clears the bit gets no MSM through the gate; after 20
dropped epochs in a row `/healthz` carries a `rtcm_epoch_gate_blocking`
warning naming the reasons (the status stays `ok`).

Metrics: `rtcm_epoch_gate_enabled`, `rtcm_epoch_gate_epochs_released`,
`rtcm_epoch_gate_frames_released`, `rtcm_epoch_gate_epochs_dropped`,
`rtcm_epoch_gate_epochs_dropped_{next_epoch,timeout,stale,gap,missing_constellation,startup}`,
`rtcm_epoch_gate_frames_dropped`, `rtcm_epoch_gate_frames_late`,
`rtcm_epoch_gate_frames_unparsed`, `rtcm_epoch_gate_hold_ms_total` (divided by
the released epochs, the mean hold of an epoch's first MSM),
`rtcm_epoch_gate_hold_last_ms`, `rtcm_epoch_gate_hold_max_ms`,
`rtcm_epoch_gate_constellations_added` and `_removed`, and the gauges
`rtcm_epoch_gate_held_frames` and `rtcm_epoch_gate_expected_constellations`.
`/healthz` shows `rtcm_epoch_gate` with the expected constellations.
`rtcm_frames_completed` counts every reassembled frame; `rtcm_frames_delivered`
and `rtcm_output_bytes` count what reached the output.

The soak and the service bench below measure the link itself and run the robot
without the gate. No GNSS receiver has received the gated stream yet.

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
the 30 s / 1 Hz limits; they are lifted only for profiles 2, 3 and 5, and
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

The 2.4 GHz profile 5 (`modem_2g4`) must be allowed explicitly
(`allowed_profiles: [5]`) and needs the thinned filter in
[BASE_STATION.md](../docs/BASE_STATION.md#optional-the-24-ghz-lane).

The band O profile 4 (`modem_band_o`) must be allowed explicitly
(`allowed_profiles: [4]`). A modem that reports profile 4 without the
`AIRTIME_GOVERNOR` capability is never used, whatever the configuration
(`radio_profile_governor_missing`). For a governed modem the service polls
`GET_AIRTIME` on an idle link every 5 s and exports `modem_airtime_budget_ms`,
`modem_airtime_used_ms`, `modem_airtime_remaining_ms`,
`modem_airtime_warmup_remaining_ms`, `modem_airtime_limit_ms`,
`modem_airtime_refused`, `modem_airtime_overruns` and
`modem_airtime_charged_total_ms`, and, from a modem that reports its airtime
ledger, `modem_airtime_ledger_state` (0 no record, 1 restored, 2 rejected),
`modem_airtime_ledger_reservation_ms`, `modem_airtime_ledger_writes` and
`modem_airtime_ledger_write_failures`; `/v1/status` carries the budget, used
and remaining airtime. When the modem refuses a send with `AIRTIME_EXHAUSTED`, the
service counts `radio_send_airtime_refused`, treats that payload as not sent,
keeps the session and the modem healthy, and sends nothing for the retry time
the modem reports, at most 5 s (`modem_airtime_hold`). After a reset the
modem restores the airtime record it last stored in flash, as if no time had
passed, plus a 10 s reservation. Without a usable record (first boot of the
image, erased flash) it transmits nothing for an hour, which shows as
`modem_airtime_warmup_remaining_ms`.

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

## Authenticated high-level commands and telemetry

Off by default. When enabled, the base accepts `stop`, `home` and (only if
allowed on both sides) `start` on its loopback HTTP API and sends them to the
robot protected with OSCORE (RFC 8613). The robot executes only commands that
pass authentication, replay, freshness, target, expiry and allowlist checks,
and only through MowgliNext's `HighLevelControl` service. STOP is a behaviour
request over a lossy radio link, not an emergency stop; local robot safety
remains authoritative. The protocol is described in
[`APPLICATION_PROTOCOL.md`](../docs/lora/APPLICATION_PROTOCOL.md#authenticated-commands)
and the integration in
[`MOWGLI_INTEGRATION.md`](../docs/MOWGLI_INTEGRATION.md#control-boundary).

### Enable

Install the pinned optional dependencies on both Pis (before the `chown`
step above). RTCM-only installs do not need them:

```bash
/opt/mowgli-lora-link/.venv/bin/pip install '.[secure]'
```

Pair once, on the base, as the service user. This writes two context
directories (`0700`, files `0600`) with a new random 256-bit master secret,
an 8-byte salt and distinct sender IDs. The secret is never printed, and an
existing directory is replaced only with `--rotate`:

```bash
sudo install -d -o mowgli -g mowgli -m 0700 /var/lib/mowgli-lora
sudo -u mowgli /opt/mowgli-lora-link/.venv/bin/mowgli-lora-pair \
  --base-dir /var/lib/mowgli-lora/oscore \
  --robot-dir /var/lib/mowgli-lora/robot-export
```

Copy the robot context over SSH without it touching a terminal or another
disk, then delete the local copy:

```bash
ssh robot 'sudo install -d -o mowgli -g mowgli -m 0700 /var/lib/mowgli-lora /var/lib/mowgli-lora/oscore'
for f in settings.json secret.json; do
  sudo cat "/var/lib/mowgli-lora/robot-export/$f" | ssh robot \
    "sudo install -o mowgli -g mowgli -m 0600 /dev/stdin /var/lib/mowgli-lora/oscore/$f"
done
sudo rm -r /var/lib/mowgli-lora/robot-export
```

Never restore, clone or copy a context that has been used: sequence numbers
would repeat under the same key. There is no default key and no radio path
that resets keys.

To replace a key, run `mowgli-lora-pair --rotate` with both paths on the
base. On the robot, stop the service and **replace the whole context
directory**: the old `sequence.json` (replay window) and `peer-sequence.json`
(highest accepted base sequence number) belong to the old key, and if they
stay the robot silently drops every request from the new base context until
its counter passes the old high-water mark.

```bash
ssh robot 'sudo systemctl stop mowgli-lora-robot && sudo rm -r /var/lib/mowgli-lora/oscore && sudo install -d -o mowgli -g mowgli -m 0700 /var/lib/mowgli-lora/oscore'
# then copy settings.json and secret.json exactly as above, and on the robot:
ssh robot 'sudo systemctl start mowgli-lora-robot'
```

Restart the base service afterwards so it loads the new base context.

Then set, on the base and robot respectively:

```yaml
# base.yaml
commands:
  enabled: true
  context_dir: /var/lib/mowgli-lora/oscore
  allow: [stop, home]
  expiry_ms: 4000
```

```yaml
# robot.yaml
commands:
  enabled: true
  context_dir: /var/lib/mowgli-lora/oscore
  allow: [stop, home]        # add start only deliberately
telemetry:
  enabled: true
  interval_s: 2.0
```

and in `/etc/mowgli-lora/mowgli-ros.env` on the robot:

```bash
CONTROL_SOCKET=/run/mowgli-lora-robot/control.sock
```

The robot service creates that `0600` socket and accepts only the same user
(or root). The ROS adapter connects to it, collects telemetry and executes
verified commands; without the adapter, RTCM is unaffected and commands
return `failed_service_call`. The units provide `/var/lib/mowgli-lora`
(`StateDirectory`, `0700`) and `/run/mowgli-lora-robot`. Any context problem
(missing or group-readable files, wrong role, unwritable directory, failed
sequence-number write) disables commands with an error in the journal and
`mowgli_lora_command_context_loaded 0`; a storage failure at runtime latches
commands off until restart.

### Local API

The API shares the base metrics server and is served only when
`metrics.bind` is a loopback address, unless `api.allow_non_loopback: true`
(there is no other authentication, so that exposes robot commands to the
network). Requests must use a loopback `Host` header, and POST bodies must
be `application/json`, at most 1,024 bytes. Unknown values are `null`.

| Request | Response |
| --- | --- |
| `GET /v1/status` | `200 {"modem": {"connected", "radio_ready", "profile_id", "profile_name", "airtime_budget_ms", "airtime_used_ms", "airtime_remaining_ms", "airtime_warmup_remaining_ms"}, "rtcm": {"source_connected", "frames_sent", "bytes_per_s", "last_frame_age_s"}, "robot_link": {"last_rx_age_s", "rssi_dbm", "snr_db"}}`; the airtime fields are `null` unless the modem has an airtime governor |
| `GET /v1/robot/telemetry` | `200 {"available", "age_s", "telemetry": {"battery_mv", "battery_percent", "latitude", "longitude", "speed_m_s", "fix_type", "satellites", "rtcm_age_ms", "state", "emergency"}}` |
| `POST /v1/robot/commands` `{"command": "stop"}` | `202 {"id", "command", "state": "pending"}` |
| `GET /v1/robot/commands/<id>` | `200 {"id", "command", "state", "result", "created_at", "updated_at"}` |

`bytes_per_s` is the RTCM application bytes handed to the modem over the last
second; `frames_sent` counts RTCM frames whose last fragment the modem
reported sent. `fix_type` is one of `no_fix`, `gps_fix`, `rtk_float`,
`rtk_fixed`, `dead_reckoning`, `2d_fix`, `3d_fix`, `dgps`; `state` is the
MowgliNext state name; `age_s` is the sample age including radio delay.
`created_at` and `updated_at` are Unix times. Telemetry is kept for 60 s.

Command states: `pending` (queued or waiting for a robot challenge), `sent`
(at least one attempt handed to the modem), `acked` (result `applied`),
`rejected` (authenticated ACK with any other result), `expired` (no ACK
before the deadline plus 2 s: the outcome is unknown, the robot may have
acted), and `failed` (nothing was transmitted; result `no_challenge`,
`send_failed`, `context_unavailable` or `superseded`). A late authenticated
ACK still moves an `expired` command to `acked` or `rejected`.

Errors are `{"error": ...}`: `403 commands_disabled` (commands off or no
usable context; nothing is transmitted), `400 command_not_allowed`,
`400 invalid_request` (not exactly `{"command": <string>}`, or a chunked
body), `411 length_required`, `413 request_too_large`,
`415 unsupported_media_type`, `403 forbidden_host`, `403 api_loopback_only`,
`404 not_found`, `405 method_not_allowed`, `503 starting`. At most one
command waits behind the active one (a newer request replaces it) and the
last 64 finished commands are kept.

### Test

Without hardware or ROS, the unit tests cover wrong keys, tampering, replay
(also across a robot restart), expiry, stale challenges, sequence-number
persistence, read-only storage, allowlists, idempotent retries, ACK binding,
the HTTP contract, the uplink window and a simulated end-to-end link:

```bash
python -m unittest discover -v
python -m host.mowgli_lora.uplink_sim --epochs 3600
```

On paired hardware, with RTCM flowing:

```bash
curl -s http://127.0.0.1:9608/v1/status
curl -s http://127.0.0.1:9608/v1/robot/telemetry
curl -s -H 'Content-Type: application/json' -d '{"command":"stop"}' \
  http://127.0.0.1:9608/v1/robot/commands
curl -s http://127.0.0.1:9608/v1/robot/commands/<id>
```

Robot metrics such as `mowgli_lora_command_requests_auth_failed`,
`..._replayed`, `..._freshness_unproven`, `..._counter_rollback` and
`mowgli_lora_command_result_<result>` show why a command was or was not
executed.

## Safety and current limit

The modem protocol and RTCM, telemetry and challenge frames are
unauthenticated. Only OSCORE-protected commands, when enabled, reach mower
behaviour; the prototype STOP message is never mapped to mower control.
The nominal-rate failure is now traced to one stale synchronous correlation
plus offered load above the current packet transaction capacity. The new
service uses asynchronous RX and a strict one-command USB window. A bounded
20-second table-top run at 0.75 synthetic epochs per second delivered 62/62
RTCM3 frames byte-exactly, but it does not turn the failed physical 1 Hz result
into a pass. Use long physical tests only at the documented low-duty profile.
Continuous operation still requires the separate RF design and compliance work
in `docs/SECURITY_AND_EU868.md`.
