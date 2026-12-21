# Hardware

## Supported bench assembly

Each endpoint is a Seeed XIAO ESP32-S3 connected to a Wio-SX1262 B2B radio.
The two endpoints are physically identical and use the same firmware image.
The host decides whether an endpoint acts as BASE or ROBOT after USB session
establishment.

| SX1262 signal | ESP32-S3 GPIO |
| --- | ---: |
| SPI SCK | 7 |
| SPI MISO | 8 |
| SPI MOSI | 9 |
| NSS | 41 |
| DIO1 | 39 |
| RESET | 42 |
| BUSY | 40 |

The firmware configures DIO2 as the RF switch and DIO3 TCXO control at 1.8 V.
USB uses the ESP32-S3 native USB CDC/JTAG interface. A baud rate is supplied to
serial tools for API compatibility, but native USB CDC is not a UART baud-rate
limited link.

## Antenna and power rules

- Attach a suitable 868 MHz antenna to each SX1262 before any transmission.
  [ANTENNA_AND_RANGE.md](ANTENNA_AND_RANGE.md#what-to-buy) lists rods and
  pigtails that fit.
- Do not transmit into an unconnected RF port.
- Keep the two boards on a table and away from mower power/motor wiring during
  this prototype phase.
- Re-identify the ESP32 MAC/USB serial before every flash. `/dev/cu.*` and
  `/dev/tty*` suffixes depend on host topology and may change.
- The firmware image contains no Wi-Fi credentials, GNSS configuration, or
  mower secrets.

## Radio profiles

The default firmware is built for Swedish SRD band P (PTSFS 2025:1 section
148): 869.7-870.0 MHz, at most 5 mW e.r.p. (6.99 dBm), no duty-cycle or
listen-before-talk requirement, occupied bandwidth at most 300 kHz. An opt-in
image targets band O instead (section 146): 869.40-869.65 MHz, at most 500 mW
e.r.p. (26.99 dBm), duty cycle at most 10 %, occupied bandwidth at most
250 kHz. A third image is for other boards and 2.4 GHz (section 186):
2400-2483.5 MHz, at most 25 mW e.i.r.p., with no airtime or access rule.
Both boards still run one identical image per profile. The design
targets these conditions; nothing has been measured and no compliance is
claimed. See [RF_COMPLIANCE_ASSESSMENT.md](RF_COMPLIANCE_ASSESSMENT.md).

| Profile id | Name | PlatformIO env | Frequency | Bandwidth | SF | Airtime of a 218-byte packet |
| ---: | --- | --- | ---: | ---: | ---: | ---: |
| 1 | historical 868.3 MHz bench profile | none (retired) | 868.3 MHz | 500 kHz | 5 | n/a |
| 2 | `P_SF5_BW250` | `modem` (default) | 869.850 MHz | 250 kHz | 5 | 59.7 ms |
| 3 | `P_SF6_BW250` | `modem_range` | 869.850 MHz | 250 kHz | 6 | 101.4 ms |
| 4 | `O_SF5_BW125` | `modem_band_o` (opt-in) | 869.525 MHz | 125 kHz | 5 | 119.4 ms |
| 5 | `G_SF9_BW812` | `modem_2g4` (opt-in, SX1280 board) | 2482.3 MHz | 812.5 kHz | 9 | 169.7 ms |

Common parameters: coding rate 4/5, 12-symbol preamble, RadioLib private sync
word and PHY CRC on; on the SX1262 also DIO2 RF switch, TCXO 1.8 V, SX1262 Rx boosted gain (register
0x08AC = 0x96 instead of the power-saving reset value 0x94; its sensitivity
gain is not measured on this board). Profile 1 is reserved: modems
still flashed with the old firmware report it, hosts refuse it by default, and
continuous use at 868.3 MHz is not lawful (1 % duty cycle, no limiter in this
firmware). SF6 gives roughly 2.5 dB more sensitivity for roughly 1.9x the
airtime; at the nominal RTCM load profile 2 is already heavily loaded, so
choose the RTCM content before choosing SF6 (see the assessment).

The nominal band P channel spans 869.725-869.975 MHz, 25 kHz inside each band
edge. The build fails if the nominal edges leave 869.700-870.000 MHz. The
band O channel spans 869.4625-869.5875 MHz, 62.5 kHz inside each edge of
869.40-869.65 MHz, and the build also fails if the nominal bandwidth is not
below the band's 250 kHz occupied-bandwidth limit (so BW250 is rejected). None
of this is a measured occupied bandwidth, and frequency drift is not included.

### E.r.p. guard and build flags

The e.r.p. is computed at build time:

```text
e.r.p. [cdBm] = MOWGLI_LORA_TX_POWER_DBM * 100
              + MOWGLI_LORA_ANTENNA_GAIN_CDBI - 215 - MOWGLI_LORA_CABLE_LOSS_CDB
```

The build fails with a `static_assert` if this exceeds the band's limit: 699
(6.99 dBm = 5 mW) for band P, 2699 (26.99 dBm = 500 mW) for band O. 215
centi-dB converts dBi to dBd; a half-wave dipole is 0 dBd = 2.15 dBi. The
band P flags follow; band O has its own defaults [below](#band-o-build-flags).

| Flag | Meaning | Default |
| --- | --- | ---: |
| `MOWGLI_LORA_TX_POWER_DBM` | SX1262 conducted output setting, -9..+22 dBm | 4 |
| `MOWGLI_LORA_ANTENNA_GAIN_CDBI` | antenna gain in hundredths of dBi | 215 (0 dBd) |
| `MOWGLI_LORA_CABLE_LOSS_CDB` | cable and connector loss in hundredths of dB | 0 |

The default (+4 dBm, 2.15 dBi, no cable) gives about 2.5 mW e.r.p., roughly
3 dB below the limit. The margin is deliberate: SX1262 output tolerance, the
board's matching network and the real antenna gain are all unmeasured.

| Power setting | Antenna | Cable loss | e.r.p. | Build |
| ---: | ---: | ---: | ---: | --- |
| +4 dBm | 2.15 dBi (0 dBd) | 0 dB | 4.00 dBm = 2.5 mW | passes (default) |
| +6 dBm | 2.15 dBi (0 dBd) | 0 dB | 6.00 dBm = 4.0 mW | passes, 1 dB margin |
| +7 dBm | 2.15 dBi (0 dBd) | 0 dB | 7.00 dBm = 5.0 mW | rejected (7.00 > 6.99) |
| +4 dBm | 5.15 dBi (3 dBd) | 0 dB | 7.00 dBm | rejected |
| +4 dBm | 5.15 dBi (3 dBd) | 1 dB | 6.00 dBm | passes, 1 dB margin |
| +8 dBm | 2.15 dBi (0 dBd) | 0 dB | 8.00 dBm | rejected |

To compute flags for a given antenna and cable, pick the largest integer
power `P` such that `P*100 + gain_cdBi - 215 - loss_cdB <= 699`, then keep
a margin of several dB for the unmeasured tolerances above. Example: a 3.0 dBi
antenna (gain 300) on a cable that loses 0.8 dB (loss 80) with a 3 dB margin
target of at most 396 cdBm e.r.p. gives `P*100 + 300 - 215 - 80 <= 396`, so
`P <= 3`:

```bash
PLATFORMIO_BUILD_FLAGS="-D MOWGLI_LORA_TX_POWER_DBM=3 \
  -D MOWGLI_LORA_ANTENNA_GAIN_CDBI=300 -D MOWGLI_LORA_CABLE_LOSS_CDB=80" \
  uvx --with intelhex platformio run -e modem
```

Declare the antenna gain you actually have; the build cannot check it. The
flags and the computed e.r.p. are reported by the modem (`GET_RADIO_CONFIG`)
and by the host as `radio_erp_cdbm`, so the compiled values can be audited
without a debugger.

### The 2.4 GHz board and its build flags

The SX1262 boards cannot tune to 2.4 GHz. `modem_2g4` is for two LilyGO T3-S3
V1.2/V1.3 boards in the **SX1280PA** version (ESP32-S3, SX1280 and a CB2401
power and low-noise amplifier), each with a 2.4 GHz antenna. The SX1262, SX1276
and plain SX1280 versions of the board look alike; this image is wrong for them.

| Signal | GPIO | Signal | GPIO |
| --- | ---: | --- | ---: |
| SCK | 5 | DIO1 | 9 |
| MISO | 3 | BUSY | 36 |
| MOSI | 6 | Amplifier TX enable | 10 |
| CS | 7 | Amplifier RX enable | 21 |
| RESET | 8 | | |

`MOWGLI_LORA_TX_POWER_DBM` is the power at the antenna connector, after the
amplifier. The guard is `power*100 + gain - loss <= 1397` (25 mW e.i.r.p. =
13.98 dBm). The default +11 dBm into 2.15 dBi gives 13.15 dBm, about 21 mW.

| Power setting | Antenna | Cable loss | e.i.r.p. | Build |
| ---: | ---: | ---: | ---: | --- |
| +11 dBm | 2.15 dBi | 0 dB | 13.15 dBm = 21 mW | passes (default) |
| +12 dBm | 2.15 dBi | 0 dB | 14.15 dBm | rejected |
| +8 dBm | 5.0 dBi | 0 dB | 13.0 dBm = 20 mW | passes |

The firmware sets the SX1280 to this power minus `MOWGLI_LORA_FEM_TX_GAIN_DB`,
by default 25 dB, the amplifier's data sheet figure. LilyGO states 22 dB. The
higher figure is assumed so that an error lowers the power. Measure the output
at the connector and set the flag to the real gain. The build rejects settings
above +2 dBm from the chip, because more than +5 dBm destroys the amplifier.

### Band O build flags

`modem_band_o` defaults to +22 dBm conducted, the SX1262 maximum. With the
default declaration (2.15 dBi, no cable loss) that is 22 dBm e.r.p., about
158 mW, roughly 5 dB below the 500 mW limit. The same three flags apply; the
limit is 2699 cdBm.

| Power setting | Antenna | Cable loss | e.r.p. | Build |
| ---: | ---: | ---: | ---: | --- |
| +22 dBm | 2.15 dBi (0 dBd) | 0 dB | 22.00 dBm = 158 mW | passes (default) |
| +22 dBm | 5.15 dBi (3 dBd) | 1 dB | 24.00 dBm = 251 mW | passes |
| +22 dBm | 7.15 dBi (5 dBd) | 0.5 dB | 26.50 dBm = 447 mW | passes, 0.5 dB margin |
| +22 dBm | 7.15 dBi (5 dBd) | 0 dB | 27.00 dBm | rejected (27.00 > 26.99) |
| +19 dBm | 9.15 dBi (7 dBd) | 0 dB | 26.00 dBm = 398 mW | passes, 1 dB margin |
| +22 dBm | 10.15 dBi (8 dBd) | 0 dB | 30.00 dBm | rejected |

Example: a 6.0 dBi collinear (gain 600) on a cable that loses 1.5 dB (loss
150), with a 3 dB margin target of at most 2399 cdBm, gives
`P*100 + 600 - 215 - 150 <= 2399`, so `P <= 21`:

```bash
PLATFORMIO_BUILD_FLAGS="-D MOWGLI_LORA_TX_POWER_DBM=21 \
  -D MOWGLI_LORA_ANTENNA_GAIN_CDBI=600 -D MOWGLI_LORA_CABLE_LOSS_CDB=150" \
  uvx --with intelhex platformio run -e modem_band_o
```

That declares 23.35 dBm (about 216 mW) e.r.p. Building is not permission to
transmit. Before any band O transmission, check the e.r.p. of the real board,
cable and antenna, because the guard trusts the declared gain and loss and the
SX1262 output at +22 dBm is unmeasured on this board. The modem's airtime
governor keeps each transmitter at or below the duty-cycle budget (324 s per
hour by default). A write-ahead ledger in the board's NVS flash carries the
recent airtime across resets; with no usable record, as on the first boot of
the image, the modem transmits nothing for the first hour. See the
[firmware README](../firmware/lora_radio/README.md#airtime-ledger), which also
gives the flash-wear estimate. NVS write latency and flash endurance on this
board are not measured.
