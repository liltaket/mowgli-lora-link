# LoRa USB modem prototype firmware

This Phase 2 image is identical for both Seeed XIAO ESP32-S3 + Wio-SX1262 B2B
boards. It is an opaque binary modem: it has no base/robot role, no Mowgli
commands, RTCM, ROS2, motor, blade, or mower-control integration.

Its USB and air contracts are documented in
[USB_MODEM_PROTOCOL.md](../../docs/lora/USB_MODEM_PROTOCOL.md). USB CDC carries
only COBS-delimited binary frames with CRC16; do not attach a line-oriented
serial monitor while a host test owns the modem port. `RADIO_TX_RESULT` proves
only local SX1262 TX completion, never remote delivery.

`GET_DIAGNOSTICS` exposes additive per-stage counters for USB requests, radio
TX/RX, RX-event queueing, and complete USB writes without changing the original
`LINK_STATUS` payload. This is intended for loss localization, not application
control.

## Hardware and RF boundary

Use an antenna on each radio before any transmission. Kit wiring is SCK=7,
MISO=8, MOSI=9, NSS=41, DIO1=39, RESET=42, BUSY=40.

The profile is chosen at compile time and reported in `INFO.profile_id`:

| Id | Env | Profile |
| ---: | --- | --- |
| 2 | `modem` (default) | `P_SF5_BW250`: 869.850 MHz, 250 kHz, SF5 |
| 3 | `modem_range` | `P_SF6_BW250`: 869.850 MHz, 250 kHz, SF6 |

Both use CR4/5, a 12-symbol preamble, private sync word, PHY CRC and +4 dBm by
default. They target Swedish SRD band P (PTSFS 2025:1 section 148: 869.7-870.0
MHz, at most 5 mW e.r.p., no duty-cycle or LBT requirement, OBW at most 300
kHz). Profile id 1, the old 868.3 MHz / 500 kHz / +10 dBm bench profile, is
reserved and no longer built; the `modem_lab_17dbm` env is removed.

A compile-time guard computes e.r.p. from `MOWGLI_LORA_TX_POWER_DBM` (default
4), `MOWGLI_LORA_ANTENNA_GAIN_CDBI` (default 215) and
`MOWGLI_LORA_CABLE_LOSS_CDB` (default 0) and fails the build above 5 mW. The
default leaves about 3 dB of margin because SX1262 output tolerance, matching
and the real antenna gain are unmeasured. See
[HARDWARE.md](../../docs/HARDWARE.md) for the formula, a table and how to set
the flags. Nothing has been measured: e.r.p., occupied bandwidth, band-edge
emissions and frequency drift are open, and building is not permission to
transmit. The operator remains responsible for the applicable rules.

`GET_RADIO_CONFIG` returns the compiled frequency, bandwidth, SF, CR,
preamble, power, antenna gain, cable loss and computed e.r.p. without touching
the radio.

## Build and supervised flash

Build as the normal user:

```bash
uvx --with intelhex platformio run -e modem
```

Build the SF6 range profile without flashing:

```bash
uvx --with intelhex platformio run -e modem_range
```

Both boards of a link must run the same profile. A build whose e.r.p. exceeds
5 mW fails, for example with `-D MOWGLI_LORA_TX_POWER_DBM=8`.

Only intentionally supervised table tests should flash the two boards, using
the same image on both:

```bash
uvx --with intelhex platformio run -e modem -t upload --upload-port <BASE_PORT>
uvx --with intelhex platformio run -e modem -t upload --upload-port <ROBOT_PORT>
```

macOS port suffixes can change; re-identify hardware before upload. Use the
mock host under `tools/lora_usb/` for the bounded physical test. A failed
firmware protocol self-test leaves the radio unavailable; `INFO` then reports
`radio_ready=0` and link-status counters expose the failure.

The first two-board mock result is recorded in
[`PHASE2_BENCH.md`](../../docs/lora/PHASE2_BENCH.md), including the observed
host-side prototype caveat and the boundaries that remain unproven.
