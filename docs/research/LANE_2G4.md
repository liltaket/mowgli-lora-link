# The 2.4 GHz lane

Date: 2026-12-21

Status: the profile, the host support and their tests are built. Nothing has
been flashed, transmitted or measured. Ranges below come from the uncalibrated
link simulator ([RF_SIMULATION.md](RF_SIMULATION.md)); compare rows with each
other, do not read them as promises.

## Answer

- **25 mW without a duty cycle.** PTSFS 2025:1 §186 allows 25 mW e.i.r.p. in
  2400-2483.5 MHz for any use, with no airtime limit, listen-before-talk rule or
  bandwidth condition. The 1 % limit belongs to 868 MHz bands.
- **Profile 5, `G_SF9_BW812`:** 2482.3 MHz, 812.5 kHz, SF9, CR4/5. It carries
  GPS + Galileo corrections every second at 35 % airtime, plus commands, ACKs and
  telemetry.
- **Range:** about 1.7-2.1 times today's band P link for the same obstacle
  loss, and 0.7-0.9 times band O at 141 mW. **Dense vegetation reverses this:**
  behind 80 m of woodland the lane covered 60-64 % of the simulated points, band
  P 98-100 %.
- **New modem boards at both ends.** The SX1262 stops at 960 MHz. The build
  targets the LilyGO T3-S3 V1.2/V1.3 with SX1280 and power/low-noise amplifier
  ("SX1280PA").

## Rules

| Rule | Limit | Use here |
| --- | --- | --- |
| §186, non-specific | 25 mW e.i.r.p., nothing else | Profile 5 |
| §188, wideband data | 100 mW e.i.r.p.; without hopping at most 10 mW/MHz; access technique as in the harmonised standard | Not used |

- E.i.r.p. includes antenna gain, so a better transmit antenna only means less
  conducted power. Receive antenna gain does extend range, in both directions.
- The Swedish limit is higher than the European baseline. ERC/REC 70-03 annex 1
  and EN 300 440 give non-specific devices 10 mW e.i.r.p. at 2.4 GHz. Outside
  Sweden, check the national rule; 10 mW costs 4 dB.
- 100 mW under §188 would need frequency hopping with EN 300 328 adaptivity:
  at least 15 channels and at most 60 ms channel occupancy. It would gain 6 dB
  and rules out these packets, which last up to 170 ms.

## Why this modulation

The maximum path loss of profile 5 is 139.0 dB, against 127.3 dB for band P
today. The front end's low-noise amplifier gives 3.9 dB of that in the model; a
board with a bare SX1280 can also reach the power limit but hears less.

`python -m tools.rf_sim.trade_study 2g4`: base antenna at 3 m, robot at 0.3 m,
no interference, 12 realisations. The table gives the reach in metres at which
90 % of locations keep P(correction older than 10 s) at or below 1 %, by extra
obstacle loss.

| Option | Airtime | 0 dB | 10 dB | 20 dB | 30 dB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Band P today, four constellations every 1 s | 35.9 % | 1170 | 616 | 325 | 144 |
| Band O 141 mW, GPS + Galileo every 3 s | 8.4 % | 2972 | 1393 | 692 | 387 |
| **SF9/BW812, GPS + Galileo every 1 s** | 34.6 % | 1976 | 1170 | 653 | 306 |
| SF9/BW812, three constellations every 2 s | 26.1 % | 1865 | 927 | 517 | 257 |
| SF7/BW203, GPS + Galileo every 1 s | 43.6 % | 1976 | 1170 | 653 | 365 |
| SF8/BW812, three constellations every 1 s | 28.6 % | 1759 | 927 | 548 | 289 |
| SF10/BW812, GPS + Galileo every 2 s | 32.0 % | 2095 | 1170 | 548 | 306 |
| SF11/BW812, GPS + Galileo every 3 s | 39.9 % | 2095 | 982 | 434 | 289 |

Reach for 90 % uplink success (telemetry, ACKs):

| Option | 0 dB | 10 dB | 20 dB | 30 dB |
| --- | ---: | ---: | ---: | ---: |
| Band P today | 982 | 410 | 216 | 101 |
| Band O 141 mW | 2804 | 1240 | 616 | 306 |
| **SF9/BW812** | 1759 | 778 | 387 | 204 |

- Slower modulation adds sensitivity but forces sparser epochs. Fewer chances to
  receive an epoch cancel the gain, so one profile is enough.
- Wide bandwidth tolerates crystal error better: 812.5 kHz against a worst case
  of about 100 kHz for two 20 ppm boards.
- The table adds the same obstacle loss to every band. Leaves and many walls
  attenuate 2.4 GHz more, so it flatters this lane there. The scenario files
  model that (three seeds, two runs each):

| Scenario | Band P today | Band O 141 mW | 2.4 GHz |
| --- | ---: | ---: | ---: |
| `suburban_house`: complete epochs | 92.8-94.5 % | 99.9-100 % | 99.3-99.5 % |
| `wooded_edge`: points with fresh corrections | 98-100 % | 100 % | 60-64 % |

```bash
python -m tools.rf_sim run tools/rf_sim/scenarios/wooded_edge.yaml \
  --option p-today --option o141-d3-3s --option g25-d3-1s --receiver boosted \
  --runs 2 --seed 1
```

If trees or dense hedges stand between the base and the lawn, raise the base
antenna above them or use band O.

## Channel and interference

2482.3 MHz lies above Wi-Fi channel 13 and the Bluetooth LE advertising channel
at 2480 MHz, with 0.79 MHz to the band edge. The simulations contain no
interference. The strongest source is usually the robot itself: use 5 GHz or a
low 2.4 GHz channel for its Wi-Fi, and mount the LoRa antenna away from the
Wi-Fi antenna.

## Timing on a slow channel

A full packet lasts 170 ms, against 60 ms on band P. Three host timing rules
that assumed short packets now follow the profile (`profiles.LinkTiming`), and
a fourth fault showed up in the same test:

- **Quiet time.** The robot took 120 ms of silence as the end of the base's
  burst and could transmit over the next packet. It now waits longer than one
  packet: 225 ms here, 156 ms on profile 3, 174 ms on profile 4.
- **Next burst.** The robot cannot hear that a packet has begun. It now predicts
  the next burst from the previous ones and does not start a packet shortly
  before it. In the timing model, corrections lost to the robot's own
  transmissions fell from 855 to 1 of 7,920 on this lane, and from 260 to 0 of
  25,920 on band P. With 10 % packet loss they fell from 918 to 256.
- **Commands.** Retries follow the quiet time, and the base leaves the robot a
  turn after each burst instead of transmitting over its ACK.
- **Challenge.** The robot repeated one freshness challenge for 10 s but counted
  command expiry from its first broadcast. A base that missed that broadcast had
  its commands expire early. Every broadcast now has its own value.

A test runs both services with real packet durations on this profile: all
commands are applied once and acknowledged beside corrections and telemetry.

## What only hardware can settle

1. **E.i.r.p.** The guard converts the requested power with an assumed amplifier
   gain of 25 dB (data sheet; LilyGO states 22 dB). Measure the power at the
   connector and set `MOWGLI_LORA_FEM_TX_GAIN_DB`.
2. **Sensitivity** with the front end, and next to the robot's Wi-Fi.
3. **Range.** Walk with `range_probe`, first where vegetation is densest.
4. **Receiver behaviour** with two constellations every second, as for band O in
   [FOUNDATION.md](FOUNDATION.md#what-only-hardware-can-settle).

## Sources

- PTSFS 2025:1, ERC/REC 70-03: see [LEGAL_FOUNDATION.md](LEGAL_FOUNDATION.md#sources).
- ETSI EN 300 440 V2.2.1 and EN 300 328 V2.2.2.
- Semtech SX1280/SX1281 data sheet rev 2.2 (sensitivity, tables 3-5 and 6-1).
- CB2401 front-end data sheet (preliminary) and LilyGO's T3-S3 SX1280PA
  documentation (pins, amplifier gain, maximum input).
