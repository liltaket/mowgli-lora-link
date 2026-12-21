# Hardware-in-the-loop runbook (band P)

Use this when the two radios are attached again. It proves, in order: the
band-P image runs and reports its profile, the link is clean at a short
distance, the real base output fits the channel after filtering, the services
survive hours, the range is known for the real mounting, and the rover gets
RTK from the reduced content. Every step gives the command, the expected
output, the pass criterion and what to record in
[TEST_RESULTS.md](TEST_RESULTS.md).

Rules for the whole procedure:

- Attach an antenna to each radio before it is powered. Never transmit into an
  open RF port.
- Run on band-P firmware only (INFO `profile_id` 2 or 3). Profile 1 is the
  unlawful-for-continuous-use 868.3 MHz bench profile: the tools refuse long
  runs on it. Software evidence here does not replace measuring e.r.p., 99 %
  OBW and the band-edge mask (see
  [RF_COMPLIANCE_ASSESSMENT.md](RF_COMPLIANCE_ASSESSMENT.md)); do that before
  any claim of compliance.
- Keep software, bench, soak, range and field results separate in TEST_RESULTS.md and
  never upgrade one kind of evidence to another.
- Do not record serial numbers, device IDs, port names, home addresses or
  exact coordinates. Publish only reviewed, anonymised summaries.
- Stop immediately if a modem reports `radio_ready` 0, if either host loses
  the USB device repeatedly, or if the radio gets hot.

Prerequisites: both modem boards, both antennas, two USB data cables, the
base GNSS receiver reachable over TCP or serial, a robot-side host, the
repository installed (`pip install .` into a venv) and PlatformIO available as
in [firmware/lora_radio/README.md](../firmware/lora_radio/README.md).

## 0. Software checks, no radio

```bash
python3 -m unittest discover -v
ruff check host tools && ruff format --check host tools
```

Expected: all tests pass, ruff is clean. Pass: both. Record: commit hash only.

## 1. Identify the two boards

```bash
ls -l /dev/serial/by-id/
```

Expected: two Espressif XIAO ESP32S3 entries. Unplug one at a time to label
them `BASE_PORT` and `ROBOT_PORT` (always use the `/dev/serial/by-id/...`
paths, not `ttyACM*`). Also identify the GNSS receiver's RTCM output (TCP port
or serial device).

Pass: two distinct stable paths, labelled. Record: "two boards identified"
(no identifiers).

## 2. Build and flash the band-P image

```bash
cd firmware/lora_radio
uvx --with intelhex platformio run -e modem            # profile 2: SF5/BW250 (default)
uvx --with intelhex platformio run -e modem_range      # profile 3: SF6/BW250 (range option)
uvx --with intelhex platformio run -e modem -t upload --upload-port <BASE_PORT>
uvx --with intelhex platformio run -e modem -t upload --upload-port <ROBOT_PORT>
cd ../..
```

Flash the same image to both boards. Flash `modem_range` only for the SF6
comparison in step 8; both ends must then run the same environment.

Verify what each modem reports (no radio transmission):

```bash
python3 - <<'EOF'
from tools.lora_usb import profiles
from tools.lora_usb.client import ModemClient
for port in ("<BASE_PORT>", "<ROBOT_PORT>"):
    client = ModemClient(port)
    client.hello()
    print(port.rsplit("/", 1)[-1][:12], profiles.describe(profiles.profile_id_from_info(client.info)))
    client.close()
EOF
```

Expected: `band P 869.85 MHz SF5/BW250` twice (or `SF6/BW250` for `modem_range`).
Pass: both boards report the same band-P profile. If one says `legacy`, the
upload failed: stop. Record: environment name, the firmware binary SHA-256
(from `.pio/build/<env>/firmware.bin`), reported profile.

## 3. Short-distance bench

Boards 1 to 2 m apart, antennas attached, away from the computer.

```bash
python3 -m tools.lora_usb.range_probe both \
  --tx-port <BASE_PORT> --rx-port <ROBOT_PORT> \
  --duration-s 300 --rate-hz 2 --report reports/bench-short.json
```

Expected: the status line every 10 s with `per=0.0%`, and a final JSON with
`rx.per` 0.0, `rx.received` 600, `tx.failed` 0, `tx.timeouts` 0. RSSI
between about -70 and -30 dBm and SNR above 10 dB at 1 to 2 m. Strong signals
at very short distance are normal; if RSSI is above -20 dBm move the boards
further apart.

Pass: PER 0 over 600 packets, no modem errors, `max_schedule_lateness_s` below
0.2. Record: profile, packets, PER, RSSI/SNR p5/p50/p95, `noise_floor_dbm`
p50 (this is the reference for step 8).

Then check the existing bench for protocol regressions:

```bash
python3 -m tools.lora_usb.bench --base-port <BASE_PORT> --robot-port <ROBOT_PORT> \
  --count 20 --interval 1.0
```

Pass: 20/20 each way. Record: the counts.

## 4. Record a real base capture

```bash
mkdir -p captures
timeout 1800 nc <GNSS_HOST> <GNSS_PORT> | mowgli-lora-rtcm-record captures/base-live.mlr
mowgli-lora-rtcm-inspect --recording captures/base-live.mlr
```

Run it for at least 30 minutes, in open sky, with the receiver at its normal
output configuration. Expected: JSON with `message_types` (the 2026-09 capture
had 14 types: 1005, 1019, 1020, 1042, 1044, 1045, 1046, 1077, 1087, 1097, 1107,
1117, 1127, 1230), `crc_failures` 0 and `average_bytes_per_second` near 2,100
for an unconfigured receiver. If the receiver can output MSM4 and drop
ephemerides, also take `captures/base-msm4.mlr` with that configuration.

Pass: `crc_failures` 0, a stable rate, every expected type present.
Record: type list, frames, bytes/s average and peak, the receiver's output
configuration. Never present a synthetic fixture as a capture.

## 5. Airtime of the real capture, with and without the filter

```bash
python3 -m tools.lora_usb.rf_budget --rtcm-recording captures/base-live.mlr --plan p-bw250
python3 -m tools.lora_usb.rf_budget --rtcm-recording captures/base-live.mlr --plan p-bw250 --filter msm4
python3 -m tools.lora_usb.rf_budget --rtcm-recording captures/base-live.mlr --plan p-sf6-bw250 --filter msm4
```

Expected for a receiver with the 2026-09 output: about 88 % base airtime and
over 100 % transaction utilisation without the filter. If the receiver sends
MSM7 only, the filter run reports that the MSM7 fallback is active (about
63 % shared occupancy and 75 % transactions with four constellations, which
fails the criteria below); if it sends MSM4 as well, about 36 %.

Pass: with the filter, shared channel occupancy at or below 60 % and
transaction utilisation at or below 70 % (the report prints `usable`).
Otherwise: thin the content (`--scenario` models in `--list-scenarios`) before
continuing. Record: bytes/s before and after, base airtime, shared occupancy,
transaction utilisation, any fallback constellations.

## 6. Live service check with the filter

Use the example configs: base `host/config/base.example.yaml` (filter
`msm4`, adjust the device path and the RTCM input) and
`host/config/robot.example.yaml`. Run on the two hosts, or on one host with
two terminals.

```bash
mowgli-lora-base --config /etc/mowgli-lora/base.yaml &
mowgli-lora-robot --config /etc/mowgli-lora/robot.yaml &
sleep 60
curl -s http://127.0.0.1:9608/healthz
curl -s http://127.0.0.1:9608/metrics | grep -E 'rtcm_filter|rtcm_epoch|lora_application'
curl -s http://127.0.0.1:9609/metrics | grep -E 'rtcm_frames_delivered|reassembly|rtcm_epoch_gate'
curl -s http://127.0.0.1:9609/healthz
```

Expected: `/healthz` shows `"status": "ok"` and a `rtcm_filter` object with
`preset: msm4` and an empty `fallback_constellations`. No `warnings`. In
`/metrics`: `rtcm_filter_dropped_type_1019` (and the other ephemerides) growing,
`rtcm_filter_forwarded_bytes_per_second` about 1,000 (MSM4 four
constellations), `rtcm_epoch_bursts` rising once per epoch and
`rtcm_epoch_burst_last_duration_ms` small. On the robot,
`rtcm_epoch_gate_epochs_released` rises once per epoch,
`rtcm_epoch_gate_expected_constellations` is 4, `rtcm_epoch_gate_epochs_dropped`
stays near zero on a bench link, and its `/healthz` has no
`rtcm_epoch_gate_blocking` warning.

Pass: status ok, forwarded rate within 15 % of the step 5 prediction, no
reassembly timeouts at the robot. If a `rtcm_filter_msm7_fallback` warning
shows, the receiver has no MSM4 for that constellation: record it and either
reconfigure the receiver or accept the higher occupancy deliberately.
Record: forwarded bytes/s, burst duration (last and max), the robot's
released and dropped epochs by reason and `rtcm_epoch_gate_hold_max_ms`, any
warning.

## 7. Soak: 1 hour, then 24 hours

Stop the two services first (the soak opens both modems itself; both modems
must be on this host).

```bash
mowgli-lora-soak --base-port <BASE_PORT> --robot-port <ROBOT_PORT> \
  --recording captures/base-live.mlr --filter msm4 \
  --duration-s 3600 --report reports/soak-1h.json
```

Expected: exit code 0 and one JSON line with `"pass": true`. The report file
(rewritten every 10 minutes while running) has `delivery.delivery_ratio`,
`loss_bursts.longest_frames`, `per_type` completeness per epoch,
`latency_ms` percentiles, `correction_age_ms`, `errors.queue_drops` and
`errors.hard_errors`.

Pass criteria (defaults, adjustable with `--min-delivery-ratio`,
`--max-loss-burst-frames`, `--max-latency-p99-ms`): delivery ratio at or above
0.99 of the frames the filter forwards, longest loss burst at most 5 frames,
p99 latency at most 1,000 ms, and zero modem errors, response timeouts,
uncertain or failed transmissions, event drops and reassembly conflicts. Look
also at `correction_age_ms.p95` (the rover cares: aim for a few seconds at
most) and `per_type` epoch completeness for 1074/1084/1094/1124 (aim for
at least 0.99).

Only after the 1 hour run passes:

```bash
mowgli-lora-soak --base-port <BASE_PORT> --robot-port <ROBOT_PORT> \
  --recording captures/base-live.mlr --filter msm4 \
  --duration-s 86400 --report reports/soak-24h.json
```

Run it in `tmux` or as a transient systemd unit and keep the machine awake. If
it stops early, the last checkpoint is in the report file with `"final":
false` (never counted as a pass).

Record: duration, recording used (describe, do not attach identifiers), filter,
delivery ratio, longest burst, latency p50/p95/p99, correction age p50/p95,
queue drops, hard errors, and any USB reconnects. A failed run stays in
TEST_RESULTS.md with its numbers.

## 8. Range walk test

Mount the base antenna where it will really be, and set up the robot side
as it will be carried or mounted. `range_probe` needs exclusive use of each
modem, so stop the services. Use the rover's GNSS receiver (or any receiver
with a good fix) for the walker's position, as NMEA over serial or TCP.

Base side (transmit; choose a duration longer than the walk):

```bash
python3 -m tools.lora_usb.range_probe tx --port <BASE_PORT> \
  --duration-s 3600 --rate-hz 2
```

Walker side:

```bash
python3 -m tools.lora_usb.range_probe rx --port <ROBOT_PORT> \
  --nmea tcp:127.0.0.1:<NMEA_PORT> --reference <BASE_LAT>,<BASE_LON> \
  --duration-s 3700 --csv reports/walk.csv --report reports/walk.json
```

(`--nmea /dev/serial/by-id/<GNSS>@115200` for a serial receiver.) Walk away
from the base along the working-area edges in straight legs, pausing 30 s at
about every 25 m; log obstacles and the mower or antenna orientation by hand.
Repeat with the mower running, and with `modem_range` (SF6) if SF5 is short.

Expected: a per-packet CSV with latitude, longitude and distance, and a JSON
report whose `distance_bins` list PER and median RSSI/SNR per 25 m, plus
`rx.longest_loss_burst`, rolling PER and `noise_floor_dbm`.

Pass: define the target before walking, for example "PER below 5 % and no loss
burst above 10 packets out to the farthest working point, at that point
p5 SNR above -2 dB for SF5/BW250". Compare the loss onset in `distance_bins` with the
`rf_budget --range` prediction for the real heights and antennas (see
[ANTENNA_AND_RANGE.md](ANTENNA_AND_RANGE.md)). If it fails, change one thing
(height, antenna, cable, mount, SF) and repeat the same walk. Compare
`noise_floor_dbm` with the bench reference from step 3: a rise with the
motors running is a mounting problem. Record: base and robot antenna heights
and types, cable lengths, SF, weather, conditions, the distance at which PER
exceeds 5 %, and the margin at the farthest working point.

## 9. Rover RTK checks: time to fix, fix retention, correction age

Run the live services (step 6) with the robot output feeding the rover
receiver (directly, or through `mowgli-lora-mowgli-rtcm` as in
[host/README.md](../host/README.md)), at the real working area with the
mower in its normal state (motors running for part of the test). Log the
rover's GGA/GST (fix quality, number of satellites, age of differential data).

Do the following once with the MSM4 filter (`preset: msm4`) and once with
unfiltered MSM7 (`preset: none`), the same hour of day if possible, because
the satellite geometry differs between runs:

1. Time to fix. Restart the rover's RTK engine (hot start) at least 10 times,
   each time wait for fix quality 4 (RTK fixed) and record the seconds.
2. Fix retention. Over 30 minutes while mowing or moving, record the fraction of
   epochs in fixed, in float, and the number of losses of fix with the time
   to recover each.
3. Correction age. Record the rover's age-of-differential field and, from the
   soak report, `correction_age_ms.p50` and `p95` for the same filter.

Expected: fixes in the same range for both, correction age a second or two,
and fix retention close to MSM7's.

Pass criteria (proposed starting values, adjust with the user's need): median
time to fix with MSM4 no more than 20 % (or 5 s) slower than MSM7; fixed
fraction at least 95 % of the MSM7 value; correction age p95 at most 2 s.
If MSM4 loses clearly on one constellation or band, try
`msm7_fallback_after_s` and per-type overrides, or a thinner
constellation set, before giving up on the diet. Record: both configurations,
the numbers above, satellites and sky view, and the filter state seen in
`/healthz`.

## What the runbook cannot prove

Software results, bench PER and walk-test results do not show regulatory
compliance: e.r.p., occupied bandwidth, band-edge emissions and frequency
stability need RF measurement (compliance assessment, remaining evidence). A
range found in one garden does not transfer to another.
