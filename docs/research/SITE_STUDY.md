# Short-range sites: the kit antenna, orientation and the best RTK link

Date: 2026-12-12

Status: calculation and simulation only. No antenna, radio or receiver was
measured, and the link model is not calibrated against field data. The
evidence behind each statement is labelled:

- **[A]** taken from a cited source and not checked here;
- **[C]** read in this repository's source code;
- **[E]** arithmetic with the repository's airtime, e.r.p. and link models;
- **[S-RF]** Monte Carlo runs of `tools/rf_sim`
  ([RF_SIMULATION.md](RF_SIMULATION.md)), six independent shadowing and
  fading realisations per case;
- **[S-RTK]** the RTKLIB results of
  [RTK_CORRECTION_SIM.md](RTK_CORRECTION_SIM.md);
- **[As]** an assumption made for this study, with no source.

The question: with the antennas that ship with the XIAO ESP32-S3 and
Wio-SX1262 kit, which link setting and which antenna arrangement give the
most reliable RTK on two kinds of site?

- **Home**: a garden up to about 100 m from a house, the base modem indoors
  on the upper floor, the house between the base and part of the lawn.
- **Open field**: up to about 400 m with nothing in the way, the base antenna
  low (it may have to be protected) or a few metres up.

"Reliable" here means what the robot needs: RTK Fixed quickly after a start,
and never a fall back to float because too few corrections arrived. The
update rate itself is not a goal.

## Answer

Area shares below are the share of the robot's path where the correction
age stays under 5 s at least 99 % of the time, with the kit antenna's gain
declared in the build ([Power and build flags](#power-and-build-flags-e))
unless a line says otherwise.

- **The kit antenna is a small flexible printed (FPC) antenna, not a
  patch** [A]. The kit's documentation gives 0.04 dBi peak gain,
  40 × 7 × 1 mm, a 50 mm IPEX cable, and calls it "only for testing". It is
  about 0.12 wavelength long, so it radiates like a short dipole: a ring
  around its long axis, with nulls off both ends. What matters is which way
  that axis points [E].
- **Keep both antennas upright.** [E, S-RF]
  - With the robot's antenna lying flat, the link loses about the
    environment's cross-polarisation discrimination: 8 dB with the assumed
    home clutter, 15 dB in the open. Two flat antennas are only good when
    they happen to be parallel and broadside, which a turning mower does
    not keep.
  - Flat at the robot was the largest single loss in the sweep: on the open
    field at 300–400 m with the base at 1 m, band P went from 99 % of the
    area to 1–6 %.
- **Keep today's profile: band P, SF5/BW250, the full four-constellation
  MSM4 set every second.** [S-RF, S-RTK, E]
  - Full content gives the fastest first fix in the RTK simulation (median
    28–32 s against 32–36 s for three constellations and 42 s for GPS +
    Galileo).
  - No slower band P profile beat SF5 or SF6 at BW250 every second in any
    case simulated. The slower ones lost most under interference, because
    their longer packets are hit more often.
  - SF6/BW250 every second adds 2.5 dB and was the best band P option at the
    margins. With telemetry it takes 68 % shared channel occupancy, over the
    repository's 60 % planning ceiling, so it is not a default.
- **Home, base indoors upstairs, kit antennas upright.** [S-RF]
  - The lawn on the window side passed everywhere, for every wall loss
    simulated (6–30 dB per exterior wall).
  - The lawn behind the house passed with walls of up to 20 dB (98 % of the
    area). With 30 dB walls today's profile covered 74 % of it, band O
    (GPS + Galileo every 3 s) 96 %.
  - A 2 dBi rod on a short mast above the roof passed everywhere, for every
    option.
- **Open field, kit antennas upright.** [S-RF]
  - Base at 1 m or higher: 97–100 % of the area out to 400 m for every band
    P option every second.
  - Base at 0.5 m: today's profile 78 % at 300–400 m (SF6/BW250 94 %).
- **Declare the kit antenna's gain to get 2 dB back** [E]. Today's build
  flags assume a dipole (2.15 dBi). With the FPC the radio may run at +6 dBm
  for 3.9 dBm e.r.p., the same 3 dB margin below 5 mW, instead of 1.9 dBm.
- **Check the house for Z-Wave** [A, S-RF]. European Z-Wave uses 868.4 and
  869.85 MHz, and 869.85 MHz is band P's channel. Its short frames cost
  today's profile 3 points of the area behind the house, and SF6/BW125
  every 3 s 59 points. Band O at 869.525 MHz is clear of Z-Wave.

## The kit antenna [A, E]

| | Kit FPC antenna | 2 dBi rod (sold separately) |
| --- | --- | --- |
| Type | Flexible printed strip, adhesive back | External rod, SMA |
| Size | 40 × 7 × 1 mm | 195 × 12 × 12 mm |
| Peak gain | 0.04 dBi | 2 dBi |
| Feed | 50 mm IPEX cable | 120 mm SMA-to-IPEX cable |
| Pattern used here | Short dipole along the strip, 1.76 dBi directivity | Half-wave dipole |
| Install loss assumed | 2 dB per end (enclosure, board, USB cable) [As] | 0.5 dB per end [As] |

Source: Seeed Studio's wiki page for the Wio-SX1262 with XIAO ESP32-S3 kit
(part list and recommended accessories).

A patch would have a ground plate and radiate mostly to one side; this
antenna has neither. At 869.85 MHz the wavelength is 345 mm, so the 40 mm
strip is about 0.12 λ: electrically short. Its pattern is close to that of a
short dipole along the strip, and the quoted peak gain is about 1.7 dB below
a lossless short dipole's 1.76 dBi. The module's ground and the feed cable
also radiate, which fills the nulls a little in practice; the model keeps the
ideal pattern.

Two consequences:

- the polarisation is along the strip: stuck upright, it is vertically
  polarised and radiates evenly toward the horizon in every direction;
- lying flat, it is horizontally polarised and has nulls in the two
  directions its ends point to.

### Orientation [E]

`python -m tools.rf_sim.site_study orient` evaluates the two-ray model with
both kit antennas over medium-dry ground, against both antennas upright. The
robot's antenna is at 0.35 m; the base is at 4.5 m for 40 and 100 m and at
1 m for 400 m:

| Orientation | 40 m, XPD 8 dB | 40 m, XPD 15 dB | 100 m, XPD 8 dB | 100 m, XPD 15 dB | 400 m, XPD 8 dB | 400 m, XPD 15 dB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Both upright | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| Robot flat, broadside | +8.0 | +15.0 | +8.0 | +15.0 | +8.0 | +15.0 |
| Robot flat, pointing at the base | +7.7 | +13.5 | +7.6 | +13.2 | +7.6 | +13.4 |
| Both flat, parallel, broadside | −2.1 | −2.1 | +0.1 | +0.1 | +2.2 | +2.2 |
| Both flat, parallel, 45° | +2.8 | +3.6 | +4.4 | +5.7 | +5.7 | +7.6 |
| Both flat, crossed | +8.0 | +15.0 | +8.0 | +15.0 | +8.0 | +15.0 |

In free space a vertical and a horizontal antenna would not couple at all.
Real surroundings scatter some power into the other polarisation; the
cross-polarisation discrimination (XPD) says how much less that is. The model
gives a mismatched pair the power that the polarisation-matched pair would
have, less the XPD, scaled by how far the match falls short. The XPD values
are assumptions (8 dB around a house, 15 dB in the open) [As]; they are the
main unknown in this table and the first thing the test plan below measures.

Two flat antennas do well only when they are parallel and broadside to each
other. At 400 m even that is worse than upright, because horizontally
polarised waves reflect off the ground with a coefficient close to −1 at
every angle and the ground ray cancels more of the direct one. At 45° the
loss is 3–8 dB. A mower turns, so flat antennas wander through all of these.

## Power and build flags [E]

Band P keeps the firmware's deliberate 3 dB margin below 5 mW (6.99 dBm
e.r.p., see [HARDWARE.md](../HARDWARE.md#erp-guard-and-build-flags)). Band
O runs at the SX1262's +22 dBm.

| Antenna | Band P setting | Band P e.r.p. | Band O e.r.p. |
| --- | --- | ---: | ---: |
| Kit FPC, today's flags (dipole declared) | +4 dBm | 1.89 dBm (1.5 mW) | 19.89 dBm (97 mW) |
| Kit FPC, its gain declared | +6 dBm | 3.89 dBm (2.4 mW) | 19.89 dBm (97 mW) |
| 2 dBi rod, 0.3 dB cable | +4 dBm | 3.55 dBm (2.3 mW) | 21.55 dBm (143 mW) |

For the kit antenna in band P:

```bash
PLATFORMIO_BUILD_FLAGS="-D MOWGLI_LORA_TX_POWER_DBM=6 \
  -D MOWGLI_LORA_ANTENNA_GAIN_CDBI=4" \
  uvx --with intelhex platformio run -e modem
```

The build computes 600 + 4 − 215 = 389 cdBm, 3.1 dB under the limit. The
guard trusts the declared gain; 0.04 dBi is the manufacturer's peak figure,
and detuning by the enclosure only lowers it.

## Sites and options [As]

| | Home | Open field |
| --- | --- | --- |
| Base | Indoors, upper floor, 4.5 m, 1 m behind the front wall of a 12 × 10 m, 7 m house | 0.5, 1, 2 or 4 m above the ground |
| Robot path | Front lawn 5–40 m (window side); back lawn 14–100 m behind the house; 0.4 m/s | Stripes 20–400 m from the base; 0.5 m/s |
| Walls | 6, 12, 20 or 30 dB per exterior wall, 0.8 dB/m inside | none |
| Robot antenna | 0.35 m | 0.35 m |
| Shadowing | σ 5 dB, 8 m decorrelation | σ 3 dB, 20 m |
| Fading | Rician K 6 dB (Rayleigh behind the house) | Rician K 9 dB |
| XPD | 8 dB | 15 dB |
| Interference | none; Z-Wave in the house; moderate | none; light |

Ground is `medium_dry` with 3 cm roughness, the receivers use boosted gain,
and each case drives the path twice per realisation. The base moves to
outside the front wall (same height) or to a mast 1.5 m above the ridge in
two of the antenna setups.

Interference, as bursts with an 8 dB spread in power:

| Level | Occupancy | Burst | Mean power at robot / base | Bands |
| --- | ---: | ---: | --- | --- |
| Light | 1 % | 100 ms | −105 / −105 dBm | P and O |
| Z-Wave in the house | 1 % | 8 ms | −95 / −70 dBm | P only |
| Moderate | 5 % | 200 ms | −100 / −100 dBm | P and O |

Every option carries the full four-constellation MSM4 set (GPS, GLONASS,
Galileo, BeiDou, with 1005 and 1230) where its band allows it. Band O cannot:
the full set every 5 s would take 14.4 % of the hour against a 9 % target.

| Option | Sensitivity | Base airtime | Median first fix [S-RTK] |
| --- | ---: | ---: | --- |
| P SF5/BW250, full, every 1 s (today) | −116.0 dBm | 35.9 % | 28–32 s |
| P SF6/BW250, full, every 1 s | −118.5 dBm | 61.0 % | 28–32 s |
| P SF7/BW250, full, every 2 s | −121.0 dBm | 53.1 % | 28–32 s |
| P SF6/BW125, full, every 3 s | −121.5 dBm | 41.6 % | 28–32 s |
| O SF5/BW125, GPS + Galileo (D3), every 3 s | −118.5 dBm | 8.4 % | 42 s |
| O SF5/BW125, three constellations (D1), every 5 s | −118.5 dBm | 7.6 % | 32–36 s |

The first-fix column is RTK_CORRECTION_SIM.md's content table (two baseline
pairs). It found the interval between 1 and 3 s made essentially no
difference to the first fix; content did.

### Criteria

Each 5 m map cell, in each realisation, either meets a criterion or not. The
tables give the share of cells that do, as **best/good**:

- **best**: the correction age exceeds 5 s at most 1 % of the time;
- **good**: it exceeds 10 s at most 1 % of the time.

In the RTK simulation a held fix survived gaps of up to 60 s, so neither
criterion is the edge of RTK. They are margins against float: a link that
meets "good" almost never leaves the rover more than a few epochs without
corrections. "Best" structurally penalises the 2–3 s intervals, where one
lost epoch already passes 5 s, and is impossible every 5 s, where the
airtime alone pushes the age past 5 s; compare those options on "good".

## Results [S-RF]

`python -m tools.rf_sim.site_study sweep` (seeds 1–6). Today's flags means
+4 dBm with a dipole declared; all other rows use the e.r.p. in the table
above.

### Home

Front lawn, kit antennas upright, no interference: every band P option every
1 s and band O D3 passed 100/100 at every wall loss. SF7 every 2 s and SF6
every 3 s dropped to 98/100 and 95/100 at 30 dB.

Back lawn, kit antennas upright, no interference, by wall loss:

| Option | 6 dB | 12 dB | 20 dB | 30 dB |
| --- | ---: | ---: | ---: | ---: |
| P SF5/BW250 1 s, today's flags | 100/100 | 100/100 | 95/100 | 65/86 |
| P SF5/BW250 1 s | 100/100 | 100/100 | 98/100 | 74/90 |
| P SF6/BW250 1 s | 100/100 | 100/100 | 98/100 | 76/92 |
| P SF7/BW250 2 s | 100/100 | 98/100 | 89/100 | 53/85 |
| P SF6/BW125 3 s | 98/100 | 95/100 | 79/97 | 41/73 |
| O D3 3 s | 100/100 | 100/100 | 99/100 | 96/100 |
| O D1 5 s | 2/100 | 2/100 | 2/100 | 2/96 |

Back lawn by antenna setup, 30 dB walls:

| Option | FPC upright | FPC, robot's flat | FPC, base's flat | Rods upright | Rods, base outside | Rods, base above roof |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| P SF5/BW250 1 s, today's flags | 65/86 | 30/50 | 30/50 | 88/98 | 91/98 | 100/100 |
| P SF5/BW250 1 s | 74/90 | 38/60 | 37/60 | 88/98 | 90/98 | 100/100 |
| P SF6/BW250 1 s | 76/92 | 43/63 | 43/63 | 89/98 | 92/98 | 100/100 |
| P SF7/BW250 2 s | 53/85 | 21/52 | 20/52 | 73/95 | 83/95 | 100/100 |
| P SF6/BW125 3 s | 41/73 | 12/37 | 12/37 | 58/86 | 73/91 | 100/100 |
| O D3 3 s | 96/100 | 84/100 | 84/100 | 99/100 | 99/100 | 100/100 |

At 20 dB walls the same pattern is milder: a flat FPC at either end costs
today's profile 16 points (98 → 82), rods upright indoors reach 99/100, and
the rods above the roof 100/100 for every option.

Back lawn, kit antennas upright, 12 dB walls, by interference:

| Option | None | Z-Wave in the house | Moderate |
| --- | ---: | ---: | ---: |
| P SF5/BW250 1 s | 100/100 | 97/100 | 99/100 |
| P SF6/BW250 1 s | 100/100 | 96/100 | 99/100 |
| P SF7/BW250 2 s | 98/100 | 62/97 | 89/100 |
| P SF6/BW125 3 s | 95/100 | 36/75 | 68/94 |
| O D3 3 s | 100/100 | 100/100 | 99/100 |

### Open field

Kit antennas upright, no interference: every option passed 100/100 out to
200 m at every base height, and from 1 m up out to 300 m. At 300–400 m:

| Option | Base 0.5 m | 1 m | 2 m | 4 m |
| --- | ---: | ---: | ---: | ---: |
| P SF5/BW250 1 s, today's flags | 60/76 | 97/99 | 100/100 | 100/100 |
| P SF5/BW250 1 s | 78/91 | 99/100 | 100/100 | 100/100 |
| P SF6/BW250 1 s | 94/99 | 100/100 | 100/100 | 100/100 |
| P SF7/BW250 2 s | 84/98 | 97/100 | 100/100 | 100/100 |
| P SF6/BW125 3 s | 81/96 | 98/100 | 100/100 | 100/100 |
| O D3 3 s | 100/100 | 100/100 | 100/100 | 100/100 |

300–400 m, base at 1 m, by antenna setup:

| Option | FPC upright | FPC, robot's flat | FPC, base's flat | Rods upright |
| --- | ---: | ---: | ---: | ---: |
| P SF5/BW250 1 s, today's flags | 97/99 | 0/0 | 0/0 | 100/100 |
| P SF5/BW250 1 s | 99/100 | 1/3 | 1/3 | 100/100 |
| P SF6/BW250 1 s | 100/100 | 6/11 | 4/8 | 100/100 |
| P SF7/BW250 2 s | 97/100 | 4/15 | 3/13 | 100/100 |
| P SF6/BW125 3 s | 98/100 | 4/12 | 2/10 | 100/100 |
| O D3 3 s | 100/100 | 98/100 | 98/100 | 100/100 |

With light interference at 300–400 m the band P options every second kept
their figures within 5 points, while SF7 every 2 s fell to 59–99 % "best"
and SF6/BW125 every 3 s to 35–92 %, depending on the base height.

## What this means for RTK

- **Content sets the time to first fix, not the rate** [S-RTK]. Every band P
  option here carries the full set, so they all fix equally fast once the
  corrections arrive. Band O's D3 costs about 10–14 s more per cold start;
  it is the option for where band P does not reach, not an upgrade.
- **Every second is margin, not waste** [S-RF]. On a weak link a lost epoch
  is replaced a second later. Slower intervals do not buy enough sensitivity
  to make up for that, and their long packets are the ones interference
  hits.
- **The station position message bounds the first fix** [A, C, E]. The
  rover attempts no ambiguity fix before it has received 1005 or 1006, and
  fixes GLONASS ambiguities only with 1230 or 1033 (u-blox ZED-F9P
  integration manual, section 3.1.5.5). The base filter therefore now
  forwards 1005/1006/1230 every 2 s on band P instead of every 10 s: a cold
  start waits about 1 s for them on average instead of 5 s, and at most 2 s
  instead of 10 s (one more interval for each one lost). It costs 1.7 points
  of base airtime (37.6 % instead of 35.9 %). A thinned filter (band O) keeps
  10 s, because 2 s would take about 2 points of its 9 % budget. The sweep
  above used 10 s; the station messages do not count towards the correction
  age, so its results stand.

## Recommendations

1. Keep band P, SF5/BW250, the full four-constellation set every second.
2. Mount both kit antennas upright, at the robot on the outside of the
   enclosure if it can be protected, and away from the battery and motors.
3. Build with the kit antenna's gain declared (+6 dBm, 4 cdBi).
4. Home: put the base by an upstairs window facing the lawn that matters
   most. For a lawn behind the house, mount the base antenna above the roof
   (a 2 dBi rod on a short mast was the one setup that passed everywhere;
   see [what to buy](../ANTENNA_AND_RANGE.md#what-to-buy)).
5. Open field: the base antenna at 1 m or higher; 2 m if the robot's antenna
   cannot be kept upright.
6. If band P still falls short after these, switch both ends to band O,
   GPS + Galileo every 3 s.

## Test plan

Use the walk test in [HIL_RUNBOOK.md](../HIL_RUNBOOK.md) for RSSI, SNR and
PER, and the robot service's counters for epoch delivery and correction age.
On the rover, record RTK fix share, time to first fix from a cold start and
horizontal accuracy. Change one thing at a time and repeat the same walk.

1. **Orientation.** At the far edge of each site, robot antenna upright
   against flat, same spot, both headings. The RSSI difference measures the
   XPD this study assumed (8–15 dB).
2. **Base placement.** Home: indoors by the window, outside under the eaves,
   above the roof. Field: 0.5, 1 and 2 m.
3. **SF5 against SF6** at BW250 where the margin is thinnest, with the full
   set every second. If SF6 is clearly better, measure the RTK result with a
   three-constellation set, which brings it under the planning ceiling.
4. **Station messages every 2 s against every 10 s**: time to first fix
   over at least ten cold starts each, with a per-type override
   (`rtcm.filter.types: {1005: {min_interval_s: 10}, 1230: {min_interval_s:
   10}}`) for the 10 s runs. Keep 2 s if it is faster, as the arithmetic
   above expects.
5. **Band O D3 every 3 s**, only where band P falls short: compare time to
   first fix over at least ten cold starts per lane.
6. **Z-Wave.** List Z-Wave devices in the house, or watch 869.85 MHz on a
   receiver with both modems off. With the base transmitting, check that the
   Z-Wave devices still respond normally: the base occupies the channel 38 %
   of the time.

## Limitations

- **The antenna figures are the manufacturer's and an idealised pattern.**
  Detuning by the enclosure, the board and the feed cable is a guess
  (2 dB per end), and so are the XPD values. Both move the margin by several
  decibels.
- **Generic sites.** One box-shaped house with no neighbours, trees, fences
  or terrain; an open field that is flat. The simulator accepts a terrain
  grid (see [RF_SIMULATION.md](RF_SIMULATION.md#terrain)), but no site here
  uses one. Neighbouring houses between the base and a far lawn change the
  answer completely; simulate the real layout before relying on it.
- **Interference** is three invented levels. Measure the real channel.
- **The criteria are age proxies.** The rover's fix was not simulated with
  these exact loss patterns; the link to RTK goes through RTK_CORRECTION_SIM.md.

## Reproduce

```bash
python -m tools.rf_sim.site_study orient
python -m tools.rf_sim.site_study sweep --workers 8 --json out/site.json
```

The sweep takes about a minute on 14 cores. The site geometry, the setups
and the interference levels are constants at the top of
`tools/rf_sim/site_study.py`.

## Sources

- Seeed Studio, "Wio-SX1262 with XIAO ESP32S3 kit" (wiki): part list and
  recommended accessories,
  <https://wiki.seeedstudio.com/wio_sx1262_with_xiao_esp32s3_kit/>.
- u-blox, ZED-F9P integration manual (UBX-18010802), section 3.1.5.5,
  RTCM corrections for the rover and the base,
  <https://content.u-blox.com/sites/default/files/ZED-F9P_IntegrationManual_UBX-18010802.pdf>.
- Z-Wave radio frequencies by region (CEPT: 868.4 and 869.85 MHz),
  <https://en.wikipedia.org/wiki/Z-Wave#Radio_frequencies>.
- C. A. Balanis, *Antenna Theory*, 4th ed., Wiley 2016, chapter 4 (small
  and half-wavelength dipoles).
- ITU-R P.2040 (ground constants), as in RF_SIMULATION.md.
