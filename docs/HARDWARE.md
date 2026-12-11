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
- Do not transmit into an unconnected RF port.
- Keep the two boards on a table and away from mower power/motor wiring during
  this prototype phase.
- Re-identify the ESP32 MAC/USB serial before every flash. `/dev/cu.*` and
  `/dev/tty*` suffixes depend on host topology and may change.
- The firmware image contains no Wi-Fi credentials, GNSS configuration, or
  mower secrets.

## Radio profiles

The firmware is built for Swedish SRD band P (PTSFS 2025:1 section 148):
869.7-870.0 MHz, at most 5 mW e.r.p. (6.99 dBm), no duty-cycle or listen-before-
talk requirement, occupied bandwidth at most 300 kHz. Both boards still run one
identical image per profile. The design targets these conditions; nothing has
been measured and no compliance is claimed. See
[RF_COMPLIANCE_ASSESSMENT.md](RF_COMPLIANCE_ASSESSMENT.md).

| Profile id | Name | PlatformIO env | Frequency | Bandwidth | SF | Airtime of a 218-byte packet |
| ---: | --- | --- | ---: | ---: | ---: | ---: |
| 1 | historical 868.3 MHz bench profile | none (retired) | 868.3 MHz | 500 kHz | 5 | n/a |
| 2 | `P_SF5_BW250` | `modem` (default) | 869.850 MHz | 250 kHz | 5 | 59.7 ms |
| 3 | `P_SF6_BW250` | `modem_range` | 869.850 MHz | 250 kHz | 6 | 101.4 ms |

Common parameters: coding rate 4/5, 12-symbol preamble, RadioLib private sync
word, PHY CRC on, DIO2 RF switch, TCXO 1.8 V. Profile 1 is reserved: modems
still flashed with the old firmware report it, hosts refuse it by default, and
continuous use at 868.3 MHz is not lawful (1 % duty cycle, no limiter in this
firmware). SF6 gives roughly 2.5 dB more sensitivity for roughly 1.9x the
airtime; at the nominal RTCM load profile 2 is already heavily loaded, so
choose the RTCM content before choosing SF6 (see the assessment).

The nominal channel spans 869.725-869.975 MHz, 25 kHz inside each band edge.
The build fails if the nominal edges leave 869.700-870.000 MHz. That is not a
measured occupied bandwidth, and frequency drift is not included.

### E.r.p. guard and build flags

The e.r.p. is computed at build time:

```text
e.r.p. [cdBm] = MOWGLI_LORA_TX_POWER_DBM * 100
              + MOWGLI_LORA_ANTENNA_GAIN_CDBI - 215 - MOWGLI_LORA_CABLE_LOSS_CDB
```

The build fails with a `static_assert` if this exceeds 699 (6.99 dBm = 5 mW).
215 centi-dB converts dBi to dBd; a half-wave dipole is 0 dBd = 2.15 dBi.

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
