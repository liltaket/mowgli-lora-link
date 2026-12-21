# Mowgli LoRa Link

Standalone prototype firmware and host tooling for a symmetric USB-to-LoRa
link built from two Seeed XIAO ESP32-S3 boards with Wio-SX1262 B2B radios.
Both boards run the same modem image. BASE and ROBOT are host-side roles.

```text
base host -> USB -> ESP32-S3/SX1262 )) LoRa (( SX1262/ESP32-S3 -> USB -> robot host
```

The repository contains the radio modem, its binary USB contract, mock hosts,
a versioned application protocol, and reusable Linux/Raspberry Pi services for
validated RTCM3 ingress and output. An optional ROS 2 bridge publishes the
robot-side stream to MowgliNext's Universal GNSS ingress. Optional
authenticated high-level commands and robot telemetry are off by default.

> [!WARNING]
> This is prototype communication software and not a safety system.
> Remote commands are **off by default**. When enabled, they are
> authenticated and replay-protected with OSCORE (RFC 8613) and limited to the
> high-level MowgliNext requests `stop`, `home` and, only if explicitly
> allowed, `start`. **STOP is not an emergency stop**: it is a behaviour
> request over a lossy radio link and may arrive late or not at all. RTCM,
> telemetry and the mock `STOP_REQUEST` are unauthenticated. Never use this
> repository to bypass local mower safety, motor, or blade controls.

## Hardware

- 2 × Seeed XIAO ESP32-S3
- 2 × Seeed Wio-SX1262 B2B radio boards
- 2 × suitable connected 868 MHz antennas
- 2 × USB data cables

See [hardware and pinout](docs/HARDWARE.md).

## Quick start

Install the pinned development tools:

```bash
python3 -m pip install -r requirements-dev.txt
```

Build the identical modem image:

```bash
cd firmware/lora_radio
pio run -e modem
```

Identify both USB devices again before flashing; port names are not stable.

```bash
pio run -e modem -t upload --upload-port <BASE_PORT>
pio run -e modem -t upload --upload-port <ROBOT_PORT>
```

Run the basic bounded two-way bench:

```bash
python3 -m tools.lora_usb.bench \
  --base-port <BASE_PORT> \
  --robot-port <ROBOT_PORT> \
  --count 10 --interval 1.0
```

Run the pure tests:

```bash
python3 -m unittest discover -v
ruff check host tools
python3 -m py_compile $(find host tools -name '*.py')
```

Install the Pi host commands from the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/mowgli-lora-base --config host/config/base.example.yaml
# or, on the robot:
.venv/bin/mowgli-lora-robot --config host/config/robot.example.yaml
```

For a Pi deployment, use the clean-install procedure in
[`host/README.md`](host/README.md). The systemd units run the installed console
commands from the virtual environment, so they do not rely on `PYTHONPATH` or
the source checkout at runtime.

See [`host/README.md`](host/README.md) for stable USB paths, systemd units,
metrics, real RTCM record/inspect/replay, and the non-ROS end-to-end check.

The mixed STOP/telemetry/RTCM runner and its safe test modes are documented in
[`tools/lora_usb/README.md`](tools/lora_usb/README.md).

## RF and regulatory boundary

The firmware default is Swedish SRD band P (PTSFS 2025:1 section 148):
869.850 MHz, 250 kHz bandwidth, SF5, CR 4/5, private sync word, PHY CRC, and
+4 dBm conducted power. The band allows at most 5 mW e.r.p. (6.99 dBm) with no
duty-cycle or listen-before-talk requirement. Profile id 2 (`modem`) is SF5;
profile id 3 (`modem_range`) is SF6 for about 2.5 dB more sensitivity at about
1.9x the airtime. Profile id 1, the old 868.3 MHz / 500 kHz bench profile, is
reserved and no longer built. Profile id 4 (`modem_band_o`) is an opt-in band O
build (section 146: 869.525 MHz, 125 kHz, SF5, up to 500 mW e.r.p. and 10 %
duty cycle) whose modem refuses to transmit more than its hourly airtime
budget, and keeps a ledger of it in flash across resets; hosts use it only
when `radio.allowed_profiles` includes 4 (see the
[firmware README](firmware/lora_radio/README.md#band-o-build)). Profile id 5
(`modem_2g4`) is an opt-in 2.4 GHz build (section 186: 2482.3 MHz, up to 25 mW
e.i.r.p., no duty cycle) for SX1280 boards
([study](docs/research/LANE_2G4.md),
[setup](docs/BASE_STATION.md#optional-the-24-ghz-lane)).

Two guards enforce this by construction. The firmware refuses to build when the
e.r.p. computed from `MOWGLI_LORA_TX_POWER_DBM`, `MOWGLI_LORA_ANTENNA_GAIN_CDBI`
and `MOWGLI_LORA_CABLE_LOSS_CDB` exceeds the band's limit (5 mW in band P,
500 mW in band O, 25 mW e.i.r.p. at 2.4 GHz), or when the nominal channel edges leave the band
([HARDWARE.md](docs/HARDWARE.md)). The host services read
the modem's profile and refuse to transmit unless it is in
`radio.allowed_profiles` (default `[2, 3]`); `/healthz` then returns 503 with
reason `radio_profile_not_allowed`. The bench tools refuse profile 1 unless
`--allow-legacy-profile` is passed.

This is a design target, not a compliance claim. Still not measured: e.r.p.
(output tolerance, matching and the real antenna gain), occupied bandwidth,
band-edge and spurious emissions, and frequency drift. A band-P channel is
narrow, so airtime still limits throughput: the nominal synthetic
multi-constellation MSM7 RTCM profile needs roughly 66 % of airtime at SF5/BW250
and does not fit comfortably. The
[RF compliance assessment](docs/RF_COMPLIANCE_ASSESSMENT.md) recommends MSM4
content (all four constellations and every band) for band P, and documents why
continuous operation at 868.3 MHz is not lawful in Sweden. Run the calculator
with:

```bash
python3 -m tools.lora_usb.rf_budget
```

## Documents

- [Hardware and pinout](docs/HARDWARE.md)
- [USB modem protocol](docs/lora/USB_MODEM_PROTOCOL.md)
- [Application protocol](docs/lora/APPLICATION_PROTOCOL.md)
- [Initial physical bench evidence](docs/lora/PHASE2_BENCH.md)
- [Current mixed-traffic test results](docs/TEST_RESULTS.md)
- [MowgliNext integration contract](docs/MOWGLI_INTEGRATION.md)
- [Security and EU868 design boundary](docs/SECURITY_AND_EU868.md)
- [RF power and duty-cycle assessment](docs/RF_COMPLIANCE_ASSESSMENT.md)
- [Antenna placement and range](docs/ANTENNA_AND_RANGE.md)
- [Hardware-in-the-loop runbook (band P)](docs/HIL_RUNBOOK.md)
- [Roadmap and integration boundary](docs/ROADMAP.md)
- [RTK base station: hardware, install, receiver setup, web UI](docs/BASE_STATION.md)
- [Base-station computer sizing (research)](docs/research/BASE_STATION_COMPUTE.md)
- [What makes the link work well, legally: the foundation (research)](docs/research/FOUNDATION.md)
- [Legal foundation for running the link in Sweden (research)](docs/research/LEGAL_FOUNDATION.md)
- [More range than band P's 5 mW (research)](docs/research/RANGE_OPTIONS.md)
- [Monte Carlo simulation of the correction link (research)](docs/research/RF_SIMULATION.md)
- [RTK with sparse corrections: RTKLIB simulation (research)](docs/research/RTK_CORRECTION_SIM.md)
- [Power or airtime: what buys the most range (research)](docs/research/TRADE_STUDY.md)
- [The 2.4 GHz lane (research)](docs/research/LANE_2G4.md)
- [Short-range sites: the kit antenna, orientation and the best RTK link (research)](docs/research/SITE_STUDY.md)

## Repository status and license

Protocol layouts and test vectors are versioned, but the design remains a
prototype and may change incompatibly before a release.

No open-source license has been selected yet. Public visibility does not by
itself grant permission to copy, modify, or redistribute the code. Add an
explicit license before inviting external reuse or contributions.
