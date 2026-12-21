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
MISO=8, MOSI=9, NSS=41, DIO1=39, RESET=42, BUSY=40. `modem_2g4` is for another
board, the LilyGO T3-S3 SX1280PA; see
[HARDWARE.md](../../docs/HARDWARE.md#the-24-ghz-board-and-its-build-flags) for
its pins and power flags.

The profile is chosen at compile time and reported in `INFO.profile_id`:

| Id | Env | Profile |
| ---: | --- | --- |
| 2 | `modem` (default) | `P_SF5_BW250`: 869.850 MHz, 250 kHz, SF5, +4 dBm |
| 3 | `modem_range` | `P_SF6_BW250`: 869.850 MHz, 250 kHz, SF6, +4 dBm |
| 4 | `modem_band_o` (opt-in) | `O_SF5_BW125`: 869.525 MHz, 125 kHz, SF5, +22 dBm |
| 5 | `modem_2g4` (opt-in, SX1280 board) | `G_SF9_BW812`: 2482.3 MHz, 812.5 kHz, SF9, +11 dBm after the amplifier |

All use CR4/5, a 12-symbol preamble, private sync word, PHY CRC and the
receiver's high-sensitivity setting (Rx boosted gain on the SX1262). Profiles 2 and 3 target Swedish SRD band P (PTSFS 2025:1 section
148: 869.7-870.0 MHz, at most 5 mW e.r.p., no duty-cycle or LBT requirement,
OBW at most 300 kHz). Profile 4 targets band O (section 146: 869.40-869.65
MHz, at most 500 mW e.r.p., duty cycle at most 10 %, OBW at most 250 kHz) and
is described [below](#band-o-build). Profile 5 targets 2400-2483.5 MHz
(section 186: at most 25 mW e.i.r.p., no duty-cycle or LBT requirement).
Profile id 1, the old 868.3 MHz / 500 kHz
/ +10 dBm bench profile, is reserved and no longer built; the
`modem_lab_17dbm` env is removed.

Rx boosted gain sets SX1262 register 0x08AC to 0x96 instead of the reset value
0x94 (power-saving gain). It gives the datasheet sensitivity for about 1 mA
more receive current; RadioLib re-applies it after recalibration. A failure to
set it leaves the radio unavailable like any other setup failure. The gain
improvement has not been measured on this hardware.

A compile-time guard computes e.r.p. from `MOWGLI_LORA_TX_POWER_DBM` (default
4 in band P, 22 in band O, 11 at 2.4 GHz), `MOWGLI_LORA_ANTENNA_GAIN_CDBI` (default 215) and
`MOWGLI_LORA_CABLE_LOSS_CDB` (default 0) and fails the build above the band's
limit: 5 mW in band P, 500 mW in band O, 25 mW e.i.r.p. at 2.4 GHz. The band P default leaves about 3 dB
of margin because SX1262 output tolerance, matching and the real antenna gain
are unmeasured. See
[HARDWARE.md](../../docs/HARDWARE.md) for the formula, a table and how to set
the flags. Nothing has been measured: e.r.p., occupied bandwidth, band-edge
emissions and frequency drift are open, and building is not permission to
transmit. The operator remains responsible for the applicable rules.

`GET_RADIO_CONFIG` returns the compiled frequency, bandwidth, SF, CR,
preamble, power, antenna gain, cable loss and computed e.r.p. without touching
the radio.

## Band O build

`modem_band_o` (profile id 4) is a separate, opt-in image for more range. The
default `modem` build is unchanged by it. Build it without flashing:

```bash
uvx --with intelhex platformio run -e modem_band_o
```

**E.r.p.** The default is +22 dBm conducted, the SX1262 maximum. Into the
default declaration (2.15 dBi antenna, no cable loss) that is 22 dBm e.r.p.,
about 158 mW, roughly 5 dB below 500 mW. Declare the antenna and cable you
will use, because the guard can only check what it is told:

| Flag | Meaning | Default |
| --- | --- | ---: |
| `MOWGLI_LORA_TX_POWER_DBM` | SX1262 conducted output, -9..+22 dBm | 22 |
| `MOWGLI_LORA_ANTENNA_GAIN_CDBI` | antenna gain in hundredths of dBi | 215 |
| `MOWGLI_LORA_CABLE_LOSS_CDB` | cable and connector loss in hundredths of dB | 0 |

The build fails when `power*100 + gain - 215 - loss` exceeds 2699 (26.99 dBm =
500 mW). At +22 dBm that allows at most 7.14 dBi of antenna gain net of cable
loss. See [HARDWARE.md](../../docs/HARDWARE.md#band-o-build-flags) for a table
and an example. Building is not permission to transmit: check the e.r.p. of the
real antenna, cable and board first, and keep a margin for the unmeasured
tolerances.

**Airtime governor.** Band O allows at most 10 % duty cycle: 360 s of
transmission in any hour for each transmitter (EN 300 220-2 clause 4.4.3.2,
observation time one hour). The modem enforces this itself, so no host
software can exceed it. The logic is in
[`src/airtime_governor.h`](src/airtime_governor.h), header-only and tested on
the host by `tools/lora_usb/test_airtime_governor.py`.

- **Budget.** At most `MOWGLI_LORA_AIRTIME_BUDGET_S` of on-air time in any
  3600 s window: default 324 s (9 %), compile-time maximum 350 s, 10 s below
  the band's 360 s for clock error. The default leaves 36 s for measurement
  tolerance.
- **What counts.** Each transmission is charged the larger of its measured
  time (from just before the radio is told to transmit until the TX-done
  interrupt is handled) and its computed time-on-air. A send requested at
  most 5 ms after the previous transmission ended is charged 6 ms more,
  because the standard treats emissions separated by less than T_disregard
  (declared, at most 5 ms) as one transmission, and the radio starts some
  time after the request.
- **Window.** 10 s buckets in a ring of 361 (1.4 KiB) cover at least the last
  hour. A send is allowed only if every charge in the ring plus the new
  reservation fits the budget, which bounds every one-hour window.
- **Lease.** A send reserves its computed time-on-air plus 50 ms for TCXO
  start-up, SPI and interrupt latency. A transmission still running when its
  lease expires is stopped and reported as `RADIO_FAILURE`; its measured time
  is charged in full.
- **Refusal.** A send that does not fit is refused with `ERROR` code
  `AIRTIME_EXHAUSTED` (9). Nothing is transmitted; `driver_detail` gives the
  seconds until that packet would fit.
- **Reset.** The modem keeps a write-ahead ledger of its airtime in flash
  (below), so after a reset it restores the last record instead of assuming
  the worst. With no usable record (first boot of this image, erased flash, a
  record written by a build with another budget, window or profile, or a
  damaged one) it assumes the whole budget was used just before the reset and
  transmits nothing for the first hour; a reset during that hour starts it
  again. Plan for this hour after the first flash, after changing the budget
  and after erasing the flash. An upload does not write the NVS partition, so
  a new build with the same budget, window and profile resumes from the
  ledger.
- **Other band O firmware.** The ledger records only what builds with the
  ledger sent. If the board ran any other band O firmware in the last hour (an
  earlier build without the ledger, or another project), erase the NVS
  partition before flashing this one, so that it starts with the full
  warm-up: `esptool.py --chip esp32s3 erase_region 0x9000 0x5000` (or erase the
  whole flash with `pio run -e modem_band_o -t erase`). Otherwise wait an hour
  with that firmware off. Band P builds never transmit in band O and need
  neither.
- **Clock.** The window uses `millis()` and survives its 49.7-day wrap.
- **Tamper resistance.** No USB request can reset, raise or bypass the budget,
  or write the ledger. The governor's state is independent of USB sessions.

`GET_AIRTIME` returns the window, the band limit, the budget, the airtime
used and remaining, the warm-up left, counters of refused sends, lease
overruns and total airtime, and the ledger's state, reservation, records
stored and failed writes. The capability bit `AIRTIME_GOVERNOR` in `INFO`
advertises it; band-P builds neither set the bit nor answer the request.

Hosts must allow profile 4 explicitly (`radio.allowed_profiles: [4]`), and
refuse a modem that reports profile 4 without the governor bit. Both boards of
a link must run the same profile. The band O lane carries much less RTCM than
band P: see [RANGE_OPTIONS.md](../../docs/research/RANGE_OPTIONS.md).

### Airtime ledger

The ledger lets a band O modem resume after a reset without the hour of
silence, and without weakening the budget. The argument and its assumptions
are in the header comment of
[`src/airtime_governor.h`](src/airtime_governor.h); the NVS code is in
`src/main.cpp`. Band-P builds do not compile it and store nothing in NVS.

- **Write-ahead.** A record holds the last hour of charges, folded into 60
  groups of one minute, plus a reservation of 10 s counted as spent. Before a
  send would bring the airtime charged since the last record, plus its own
  lease and a possible T_disregard gap, above that reservation, the modem
  stores a new record. If that fails, the send is refused with
  `AIRTIME_EXHAUSTED`, and no new record is attempted for 60 s.
- **Restore.** After a reset the modem has no clock that survived it, so it
  restores the newest record as if no time had passed since it was stored:
  every group is charged to its newest bucket, so no charge leaves the window
  earlier than it would have without the reset. The reservation covers what
  was sent after the record, including a packet in flight at the reset. The
  first send after a reset needs a new record.
- **Power loss.** Records alternate between two NVS keys (`ledger0` and
  `ledger1` in namespace `airtime`) with a sequence number and a CRC-32, and a
  write counts only after it has been read back. The slot holding the newest
  stored record is never written until a newer one is stored, so a power cut
  at any point, including during a write, leaves that record usable. A new
  ledger writes its first record to both slots, so a restore always needs
  two records with consecutive sequence numbers. One record alone (NVS reports
  a damaged entry as missing, so it may be the older of two), two that are
  not consecutive, or any other unexpected state mean the full warm-up.
- **Reboot loops** cannot exceed the budget: each boot that transmits first
  stores a record, and each record adds at least 10 s minus the longest lease
  and gap to the window. They waste budget: in simulation a steady RTCM sender
  in a reboot loop of 3 s to 5 min lost most of its packets while the loop
  lasted and for up to an hour after.
- **Tests.** `host_test/airtime_governor_test.cpp`, run by
  `tools/lora_usb/test_airtime_governor.py`, checks every one-hour window of
  real time across resets, with the modem's clock restarting at each boot,
  against greedy, bursty and steady senders; random resets and reboot loops of
  0.3 s to 3601 s; power cuts before, during and after record writes; failing,
  torn and corrupt records; and a budget change between images. Two controls
  must fail and do: a ledger without the reservation, and one that assumes
  the modem was off for 50 minutes.

Costs and limits:

- A restored record may be old. Its charges then stay in the window for up
  to an hour of uptime after the reset, even if the modem was off for days.
  In simulation the 8.4 % RTCM lane lost 0.8 % of its packets (1.3 % in the
  worst run) with a reset every 3 h on average, and 6.5 % (8.1 %) with one
  every 30 min, against 24 % and 85 % with a full warm-up after every reset.
  A 4 % uplink lost none.
- If NVS keeps failing, band O never transmits. `ledger_write_failures` in
  `GET_AIRTIME` counts the failures.
- A send that needs a record waits for the NVS write, and a flash write can
  briefly stall the processor, delaying USB and the handling of a received
  packet. Neither the write latency nor this effect has been measured on the
  board.

**Flash wear.** The board uses `default_8MB.csv`, whose `nvs` partition is
0x5000 bytes at 0x9000: five 4 KiB pages of 126 entries of 32 bytes. This
firmware stores nothing else there. A record is a 276-byte blob: one index
entry, one data header and nine data entries, 11 entries, or 12 if NVS splits
it across two pages. NVS appends entries and erases a page only to reclaim
it; the ledger keeps at most 23 entries live (two records and the namespace).
Each stored record adds at least 10 s - 169 ms (longest lease) - 6 ms
(T_disregard gap) = 9.82 s of airtime to the window, so in any hour at most
1 + floor(324 / 9.82) = 33 records are stored at the default budget (36 at
the 350 s maximum), whatever the traffic or reset pattern, and none on an
idle link. The hour in which a new ledger starts (after the warm-up) can hold
one more: its first record is written twice, once to each slot.

| Transmitter | Records per hour | Conservative | Typical |
| --- | ---: | ---: | ---: |
| Base, RTCM lane (about 8.4 %, reaches the bound in simulation) | 33 | 11.9 years | 19.6 years |
| Robot, 1 Hz telemetry uplink (4 %, most seen in simulation) | 18 | 21.8 years | 36 years |

Conservative: 12 entries per record, 103 entries reclaimed per page erase
(126 minus all 23 live entries) and wear spread over four pages, so for the
base 33 x 12 / 103 / 4 = 0.96 erases per page per hour. Typical: 11 entries,
125 reclaimed per erase and five pages, 0.58 per page per hour. Both assume
transmission around the clock and 100 000 erase cycles per sector, the usual
rating of SPI NOR flash; the flash chip on this board has not been checked.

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
the band's limit fails, for example `modem` with
`-D MOWGLI_LORA_TX_POWER_DBM=8` or `modem_band_o` with
`-D MOWGLI_LORA_ANTENNA_GAIN_CDBI=800`.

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
