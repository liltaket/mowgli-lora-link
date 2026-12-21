# More range than band P's 5 mW

Date: 2026-12-12

Status: desk research and arithmetic. No radio, antenna or GNSS receiver was
measured. The legal texts were read in the primary sources listed at the end.

Labels:

- **[M]** measured in this study, in software, on the data stated;
- **[E]** estimated with the repository's models (`tools/lora_usb/airtime.py`,
  `tools/lora_usb/rf_budget.py`) or simple arithmetic;
- **[A]** taken from a cited source and not checked here.

## Answer

Ranked by gain for the effort. Gains are relative to today's band P profile
(5 mW e.r.p., SF5/BW250, maximum path loss 127.3 dB).

| # | Step | Gain | Legal basis | Cost |
| ---: | --- | ---: | --- | --- |
| 1 | Base antenna at 4–8 m instead of 1.5 m | +8.5 to +14.5 dB [E] | Height is not limited | Mast, coax |
| 2 | SX1262 Rx boosted gain in firmware | Up to ~4 dB [A] (matches the model) | Receive only | One line |
| 3 | Sparse band P profile (SF7 or SF8, BW125, corrections every 2–5 s) | +8 to +10.5 dB [E] | Band P, no duty limit | Firmware profile and host decimation |
| 4 | Band O lane (869.525 MHz, SF5/BW125, ≤10 % airtime) | +17.5 dB at 141 mW, +23 dB at 500 mW [E] | PTSFS 2025:1 §146 | Profile, airtime governor, MSM re-encoder |
| 5 | Second 500 mW lane in 865–868 MHz (data network, ≤10 %) | Doubles band O airtime | PTSFS 2025:1 §140 | Adaptive power control, second frequency |

- **Steps 1 and 2 first.** They cost nothing in correction quality and apply
  to any band.
- **Step 3** stays in band P and raises no new legal question.
- **Step 4** is the large step. It trades correction rate and content for
  roughly 3–5× the range in obstructed gardens and more in the open (see
  [Range](#link-budget-and-range)).
- **Step 5** is a reserve. It adds complexity and an interpretation question.

What does not help enough:

- Generic compression saves 0–16 % per epoch [M].
- 874–876 and 915–921 MHz are not licence-exempt in Sweden.
- 2.4 GHz needs new hardware and gives less range than band O, but more than
  band P except through dense vegetation, without an airtime limit. It was
  worked out later, in [LANE_2G4.md](LANE_2G4.md).
- PMR446 allows only handheld equipment.
- A relay helps only where a building or terrain blocks the path.

Independent of radio: the base station already runs an NTRIP caster. Where the
robot has Wi-Fi or LTE, NTRIP gives full-rate corrections with no RF limit.
LoRa can then be the fallback.

## What limits range today

- **Today's link.** Band P allows 5 mW e.r.p. (7 dBm) with no duty-cycle limit.
  The firmware profile is SF5/BW250, with a modelled sensitivity of −116 dBm
  (NF 6.5 dB plus the datasheet SNR limit).
- **Path loss and range.** That gives a 127.3 dB maximum path loss. The
  flat-ground two-ray model turns this into about 575 m at 10 dB margin, with
  the base antenna at 1.5 m and the robot antenna at 0.3 m [E].
- **No antenna-gain loophole.** In band P, transmit antenna gain counts against
  the 5 mW, so a better base antenna does not improve the downlink. It only
  helps the uplink.

Real gardens are not flat ground. With one end near the grass, a path-loss
exponent of about 3–4 is a reasonable assumption (unsourced). The table below
converts extra margin into a range factor, `10^(dB/10n)` [E]:

| Extra margin | n = 2.5 | n = 3 | n = 3.5 | n = 4 |
| ---: | ---: | ---: | ---: | ---: |
| +3 dB | ×1.32 | ×1.26 | ×1.22 | ×1.19 |
| +6 dB | ×1.74 | ×1.58 | ×1.48 | ×1.41 |
| +10 dB | ×2.51 | ×2.15 | ×1.93 | ×1.78 |
| +14.5 dB | ×3.80 | ×3.04 | ×2.60 | ×2.30 |
| +20 dB | ×6.31 | ×4.64 | ×3.73 | ×3.16 |
| +25 dB | ×10.0 | ×6.81 | ×5.18 | ×4.22 |

One reference point: a KU Leuven study at 868 MHz used SX1276 nodes at 1.5 m
and 20 dBm. It reached about 1 km in an urban setting and in dense forest, and
4 km in open line of sight [A].

## Legal options in Sweden

PTSFS 2025:1 chapter 3, read in the PDF. Duty cycle is defined as the
cumulative transmit time over one hour (chapter 2, 1 §).

| Band | § | Power | Access rule | Notes |
| --- | ---: | --- | --- | --- |
| P 869.7–870.0 MHz | 148 | 5 mW e.r.p. | None | Today |
| Q 869.7–870.0 MHz | 149 | 25 mW | ≤1 % or polite access | 36 s/h: too little |
| **O 869.40–869.65 MHz** | **146** | **500 mW** | **≤10 % or polite access** | No application or channel rule |
| 865–868 MHz, data networks | 140 | 500 mW | ≤10 % network access point, ≤2.5 % otherwise | Four 200 kHz channels, automatic power control |
| K, L, M, N | 135–143 | 25 mW | ≤0.1–1 % or polite access | See plan B in the compliance assessment |
| 874–876, 915–921 MHz | — | — | — | Not licence-exempt |
| 2400–2483.5 MHz | 186 / 188 | 25 mW e.i.r.p. / 100 mW e.i.r.p. | None / adaptivity required | New hardware |

### Band O

- **Bandwidth.** EN 300 220-2 V3.3.1 Table 4 gives band O a maximum occupied
  bandwidth of 250 kHz. One emission may use the whole band. LoRa BW125 fits;
  BW250 does not, because its occupied bandwidth exceeds 250 kHz.
- **Duty cycle per band.** EN 300 220-2 clause 4.4.3.2 measures duty cycle per
  permitted frequency band over one hour. Equipment on several bands applies
  "the Duty Cycle limit of each individual band" to its transmissions in that
  band. The same modem may therefore use band O at ≤10 % and band P without
  limit in the same hour. That is the EN reading. PTSFS states each band
  separately and does not say "per band" in words.
- **Polite access is worse here.** It allows 100 s per hour per 200 kHz
  (EN 300 220-2 Table 18). The duty-cycle route allows 360 s per hour.

### 865–868 MHz data networks (§140)

- **Text.** "Högsta effekt: 500 mW e.r.p. Sändningscykel: ≤ 10 % för
  nätanslutningspunkter. Sändningscykel: ≤ 2,5 % i andra fall." Transmissions
  are limited to 865.6–865.8, 866.2–866.4, 866.8–867.0 and 867.4–867.6 MHz, at
  most 200 kHz per channel.
- **Other requirements.** Automatic power control is required, and a spectrum
  access technique matching the harmonised standards must be used.
- **Harmonised standard.** EN 303 659 V1.1.1 (2025-02):
  - A fixed 500 mW network access point (type 2) may use 10 %.
  - A 500 mW mobile terminal node is limited to 0.25 % (Table 13).
  - Adaptive power control is required, with +7 dBm (5 mW) as its power
    limit in Table 14 (clause 4.4.10).
  - A network access point must pass messages between the network and "a
    network or service outside the data network" (clause 4.6.1).
- **Does the base qualify?** It forwards robot telemetry and commands to the
  web UI and Mowgli Connect. That fits the PTSFS definition of
  "nätanslutningspunkt", but this is our reading, not a ruling.
- **Robot.** It would stay in band P or band O for its own transmissions.

### 874–876 and 915–921 MHz

- **PTSFS 2025:1.** It has no exemption between §150 (870.5375–870.6625 MHz,
  utility telemetry) and §151 (880–915 MHz).
- **Frequency plan.** PTSFS 2025:2 lists 870–874.4 and 915–919.4 MHz without
  "Undantag från tillståndsplikt".
- **Orientation plan.** PTS's plan of 2025-11-03 lists those ranges for licensed
  use, and keeps 874.4–876 and 919.4–921 MHz free for the future railway
  system.

### Licences and other bands

- **PTS fees.** The 2026 fee list charges 440 kr per year for a telemetry or
  radio-control network of up to five transmitters. A fixed link below 10 GHz
  costs 942 kr per transmitter per year. Handling time was not found.
- **Amateur radio.** It allows automatic stations with callsign identification
  and a responsible licensee (PTSFS 2025:1 27 §). The traffic must be in
  personal technical interest. Whether an RTK link for a mower fits was not
  settled, so this route was not pursued.
- **433 and 169 MHz (§124, §112).** Both need other hardware and offer no
  advantage.

## What RTK tolerates

- **u-blox ZED-F9P.** The rover uses corrections up to 60 s old by default
  (`CFG-NAVSPG-CONSTR_DGNSSTO`), then falls back. "All observation messages
  must be broadcast at the same rate". 1005/1006 may come less often [A].
- **Emlid.** The official LoRa recipe sends MSM4 at 0.5 Hz (every 2 s) and 1006
  at 0.1 Hz [A].
- **Vendor statements in GPS World.**
  - Trimble: "a fundamental base data rate of, say, 1 Hz, is all that is
    required", and "a lower rate such as 0.5 Hz might be desirable to
    accommodate the radio".
  - CHC: a correction age of 5–10 s is workable.
  - These are qualitative [A].
- **GLONASS.** On the F9P, GLONASS ambiguities stay float without 1230/1033.
  Dropping GLONASS therefore costs satellites, not fixing [A].
- **Not found.** No measurement of fix rate or accuracy at 5 or 10 s intervals
  on a short baseline. The Unicore UM98x RTK timeout is unverified; its vendor
  site failed TLS verification and was not used.

Judgement:

- Every 2 s is established practice.
- Every 5 s is likely fine but must be bench tested on the robot's receiver.
- Every 10 s leaves little margin after a lost packet.

The cheapest content cuts, in order:

1. Drop GLONASS.
2. Drop the third band.
3. Cap satellites per constellation by signal strength.

## What the corrections weigh

### Model

The repository model assumes every satellite tracks every signal. MSM4 frame
sizes per epoch [E]:

| Diet | Content | Frames (B) | Epoch (B) |
| --- | --- | --- | ---: |
| D0 | GPS+Galileo+BeiDou, 2 signals, full sky (11/10/15) | 187, 173, 245 | 605 |
| D1 | Same, capped at 10 satellites | 3 × 173 | 519 |
| D2 | Same, capped at 8 satellites | 3 × 144 | 432 |
| D3 | GPS+Galileo, 2 signals, cap 10 | 2 × 173 | 346 |
| D4 | GPS+Galileo, 2 signals, cap 8 | 2 × 144 | 288 |

- **One packet per constellation.** A frame of up to 174 B fits one LoRa
  fragment. With a cap of 10 satellites on 2 signals (173 B), each
  constellation is then one packet. A lost packet costs one constellation for
  one epoch, not a whole multi-fragment frame.
- **Full sky splits frames.** D0's BeiDou frame (245 B) needs two fragments.

### Real recordings [M]

Two public static-base recordings were re-encoded with an independent MSM
parser and writer. Re-serialising every frame of the RTKLIB recording
reproduced it byte for byte. Every reduced frame passed CRC and parsed with
pyrtcm.

- **A:** `pygnssutils/tests/pygpsdata-rtcm3.log`. GPS, GLONASS, Galileo and
  BeiDou dual-band, MSM7, 158 epochs. A u-blox receiver is likely.
- **B:** `RTKLIB/test/data/rcvraw/GMSD7_20121014.rtcm3`. Trimble NetR9; GPS,
  GLONASS, QZSS and BeiDou with 3–4 signals, MSM7, 257 epochs.

| Variant | A (B/epoch) | B (B/epoch) |
| --- | ---: | ---: |
| MSM7 as received | 871 | 1006 |
| Converted to MSM4 | 480 | 641 |
| MSM4, no GLONASS, cap 8, 2 signals | 326 | 330 |
| MSM4, no GLONASS, cap 8, 1 signal | 236 | 226 |

- **The model is conservative.** Real content was about 20–35 % below it,
  because many satellites carry fewer signals than the receiver can track.
  Recording B has no Galileo, and both recordings are short, so
  re-measure with the real base receiver (`rf_budget --rtcm-recording`).
- **Compression helps little.** Compressing each epoch on its own, as packet
  loss requires, saved 0–4 % on B and 13–16 % on A, mostly A's zero padding.
  - zstd with a dictionary trained on the same receiver saved 20–35 %. With a
    dictionary from the other receiver it saved 2–15 %.
  - Streaming compression saved 26–46 %, but one lost packet breaks it.
- **Content selection is the lever.** Trimble states that its proprietary CMRx
  uses about 30 % less bandwidth than RTCM MSM [A]; it is not an option here.

## Capacity: what fits each profile

Base transmitter airtime for RTCM only. Sizes are from the model, with 1005
every 10 s and the repository's fragment and header overheads [E].

| Diet | P SF5/BW250 1 s | P SF7/BW125 2 s | P SF8/BW125 5 s | O SF5/BW125 2 s | O SF5/BW125 3 s | O SF5/BW125 5 s | O SF6/BW125 5 s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| D0 | 23.3 % | 69.0 % | 50.3 % | 23.6 % | 15.9 % | 9.7 % | 16.4 % |
| D1 | 18.1 % | 53.4 % | 39.1 % | 18.3 % | 12.4 % | 7.6 % | 12.8 % |
| D2 | 15.8 % | 47.3 % | 34.8 % | 16.0 % | 10.8 % | 6.7 % | 11.4 % |
| D3 | 12.2 % | 36.1 % | 26.9 % | 12.4 % | 8.4 % | 5.2 % | 8.8 % |
| D4 | 10.6 % | 32.0 % | 24.0 % | 10.8 % | 7.4 % | 4.6 % | 7.8 % |

**Band P.** There is no legal limit, but the shared half-duplex channel keeps
the repository's 60 % planning ceiling. Usable combinations:

- SF7/BW125 with D2 or D3 every 2 s, or D0 every 3 s (46 %).
- SF8/BW125 with D0 every 5 s, or D3 every 3 s (43 %).

**Band O.** 10 % per transmitter per hour is a hard limit; plan for at most
9 % so a governor never has to drop corrections. Usable combinations at
SF5/BW125:

- D1 or D2 every 5 s.
- D3 or D4 every 3 s.

D4 every 2 s needs 10.8 % with model sizes. It fits (about 8 %) only if the
real base output is as much smaller as in the recordings above. SF6/BW125
adds 2.5 dB but fits only D3/D4 every 5 s.

**Uplink.** Robot telemetry at 1 Hz takes 2 % of airtime at SF5/BW250 and 4 %
at SF5/BW125. In band O the robot has its own 10 %.

## Link budget and range

Maximum path loss uses the repository formula (dipoles at both ends, modelled
sensitivity, receive boosted gain assumed). The 500 mW rows assume 22 dBm
conducted, 1 dB cable and a collinear of at most 5.9 dBd at the base. Transmit
antenna gain counts against e.r.p., and band O has the headroom. Ranges are
two-ray at 10 dB margin for three height pairs [E].

| Case | e.r.p. | Sens. | Max path loss | vs today | 1.5 / 0.3 m | 4 / 0.3 m | 8 / 0.5 m |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| P 5 mW SF5/BW250 (today) | 7.0 dBm | −116.0 | 127.3 dB | 0 | 575 m | 940 m | 1.7 km |
| P 5 mW SF7/BW125 | 7.0 dBm | −124.0 | 135.3 dB | +8.0 | 910 m | 1.5 km | 2.7 km |
| P 5 mW SF8/BW125 | 7.0 dBm | −126.5 | 137.8 dB | +10.5 | 1.05 km | 1.7 km | 3.1 km |
| O 141 mW SF5/BW125 (dipole) | 21.5 dBm | −119.0 | 144.8 dB | +17.5 | 1.6 km | 2.6 km | 4.7 km |
| O 141 mW SF6/BW125 | 21.5 dBm | −121.5 | 147.3 dB | +20.0 | 1.8 km | 3.0 km | 5.4 km |
| O 500 mW SF5/BW125 | 27.0 dBm | −119.0 | 150.3 dB | +23.0 | 2.2 km | 3.5 km | 6.4 km |
| O 500 mW SF6/BW125 | 27.0 dBm | −121.5 | 152.8 dB | +25.5 | 2.5 km | 4.1 km | 7.4 km |

- **Height.** Two-ray height gain is `20·log10(h1·h2)`. Relative to 1.5 m and
  0.3 m:
  - base at 3 m: +6.0 dB;
  - base at 4 m: +8.5 dB;
  - base at 8 m: +14.5 dB;
  - base at 8 m with the robot antenna at 0.5 m: +19.0 dB.
- **What the model ignores.** Buildings and trees are not in the two-ray
  model. Use the n = 3–4 multipliers above for gardens. The two-ray ranges are
  for comparing options.
- **Simulation.** [RF_SIMULATION.md](RF_SIMULATION.md) compares these
  options with a Monte Carlo model of example gardens (obstacles, shadowing,
  fading, packet errors, the band O governor).

### Rx boosted gain

- The SX1262 resets to "Rx Power Saving gain" (register 0x08AC = 0x94).
- RadioLib 7.7.1 enables boosted gain only when `setRxBoostedGainMode(true)` is
  called. The firmware did not call it when this note was written; every
  profile now does.
- The datasheet sensitivity figures, which the model reproduces, are specified
  in boosted gain. The datasheet lists −137 dBm (boosted) against −133 dBm
  (power saving) at SF12/BW125. Those two rows also differ in RF path
  configuration, so the gain setting alone may account for less than 4 dB.
- The cost is about 1 mA more receive current.

### Hardware add-ons

- **LNA on the robot's receive path.** It brings the system noise figure from
  about 6 to about 3 dB, a gain of 2–3 dB once filter and switch losses are
  counted [E]. The Wio-SX1262 has one U.FL port and an internal T/R switch, so
  an external LNA needs its own switching. It gains less than antenna height
  does.
- **External PA at the base for band O.** It reaches 500 mW without a
  high-gain antenna, but needs T/R switching. A collinear is simpler.
- **Robot antenna.** Receive gain is free in every band. In band P the robot's
  conducted power must drop so its own e.r.p. stays at 5 mW.
- **Relay.** A third modem at a high point. On one channel it halves
  throughput, and each hop adds at least one packet of latency. It is worth it
  only where terrain or a building blocks the path.

## Bench test before any LoRa hardware

The RTK question can be answered with the GNSS receivers alone:

1. Record at least 30 minutes of the real base output and feed it to
   `rf_budget --rtcm-recording`.
2. Serve the robot's receiver from the base's NTRIP caster through an
   epoch-aligned decimating, satellite-capping filter.
3. Compare fix rate, time to re-fix and position scatter for D0–D4 every 1, 2,
   3 and 5 s, on the ZED-F9P and on a UM98x.

## What the band O lane would take

**Firmware** (now built as profile 4, `modem_band_o`; see
[the firmware README](../../firmware/lora_radio/README.md#band-o-build))

- A band O profile at 869.525 MHz, SF5/BW125.
- A per-profile e.r.p. guard, with 500 mW for this profile instead of the
  build-wide 5 mW.
- An airtime governor in the modem that enforces ≤10 % over any rolling hour
  (target 9 %) and reports the remaining budget, so no host bug can exceed it.
  A write-ahead ledger in flash carries its airtime across resets; without a
  usable record (first boot of the image) it transmits nothing for an hour.

**Base host**

Now available as `rtcm.filter` settings, off by default; see
[host/README.md](../../host/README.md#thinning-for-lower-capacity-radio-profiles).

- Epoch-aligned decimation, choosing epochs by GNSS time. A per-type
  `min_interval_s` can drift between constellations of the same epoch.
- An MSM re-encoder that drops signals and caps satellites by CNR. It gives up
  the byte-exact guarantee: the robot receives valid but different frames.

**Robot**

- A different receive profile. Reassembly is unchanged.

**Tooling and compliance**

- Plans for these profiles in `rf_budget`.
- An e.r.p. measurement with the chosen antenna.
- A duty-cycle measurement on real traffic.

## Not verified

- **Measurements.** Any range, antenna, LNA or e.r.p. measurement.
- **RTK.** Fix quality at 2–5 s intervals or with capped content on the
  robot's receiver. The UM98x RTK timeout.
- **Content size.** The real base receiver's MSM4 size under the Swedish sky.
- **Legal reading.** Whether the base counts as a network access point under
  §140, and whether a home-built device using two bands in the same hour would
  be assessed per band.
- **Licences.** PTS licence handling time, and whether PTSFS 2026:4 changed
  the fees from 2026-10-01.

## Sources

- PTSFS 2025:1 (licence exemptions):
  <https://pts.se/contentassets/b05c8a7d01a64783aafc6a19e1b78590/ptsfs-2025-1-foreskrifter-om-undantag-fran-tillstandsplikt-for-anvandning-av-vissa-radiosandare.pdf>
- PTSFS 2025:2 (frequency plan):
  <https://pts.se/contentassets/741c9d2c91284286a22e307bd41a4fb6/post-och-telestyrelsens-allmanna-rad-ptsfs-2025-2-om-den-svenska-frekvensplanen.pdf>
- PTS orientation plan 2025-11-03:
  <https://pts.se/contentassets/206dc039ca8d4c01a489a64c1cdf2bf9/orientation-plan-_-2025-11-03.pdf>
- PTS licence fees: <https://pts.se/radio/radiotillstand/avgifter-for-radiotillstand/>
- ETSI EN 300 220-2 V3.3.1:
  <https://www.etsi.org/deliver/etsi_en/300200_300299/30022002/03.03.01_30/en_30022002v030301va.pdf>
- ETSI EN 303 659 V1.1.1:
  <https://www.etsi.org/deliver/etsi_en/303600_303699/303659/01.01.01_60/en_303659v010101p.pdf>
- Semtech SX1261/2 datasheet rev. 2.1 (Table 3-8, section 9.6).
- Seeed Wio-SX1262 module datasheet:
  <https://files.seeedstudio.com/products/SenseCAP/Wio_SX1262/Wio-SX1262_Module_Datasheet.pdf>
- u-blox ZED-F9P Integration Manual UBX-18010802:
  <https://content.u-blox.com/sites/default/files/ZED-F9P_IntegrationManual_UBX-18010802.pdf>
- Emlid Reach RS3 RTK over LoRa:
  <https://docs.emlid.com/reachrs3/rtk-quickstart/reachrs3-kit/rtk-over-lora/>
- GPS World, "High-rate RTK: helpful or hypeful?":
  <https://www.gpsworld.com/high-rate-rtk-helpful-or-hypeful/>
- Callebaut et al., 868 MHz LoRa at 1.5 m: <https://arxiv.org/abs/1909.08300>
- Public RTCM recordings:
  <https://raw.githubusercontent.com/semuconsulting/pygnssutils/HEAD/tests/pygpsdata-rtcm3.log>
  and
  <https://raw.githubusercontent.com/rtklibexplorer/RTKLIB/HEAD/test/data/rcvraw/GMSD7_20121014.rtcm3>
