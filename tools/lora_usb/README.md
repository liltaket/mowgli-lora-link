# LoRa USB modem host tools (prototype)

These tools exercise two identical USB LoRa modems and the versioned
application protocol. They are not base-station, robot, ROS, safety, or
production-control software. The firmware remains symmetric; BASE and ROBOT
are host-side roles.

Install the only external dependency needed for physical serial use:

```sh
python3 -m pip install pyserial
```

Run the bounded bench with the two modem ports:

```sh
python3 -m tools.lora_usb.bench \
  --base-port <BASE_PORT> \
  --robot-port <ROBOT_PORT> \
  --count 10 --interval 2.0
```

Omit `--count` for interactive mode; press Enter to start a two-way exchange
and `q` or `quit` to stop. Each iteration exercises both BASE -> ROBOT -> BASE
and ROBOT -> BASE -> ROBOT with tagged acknowledgements. Output includes
application sequence, RTT, RSSI/SNR, modem counters, and failures. A serial
timeout means the transmission outcome is unknown; the tool does not
automatically resend it.

Each physical tool (`bench`, `mixed_bench --mode physical`, and
`mowgli_lora.service_bench`) prints both modems' radio profile and refuses
anything but the band-P profiles 2 and 3. Modems still running the retired
868.3 MHz firmware report profile 1; pass `--allow-legacy-profile` only for a
short bounded bench run on them, since continuous use there is not lawful.

Run pure protocol tests without hardware or pyserial:

```sh
python3 -m unittest tools.lora_usb.test_protocol -v
```

The recorded physical result and its remaining prototype caveat are in
[`docs/lora/PHASE2_BENCH.md`](../../docs/lora/PHASE2_BENCH.md).

## Mixed application bench

The application-level runner exercises prioritized mock STOP requests,
robot-to-base telemetry, and base-to-robot RTCM3 fragmentation. STOP only
changes the in-memory `StopCache` state. The RTCM generator creates
transport-valid frames with representative message types and sizes; it does
not generate real satellite corrections.

Run a 12-minute event-time capacity simulation of the nominal profile (RTCM
1077, 1087, 1097, and 1127 at 1 Hz; 1005 and 1230 every 10 seconds; telemetry
at 2 Hz):

```sh
python3 -m tools.lora_usb.mixed_bench \
  --mode simulate --profile nominal --duration-s 720 \
  --status-interval 60 --stop-interval 30 \
  --report reports/sim-nominal-720s.json
```

Use `--rtcm-hz RATE` with the nominal simulator to explore lower offered loads.
The flag rejects non-finite/non-positive values and does not apply to the fixed
low-duty profile. A simulated capacity result is not physical or regulatory
proof.

Run deterministic duplicate, reorder, missing-fragment, conflict, CRC, and
recovery checks with:

```sh
python3 -m tools.lora_usb.mixed_bench \
  --fault-test --report reports/fault.json
```

Physical nominal runs are hard-limited to 20 seconds because the current RF
profile has not completed its EU868 channel-access review:

```sh
python3 -m tools.lora_usb.mixed_bench \
  --mode physical --profile nominal --duration-s 15 \
  --base-port <BASE_PORT> --robot-port <ROBOT_PORT>
```

The longer physical profile is hard-limited to 900 seconds. It reduces
telemetry to 0.5 Hz and sends one rotating synthetic observation message every
10 seconds:

```sh
python3 -m tools.lora_usb.mixed_bench \
  --mode physical --profile low-duty --duration-s 600 \
  --base-port <BASE_PORT> --robot-port <ROBOT_PORT>
```

Neither physical mode connects to mower control. JSON reports are ignored by
Git because they include local device identifiers; publish only reviewed,
anonymized summaries.

## RF budget calculator

`rf_budget` computes exact SX126x time-on-air for this link's framing, the
e.r.p. implied by a conducted power and antenna gain, and the fit against the
Swedish 863–870 MHz non-specific SRD bands. It is arithmetic, not a
measurement or a compliance test:

```sh
python3 -m tools.lora_usb.rf_budget                      # live-RTCM model, band-P profile 2 (default plan)
python3 -m tools.lora_usb.rf_budget --all-plans          # every plan, including the legacy ones
python3 -m tools.lora_usb.rf_budget --list-scenarios
python3 -m tools.lora_usb.rf_budget --scenario msm4-4c --plan p-sf6-bw250   # profile 3
python3 -m tools.lora_usb.rf_budget --rtcm-recording base.mlr --antenna-gain-dbi 3
python3 -m tools.lora_usb.rf_budget --rtcm-recording base.mlr --filter msm4  # after the base filter
python3 -m tools.lora_usb.rf_budget --rtcm-recording base.mlr --filter-config base.yaml  # a base config's rtcm.filter
python3 -m tools.lora_usb.rf_budget --polite-access --scenario msm4-4c   # LBT+AFA plan B
python3 -m tools.lora_usb.rf_budget --range --base-height-m 3            # link budget
```

Each transmitter's report shows airtime and host transaction utilisation
(airtime plus about 13 ms of USB/host time per packet, from the measured
72.7 ms transaction p95 at 59.7 ms airtime) and flags anything above 70 %.
`--host-overhead-ms` changes the overhead. With `--range`, `--rx-gain-dbi` and
`--margin-db` model the receive side and the fade margin; transmit antenna gain
is already inside the e.r.p. limit. See
[`docs/ANTENNA_AND_RANGE.md`](../../docs/ANTENNA_AND_RANGE.md).

## Range and link probe

`range_probe` sends sequenced probe packets (default 200 bytes, the size of a
full RTCM fragment) and logs per-packet time, sequence, RSSI, SNR and size on
the receiving side, with rolling PER, RSSI/SNR percentiles, the noise floor
(RSSI minus SNR) and the longest loss burst. It transmits only when the modem
reports band-P profile 2 or 3 and always needs an explicit `--duration-s`;
profile 1 needs `--allow-legacy-profile` and is limited to 60 s.

```sh
python3 -m tools.lora_usb.range_probe tx --port <BASE_PORT> --duration-s 600 --rate-hz 2
python3 -m tools.lora_usb.range_probe rx --port <ROBOT_PORT> --duration-s 700 \
  --nmea tcp:127.0.0.1:<NMEA_PORT> --reference <BASE_LAT>,<BASE_LON> \
  --csv reports/walk.csv --report reports/walk.json
python3 -m tools.lora_usb.range_probe both --tx-port <A> --rx-port <B> --duration-s 300
```

`--nmea` accepts `tcp:HOST:PORT` or `DEVICE[@BAUD]` and attaches the latest GGA
or RMC fix to every packet; with `--reference` the report also bins PER and
RSSI by distance. Procedure: [`docs/HIL_RUNBOOK.md`](../../docs/HIL_RUNBOOK.md).

`duty_cycle.AirtimeBudget` is the reference sliding-hour airtime limiter. The
firmware's own governor for the band O profile is
`firmware/lora_radio/src/airtime_governor.h`; `test_airtime_governor.py`
compiles and runs its host test with the system C++ compiler and is skipped
when none is installed. The assessment and its sources are in
[`docs/RF_COMPLIANCE_ASSESSMENT.md`](../../docs/RF_COMPLIANCE_ASSESSMENT.md).
