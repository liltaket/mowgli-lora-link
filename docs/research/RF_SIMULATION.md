# Monte Carlo simulation of the correction link

Date: 2026-12-12

Status: **simulation only.** No radio, antenna or GNSS receiver was measured.
Every number in the results sections is model output from `tools/rf_sim`,
driven by the assumptions listed in [Parameters](#parameters). Treat the
results as a comparison of options under stated assumptions, not as a range
prediction, until the model has been calibrated with `range_probe` walk logs
(see [Calibration](#calibrating-with-field-data)).

Labels:

- **[S]** simulation output of `tools/rf_sim` (seed and command given);
- **[A]** taken from a cited source and not checked here;
- **[As]** assumption made for this study, with no source.

## Answer

All of this is simulation [S] under the assumptions in
[Parameters](#parameters); none of it is measured.

- **The example gardens are mostly within reach of every option.** Averaged
  over each garden, every option keeps the correction age at or below 10 s
  at least 99.4 % of the time with Rx boosted gain. The gardens are short
  (up to 150 m behind a house, 400 m through 80 m of woodland) or open (up
  to 1.5 km of flat grass). The options differ at the edges and once the
  assumptions turn pessimistic.
- **Today's profile (band P, SF5/BW250, full MSM4 every 1 s) loses the most
  epochs.** Each epoch is 7 fragments at the least sensitive SF, so it
  delivers 91–97 % of epochs. Its 1 s interval hides most losses: the age
  stays under 5 s more than 99 % of the time. Its reach (see
  [Outputs](#outputs)) on the open lawn is 1300 m with the base at 4 m,
  875 m with the base at 1.5 m and 925 m with 6 dB of unmodelled loss.
- **Rx boosted gain matters.** Power-saving gain (the chip's reset default,
  modelled as +3 dB noise figure) cuts today's open-lawn reach from 1300 to
  1125 m and raises P(age > 10 s) several-fold for the band P options. A
  robot LNA (system NF 3.4 dB) lifts it to 1475 m.
- **Height is the cheapest gain.** With the base at 8 m instead of 3–4 m
  every option except SF8 (in the wooded garden) reaches the whole of all
  three gardens. At 1.5 m band P options lose up to half their reach.
- **Sparse band P (SF7/BW125, D2 every 2 s)** is nearly as robust as band O
  in the example gardens and keeps the age under 5 s almost all the time, at
  47 % airtime. **SF8 every 5 s is fragile**: one lost epoch already makes
  the age exceed 10 s, and its long packets are the most exposed to
  interference bursts (reach 575 m instead of 1.5 km with 1 % co-channel
  occupancy at −105 dBm).
- **Band O has margin that the examples do not use.** In every sensitivity
  case its epoch delivery stayed at 99.7 % or better. Only with 15–20 dB of
  extra loss and the base at 1.5 m do its options lose coverage; there the
  490 mW collinear still reaches 875–1150 m, against 275–375 m for today's
  profile. Within band O, D3 every 3 s gives lower ages than D2 every 5 s.
  With a 5 s interval the age exceeds 5 s at least 7 % of the time even on
  a perfect link, because each burst takes airtime.
- **The governor never skips an epoch** for the built-in band O options
  (6.7–8.4 % airtime against a 9 % target). Its exact rolling-hour check
  stayed within 10 % under four hours of adversarial load in the unit tests.

The model leaves out what will decide the choice: terrain, grass, the mower
body, real wall losses and real interference. Walk-test the real garden with
`range_probe` and fit the model to it before choosing.

## Running it

```bash
python -m tools.rf_sim options                       # built-in radio options
python -m tools.rf_sim run tools/rf_sim/scenarios/open_lawn.yaml
python -m tools.rf_sim run tools/rf_sim/scenarios/suburban_house.yaml \
    --option p-today --option o141-d3-3s --receiver boosted \
    --csv out/suburban.csv --svg out/maps --seed 2
python -m tools.rf_sim run tools/rf_sim/scenarios/wooded_edge.yaml \
    --base-height-m 8 --sigma-db 8 --extra-loss-db 6   # sensitivity overrides
python -m tools.rf_sim fit walk.csv --tx-erp-dbm 6.99 --rx-gain-dbi 2.15
python -m tools.rf_sim.site_study orient                 # short-range sites,
python -m tools.rf_sim.site_study sweep --workers 8      # see SITE_STUDY.md
```

`run` prints one row per option and receiver setup. `--csv` writes one row
per position (or map cell for a moving robot), `--json` everything, and
`--svg` one plan-view map per result, coloured by epoch delivery. Results are
deterministic for a given scenario and seed. With every option and receiver
setup the three examples take about 10–35 s each on a desktop CPU;
`--option` and `--receiver` narrow a run.

## Model

### Overview

For every run the simulator draws a new shadowing field over the garden. The
base then sends each correction epoch as the application does: every MSM
frame is split into fragments of at most 174 RTCM bytes, and the fragments
go out back to back with the measured 13 ms host gap
(`rf_budget.HOST_OVERHEAD_S`). For each fragment the robot's SINR is

```text
SINR = P_rx - S(x, y) + 10 log10(g) - 10 log10(N + I)          [dB]
P_rx = e.r.p. + 2.15 - L_prop(d, h_b, h_r, patterns) - A_terrain - A_obst - A_extra + G_rx
```

with `S` the shadowing value at the robot's position, `g` the packet's fading
power gain, `N` the noise and `I` an interference burst when one overlaps.
The packet arrives with probability `1 - PER(SINR, SF, CR, length)`. A frame
is lost if any of its fragments is lost. An epoch is complete when all its
MSM frames arrive. The robot answers with telemetry in the quiet window after
the burst, as `host/mowgli_lora/robot_control.py` does (6 ms after the last
MSM frame if it heard it, otherwise after the profile's quiet time: 120 ms at
SF5/BW250, longer for slower packets). The tables below were made with 120 ms
for every option; a re-run of `p-sf8-d0` and `o141-d3-3s` in `wooded_edge`
changed no coverage or uplink figure.

Two robot layouts exist:

- **points**: the robot stands still at each point for `dwell_s` per run
  (radial lines and grids). Shadowing then gives one value per point and
  run, so several runs are needed.
- **path**: the robot drives a polyline back and forth at `speed_m_s`
  (for example mowing stripes). Statistics are kept per map cell.

### Propagation

Free space (ITU-R P.525-4 eq. (1)):

```text
L_fs = 20 log10(4 pi d / lambda)          (91.2 dB at 1 km and 868 MHz)
```

Two-ray over flat ground, exact, with a complex reflection coefficient for
vertical polarisation (Parsons, *The Mobile Radio Propagation Channel*,
section 2.4; Rappaport, *Wireless Communications*, section 4.6):

```text
E/E0 = F_t(t1) F_r(t1) exp(-j k r1)/r1 + Gamma_v rho_s F_t(t2) F_r(t2) exp(-j k r2)/r2
L    = -20 log10(lambda/(4 pi) |E/E0|)
r1 = sqrt(d^2 + (h_b - h_r)^2),  r2 = sqrt(d^2 + (h_b + h_r)^2),  tan(psi) = (h_b + h_r)/d
Gamma_v = (eps_c sin psi - sqrt(eps_c - cos^2 psi)) / (eps_c sin psi + sqrt(eps_c - cos^2 psi))
eps_c = eps_r - j 60 sigma lambda                                   (ITU-R P.527)
rho_s = exp(-8 (pi h_rms sin psi / lambda)^2)                        (Ament 1953)
```

`F` are the antennas' normalised elevation field patterns: a half-wave dipole
`cos(pi/2 sin e)/cos e`, and the collinear modelled as an in-phase vertical
array of half-wave dipoles spaced half a wavelength, with as many elements
as its gain implies (four for 5.9 dBd). An electrically short element (the
kit's FPC antenna, see [SITE_STUDY.md](SITE_STUDY.md)) uses the short
dipole's `cos e`. The peak gains are added separately. These patterns are
idealised, not product measurements.

With `Gamma = -1` the expression tends to the textbook
`40 log10 d - 20 log10(h_b h_r)` (a unit test checks this). Over real ground
with vertical polarisation it keeps a constant offset of about 2 dB below
that asymptote at the heights used here, because the reflection coefficient
departs from −1 in proportion to the grazing angle: low antennas behave as if
raised to a minimum effective height. Up to the breakpoint the model also
reproduces the interference lobes at short range, which the asymptote cannot.

A `log_distance` model, `L = L(d0) + 10 n log10(d/d0)`, replaces two-ray once
field data has been fitted (see [Calibration](#calibrating-with-field-data)).

#### Antenna orientation

Each antenna has an axis: vertical, or horizontal at a compass bearing (the
base's `antenna_bearing_deg`, or the robot's mount angle relative to its
heading, which the path gives). With an axis that is not vertical, two-ray
becomes a vector sum:

```text
c = (F(a_t) a_t_perp(u_t)) . (F(a_r) a_r_perp(u_r))     per ray, a_perp the axis
                                                        component across the ray
ground ray: split into TE and TM parts with Gamma_h and Gamma_v
E/E0 = c1 exp(-j k r1)/r1 + rho_s (c2_TE Gamma_h + c2_TM Gamma_v) exp(-j k r2)/r2
```

Real surroundings scatter some power into the other polarisation. With
`P_vv` the power of the same link with both antennas vertical, the model adds

```text
P_x = (1 - (c1 / c1_vv)^2) 10^(-XPD/10) P_vv
```

so a crossed pair loses about the cross-polarisation discrimination `XPD`
(environment key `xpd_db`, default 10 dB [As]), and a matched pair loses
nothing. With both axes vertical the expression is exactly the scalar
two-ray above (a unit test compares the two). Free space and `log_distance`
apply the direct ray's coupling and the same floor as an extra loss.

### Obstacles

Obstacles are plan-view polygons with a height. Along the straight
base–robot ray each obstacle offers up to four paths, combined as incoherent
power (`L = -10 log10 sum 10^(-L_i/10)`):

- **through**: walls, `n_walls × wall_loss + interior_loss × length`, or
  vegetation over the depth the ray spends inside the footprint below its
  top;
- **over**: knife-edge diffraction over the roof or canopy edges where the
  ray enters and leaves the footprint;
- **left and right**: knife-edge diffraction around the footprint's corners
  in the horizontal plane.

A base inside a building's footprint and below its height (a modem
indoors) has only the through path: diffraction over or around a building
needs the transmitter outside it.

Knife edge, ITU-R P.526-15 eqs. (26) and (31):

```text
v = h sqrt(2/lambda (1/d1 + 1/d2))
J(v) = 6.9 + 20 log10( sqrt((v - 0.1)^2 + 1) + v - 0.1 )   for v > -0.78, else 0
J(0) = 6.0 dB
```

Several edges of one obstacle use the Deygout (1966) construction: the edge
with the largest `v` first, then the largest on each side against the
principal edge, three edges at most.

Vegetation, ITU-R P.833-10:

```text
terminal inside woodland (eq. (1)):  A = Am (1 - exp(-d gamma / Am)),  Am = A1 f^alpha (eq. (2))
both terminals outside (section 3.1): A = d gamma   (then capped by the other paths above)
```

Alternatively Weissberger's model (1982), `0.45 f^0.284 d` below 14 m and
`1.33 f^0.284 d^0.588` from 14 to 400 m (f in GHz).

Obstacles in series add their losses. Neither this nor the power sum is taken
from a standard. Adding the losses of separate obstacles that each see the
full path resembles the Epstein–Peterson method without its sub-path
geometry. It is optimistic for closely spaced obstacles.

### Terrain

A scenario may give ground heights on a regular grid (`terrain:` with
`origin_m`, `step_m` and `heights_m`, rows along +y). Without it the ground
is flat. With it, for each base–robot path the profile is sampled every 5 m
(bilinear interpolation, clamped at the grid's edges), and:

- a least-squares line through the profile stands in for the reflecting
  ground. Each antenna's height above that line is its effective height in
  the two-ray model, but never less than its own height. This is the
  smooth-earth idea of ITU-R P.452-17 §5.1.6.3, with one regression line and
  no earth curvature at these ranges;
- ground that rises into the path adds the Deygout loss over the profile
  above that line, less the Deygout loss of the line itself, never below
  zero (the delta-Bullington idea of P.452-17 §4.5). Even slopes and valleys
  add nothing; the smooth ground is the two-ray model's job.

A valley therefore helps (both ends sit above the regression line, which
raises their effective heights), and a ridge costs diffraction. Both depend
on the grid's accuracy: a 25 m elevation model with metres of vertical error
can create or hide a few metres of effective height. Obstacles keep heights
above local ground but are still placed on the terminals' plane.

### Shadowing and fading

Shadowing is Gaussian in dB with Gudmundson's exponential spatial correlation
(Electronics Letters 27(23), 1991):

```text
R(dx) = sigma^2 exp(-|dx| / d_corr)
```

The field is a sum of 96 random plane waves. Their wave vectors are drawn
from a bivariate Cauchy distribution with scale `1/d_corr`, whose
characteristic function is `exp(-|x|/d_corr)`, so the covariance is exactly
Gudmundson's in two dimensions. One field serves the whole garden, and both
link directions (reciprocity) and all options in a run share it, so options
are compared on the same garden.

Fast fading is Rician with factor K on line-of-sight positions and Rayleigh
(K = 0) where an obstacle blocks the ray. It is constant during a packet. The
diffuse component follows a Gauss–Markov process with the Clarke/Jakes step
correlation `J0(2 pi f_d dt)` (an AR(1) approximation of the Jakes spectrum),
with `f_d = max(v/lambda, f_floor)`. The floor stands for moving foliage,
people and vehicles while the robot is still. Fragments of one epoch are
therefore strongly correlated, and epochs one second apart nearly
independent.

### Receiver

```text
N = -174 + 10 log10(B) + 10 log10(F_sys + f_a)           [dBm]
F_sys = F1 + (F2 - 1)/G1 + (F3 - 1)/(G1 G2) + ...         (Friis 1944)
```

| Setup | Chain | System NF |
| --- | --- | ---: |
| `boosted` | SX1262 Rx boosted gain | 6.5 dB |
| `power_saving` | SX1262 power-saving gain (reset default) | 9.5 dB |
| `boosted_lna` | robot: switch + filter 2.0 dB, LNA NF 1.0 dB / 17 dB, 1.5 dB, SX1262 boosted | 3.35 dB |

Antenna feed cable loss is the first stage on each side (0.5 dB at a dipole
base, 1.0 dB at the collinear). The LNA is on the robot only; it is the
receive side of the downlink. Gain setting applies to both modems because
they run the same firmware.

External noise `f_a`: ITU-R P.372 man-made noise
`Fam = c - d log10(f_MHz)` (city 76.8/27.7, residential 72.5/27.7, rural
67.2/27.7, quiet rural 53.6/28.6). At 869 MHz this gives −4.6 dB (city) to
−30.5 dB (quiet rural) relative to kT0B, i.e. negligible. P.372 states the
fits for 0.3–250 MHz, so this is an extrapolation. The examples use no
external noise. Adding `f_a` to the receiver's own factor overstates noise
slightly; it keeps the "none" case equal to the datasheet's conducted test.

Co-channel interference: Poisson bursts of fixed length (0.1 s) whose rate
makes the channel busy a fraction `occupancy` of the time. A packet of length
T overlaps a burst with probability `1 - exp(-rate (T + burst))`. The burst's
power is Gaussian in dBm and adds to the noise after `rejection_db` (0 dB:
noise-like, pessimistic for narrowband FSK that LoRa's despreading partly
rejects).

### Packet error model and calibration

Symbol error rate in AWGN: Elshabrawy and Robert (IEEE Communications Letters
22(9), 2018), in the form of Afisiadis et al. (arXiv:1911.10245) eq. (4):

```text
Ps = Q( (sqrt(g) - (H^2 - pi^2/12)^(1/4)) / sqrt(H - sqrt(H^2 - pi^2/12) + 0.5) )
H  = H_(2^SF - 1) (harmonic number),   g = 2^SF × SNR (SNR in the receive bandwidth)
```

Packet error rate over the `N` symbols after the preamble (header block
included):

```text
CR 4/5, 4/6 (detect only):  PER = 1 - (1 - Ps)^N
CR 4/7, 4/8 (correct one):  Pb = Ps/2,  Pcw = 1 - (1-Pb)^n - n Pb (1-Pb)^(n-1),
                            PER = 1 - (1 - Pcw)^(N SF / n)        (Afisiadis et al. eq. (14))
```

Fading enters per packet through the SINR; the AWGN curve is then applied to
that packet's SINR (block fading).

Calibration: each SF's curve is shifted so that PER = 50 % exactly at the
SNR limit `rf_budget` uses (SF5 −2.5 dB … SF12 −20 dB, from the SX1262
datasheet) for a full RTCM fragment (218 bytes on air, CR 4/5). The material
read here does not tie the datasheet sensitivity to a stated PER. If the
datasheet's criterion is stricter, for example 1 %, the real 50 % point lies
lower and this calibration is pessimistic by about 1.5 dB (the distance from
50 % to 1 % on a full fragment's waterfall).

| SF | 5 | 6 | 7 | 8 | 9 | 10 | 11 | 12 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Shift of the theoretical curve (dB) | −0.08 | +0.23 | +0.54 | +0.86 | +1.19 | +1.53 | +1.78 | +2.14 |

The theory alone lands within 2.2 dB of the datasheet limits at every SF.
The waterfall is steep: on a full fragment PER goes from 90 % to 1 % in about
2.2 dB.

### Traffic and the band O governor

Frame sizes are the repository's MSM model (`rf_budget.msm_frame_bytes`,
every satellite tracking every signal, conservative by 20–35 % against real
recordings) for the diets D0–D4 of
[RANGE_OPTIONS.md](RANGE_OPTIONS.md#what-the-corrections-weigh). `full` is
`rf_budget`'s `msm4-4c` (MSM4 GPS/GLONASS/Galileo/BeiDou with live-sky
signal counts). 1005 (and 1230 for `full`) go every 10 s, as the base filter
sent them when these results were made; it now sends them every 2 s on band
P (`static_interval_s: 2` in an option models that). They do not count
towards the correction age, so only airtime changes. Static frames go
first in an epoch, so the burst ends with the last MSM frame. Airtime is the
SX126x formula of `airtime.LoRaPhy`. Robot telemetry is the 62-byte air
frame, every 2 s (the service default).

Band O allows 10 % airtime per transmitter in any rolling hour. The governor
(`traffic.DutyCycleGovernor`) is exact rather than bucketed. Before an epoch,
for every fragment's end `e` it checks that airtime already inside
`[e - 3600 s, e]` plus the epoch's fragments so far stays within the target
(9 % of an hour, leaving 1 % headroom). If any check fails the **whole epoch
is skipped**. The worst window over non-overlapping transmissions always ends
at a transmission end, or starts at a start and can be shifted to end at one
without losing airtime, so these checks bound every window. A unit test
offers adversarial bursty load for four hours and checks the worst window
exactly. The robot's telemetry has its own governor.

Alternatives not implemented:

- **Drop single fragments** when the budget is short: breaks frames and
  wastes the airtime already spent on the epoch.
- **Adaptive interval**: lengthen the interval as the budget runs low,
  which spreads the loss evenly (a smaller maximum age) instead of a burst
  of skipped epochs at the end of a heavy hour.
- **Adaptive diet**: drop a constellation or cap satellites when the budget
  is low, so every epoch still goes out.
- **Token bucket** refilled at 9 % per second of time: simple in firmware,
  but it must still be checked against the rolling-hour definition.

All the built-in band O options need 6.7–8.4 % airtime, below the 9 %
target, so in steady state the governor skips nothing. It matters for
heavier diets (D0 every 5 s needs 9.7 %) and protects against host bugs.

### Outputs

Per option and receiver setup, over all positions, times and runs:

- **epoch delivery**: share of scheduled epochs (skipped ones count as lost)
  whose MSM frames all arrived;
- **P(age > 2, 5, 10, 30 s)**: share of time the rover's newest complete
  correction epoch is older than that, integrated exactly over the age
  sawtooth. Age includes the burst's airtime, so with a 5 s interval
  P(age > 5 s) is at least about 7 % even on a perfect link;
- **max age**: the longest age seen (the longest gap plus latency);
- **uplink success**: share of telemetry packets the base received;
- **coverage**: share of positions with P(age > 10 s) ≤ 1 %;
- **reach** (points layouts): the farthest distance up to which every point
  meets that criterion.

## Parameters

| Parameter | Value | Source |
| --- | --- | --- |
| Frequency | 869.85 MHz (P), 869.525 MHz (O) | Firmware profile; RANGE_OPTIONS.md |
| e.r.p. | 5 mW (P); 141 mW (O, dipole); 490 mW (O, +22 dBm, 1 dB cable, 5.9 dBd collinear) | PTSFS 2025:1 §146, §148 [A]; RANGE_OPTIONS.md |
| Robot e.r.p. | 5 mW (P); 141 mW (O) | As above |
| Antennas | Half-wave dipoles (2.15 dBi); collinear 8.05 dBi, idealised pattern | [As] |
| Antenna presets | `dipole` 2.15 dBi; `kit_fpc` 0.04 dBi, short element; `rod_2dbi` 2 dBi, 0.3 dB cable; `collinear` | Kit and accessory data, see SITE_STUDY.md [A] |
| Cross-polarisation discrimination | 10 dB unless a scenario sets `xpd_db` | [As] |
| Feed loss | Base 0.5 dB (dipole), 1.0 dB (collinear); robot 0 dB | [As], RANGE_OPTIONS.md |
| SX1262 NF (boosted) | 6.5 dB | Reproduces datasheet sensitivity (`rf_budget`) |
| Power-saving penalty | +3 dB NF | [As], within the datasheet's up-to-4 dB row difference |
| LNA chain | 2.0 dB before, NF 1.0 dB, 17 dB gain, 1.5 dB after | [As], typical sub-GHz LNA |
| SNR limits | SF5 −2.5 … SF12 −20 dB | SX1262 datasheet, via `rf_budget` [A] |
| PER calibration | 50 % at the limit, 218-byte fragment | [As], see above |
| Ground | `medium_dry`: εr 15.2, σ 0.028 S/m at 869.85 MHz | ITU-R P.2040 Table 3 coefficients [A], extrapolated below their 1 GHz bound |
| Ground roughness | 2–3 cm RMS | [As] |
| Wall loss | 12 dB per exterior wall, 0.5 dB/m inside; shed 4 dB | [As], of the order of the ITU-R P.2109 traditional-building median near 1 GHz |
| Vegetation γ | 0.18 dB/m | P.833-10 Fig. 2 read as a power law [A]; P.833 measured 0.17 dB/m at 949 MHz |
| Vegetation Am | 23.5 dB | P.833-10 eq. (2), St Petersburg fit (105.9–2117.5 MHz) [A] |
| Shadowing σ | 3 dB (open), 4 dB (suburban), 5 dB (wooded) | [As]: obstacles are explicit, σ covers only unmodelled clutter |
| Decorrelation distance | 20 m (open), 10 m (others) | [As] |
| Rician K (LOS) | 9 dB (open), 6 dB (others); NLOS Rayleigh | [As] |
| Doppler floor | 0.5 Hz (1 Hz wooded) | [As] |
| Robot speed | 0.4 m/s | [As] |
| Man-made noise, interference | none in the examples | [As]; see sensitivity |
| Host gap between packets | 13 ms | Measured p95 (docs/TEST_RESULTS.md), `rf_budget` |
| Telemetry | 62 bytes on air every 2 s | Service default |

## Scenarios

| File | Geometry | Layout |
| --- | --- | --- |
| `open_lawn.yaml` | Flat grass, no obstacles, base on a 4 m mast | Points every 25 m from 25 to 1500 m, 120 s × 8 runs each |
| `suburban_house.yaml` | Base on a 3 m pole in the front garden; 12 × 12 m, 6.5 m house 8–20 m away; 2.2 m front hedge; shed; side hedge | Stripes over a 126 × 40 m back lawn (24–150 m), 0.4 m/s, 5400 s × 3 runs |
| `wooded_edge.yaml` | Base on a 4 m mast beside the house; main lawn to 60 m; 80 m of 14 m woodland; far lawn to 400 m | 20 m grid, 100 points, 90 s × 8 runs each |

All three use a robot antenna at 0.3 m and the same seven options:
`p-today` (band P, SF5/BW250, full MSM4 every 1 s), `p-sf7-d2` (SF7/BW125,
D2 every 2 s), `p-sf8-d0` (SF8/BW125, D0 every 5 s), `o141-d2-5s` and
`o141-d3-3s` (band O, 141 mW dipole, D2 every 5 s / D3 every 3 s), and
`o500-d2-5s` and `o500-d3-3s` (band O, 490 mW collinear). The library also
holds D1 and D4 variants (`python -m tools.rf_sim options`).

Optional keys, used by [SITE_STUDY.md](SITE_STUDY.md) and by none of the
examples:

| Key | Meaning |
| --- | --- |
| `base.antenna_axis`, `robot.antenna_axis` | `vertical` (default) or `horizontal` |
| `base.antenna_bearing_deg` | compass bearing of a horizontal base antenna (0 = +y, 90 = +x) |
| `robot.antenna_mount_deg` | a horizontal robot antenna's angle from the direction of travel, clockwise |
| `robot.heading_deg` | the robot's heading in a stationary layout (a path gives its own) |
| `environment.xpd_db` | cross-polarisation discrimination, dB |
| `terrain` | ground height grid, see [Terrain](#terrain) |
| option `base_antenna`, `robot_antenna` | an antenna preset, before any gain or cable override |

## Results [S]

Reproduce any table with `python -m tools.rf_sim run
tools/rf_sim/scenarios/<file>` (seed 1, the runs in the file). Band O rows for
`power_saving` and `boosted_lna` are omitted: they match the `boosted` row
within the Monte Carlo noise (0.3 points). A reach of 1500 m (open lawn)
or 402 m (wooded edge) is the farthest point simulated. A max age of
135–150 s means some point received no complete epoch during its whole
dwell. Age columns are shares of time; "reach" and "coverage" use P(age > 10
s) ≤ 1 % per position.

### Open lawn (`open_lawn.yaml`)

| Option | Receiver | Epoch delivery % | P(age > 5 s) % | P(age > 10 s) % | Max age (s) | Uplink % | Reach (m) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| p-today | boosted | 96.6 | 0.91 | 0.55 | 135 | 97.8 | 1300 |
| p-today | power_saving | 90.9 | 3.52 | 2.37 | 150 | 93.4 | 1125 |
| p-today | boosted_lna | 99.1 | 0.14 | 0.03 | 15 | 97.8 | 1475 |
| p-sf7-d2 | boosted | 99.9 | 0.00 | 0.00 | 5 | 100.0 | 1500 |
| p-sf7-d2 | power_saving | 99.6 | 0.06 | 0.01 | 13 | 99.8 | 1500 |
| p-sf7-d2 | boosted_lna | 100.0 | 0.00 | 0.00 | 5 | 99.9 | 1500 |
| p-sf8-d0 | boosted | 100.0 | 51.51 | 0.02 | 13 | 100.0 | 1500 |
| p-sf8-d0 | power_saving | 99.8 | 51.59 | 0.11 | 18 | 100.0 | 1400 |
| p-sf8-d0 | boosted_lna | 100.0 | 51.48 | 0.00 | 8 | 100.0 | 1500 |
| o141-d2-5s | boosted | 100.0 | 7.33 | 0.00 | 5 | 100.0 | 1500 |
| o141-d3-3s | boosted | 100.0 | 0.00 | 0.00 | 3 | 100.0 | 1500 |
| o500-d2-5s | boosted | 100.0 | 7.33 | 0.00 | 5 | 100.0 | 1500 |
| o500-d3-3s | boosted | 100.0 | 0.00 | 0.00 | 3 | 100.0 | 1500 |

Epoch delivery against distance, band P options (band O options deliver 99–100
% at every distance):

| Option | Receiver | 250 m | 500 m | 750 m | 1000 m | 1250 m | 1500 m |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| p-today | boosted | 100 | 100 | 100 | 99 | 99 | 72 |
| p-today | power_saving | 100 | 100 | 100 | 99 | 94 | 43 |
| p-today | boosted_lna | 100 | 100 | 100 | 100 | 100 | 86 |
| p-sf7-d2 | boosted | 100 | 100 | 100 | 100 | 100 | 98 |
| p-sf7-d2 | power_saving | 100 | 100 | 100 | 100 | 100 | 93 |
| p-sf7-d2 | boosted_lna | 100 | 100 | 100 | 100 | 100 | 100 |
| p-sf8-d0 | boosted | 100 | 100 | 100 | 100 | 100 | 100 |
| p-sf8-d0 | power_saving | 100 | 100 | 100 | 100 | 99 | 98 |
| p-sf8-d0 | boosted_lna | 100 | 100 | 100 | 100 | 100 | 100 |

With flat ground and no obstacles the open lawn is a best case: the two-ray
loss at 1.5 km is 123.5 dB with the base at 4 m, inside today's 127 dB budget.

### Suburban plot, house between (`suburban_house.yaml`)

| Option | Receiver | Epoch delivery % | P(age > 5 s) % | P(age > 10 s) % | Max age (s) | Uplink % | Coverage % |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| p-today | boosted | 94.3 | 0.06 | 0.00 | 7 | 98.6 | 100 |
| p-today | power_saving | 90.9 | 0.47 | 0.04 | 13 | 97.2 | 99 |
| p-today | boosted_lna | 96.5 | 0.01 | 0.00 | 5 | 98.6 | 100 |
| p-sf7-d2 | boosted | 99.4 | 0.02 | 0.00 | 7 | 99.8 | 100 |
| p-sf7-d2 | power_saving | 98.6 | 0.11 | 0.00 | 9 | 99.4 | 100 |
| p-sf7-d2 | boosted_lna | 99.7 | 0.01 | 0.00 | 7 | 99.8 | 100 |
| p-sf8-d0 | boosted | 99.4 | 51.79 | 0.33 | 17 | 99.9 | 90 |
| p-sf8-d0 | power_saving | 98.9 | 52.00 | 0.55 | 13 | 99.8 | 84 |
| p-sf8-d0 | boosted_lna | 99.7 | 51.65 | 0.17 | 13 | 99.8 | 93 |
| o141-d2-5s | boosted | 99.9 | 7.44 | 0.01 | 10 | 100.0 | 100 |
| o141-d3-3s | boosted | 100.0 | 0.02 | 0.00 | 6 | 100.0 | 100 |
| o500-d2-5s | boosted | 99.9 | 7.39 | 0.00 | 10 | 100.0 | 100 |
| o500-d3-3s | boosted | 100.0 | 0.02 | 0.00 | 6 | 100.0 | 100 |

Behind the house the through-wall path (two 12 dB walls plus 6 dB inside)
dominates; diffraction over the 6.5 m roof and around the corners adds less.
For today's profile the median SNR over the lawn is 21 dB (13–34 dB from the
10th to the 90th percentile). Its lost epochs come from Rayleigh fades behind
the house in the far third: at 100–150 m the mean SNR is 15 dB and 88 % of
epochs arrive, against 99.7 % at 24–60 m.

### Wooded edge (`wooded_edge.yaml`)

| Option | Receiver | Epoch delivery % | P(age > 5 s) % | P(age > 10 s) % | Max age (s) | Uplink % | Reach (m) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| p-today | boosted | 91.7 | 0.26 | 0.03 | 19 | 97.5 | 382 |
| p-today | power_saving | 87.5 | 1.01 | 0.22 | 43 | 95.2 | 342 |
| p-today | boosted_lna | 94.8 | 0.06 | 0.00 | 10 | 97.4 | 402 |
| p-sf7-d2 | boosted | 98.8 | 0.12 | 0.00 | 11 | 99.6 | 402 |
| p-sf7-d2 | power_saving | 97.5 | 0.33 | 0.02 | 19 | 99.1 | 402 |
| p-sf7-d2 | boosted_lna | 99.3 | 0.04 | 0.00 | 7 | 99.6 | 402 |
| p-sf8-d0 | boosted | 98.9 | 52.01 | 0.57 | 27 | 99.7 | 220 |
| p-sf8-d0 | power_saving | 97.7 | 52.58 | 1.35 | 47 | 99.5 | 201 |
| p-sf8-d0 | boosted_lna | 99.4 | 51.78 | 0.31 | 17 | 99.8 | 243 |
| o141-d2-5s | boosted | 99.9 | 7.44 | 0.01 | 10 | 100.0 | 402 |
| o141-d3-3s | boosted | 99.9 | 0.05 | 0.00 | 6 | 99.9 | 402 |
| o500-d2-5s | boosted | 100.0 | 7.36 | 0.00 | 10 | 100.0 | 402 |
| o500-d3-3s | boosted | 100.0 | 0.01 | 0.00 | 6 | 100.0 | 402 |

Through the 80 m of woodland P.833 gives 14.4 dB (both terminals outside,
`d·γ`), and up to 23.5 dB for positions inside the trees (eq. (1)). For
today's profile the mean SNR falls from 60 dB on the main lawn to 13 dB on the
far lawn beyond 260 m, where 83 % of epochs arrive.

## Sensitivity [S]

One assumption changed at a time from each scenario's defaults, boosted gain
on both modems. Command: `run <file> --receiver boosted` plus the override
shown (`--base-height-m 1.5`, `--sigma-db 6`, `--extra-loss-db 6`,
`--vegetation-model weissberger`, `--interference-occupancy 0.01
--interference-dbm -105`).

### Open lawn: reach (m) / P(age > 10 s) %

| Option | default | base 1.5 m | base 8 m | +6 dB loss | 1 % interference | σ 6 dB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| p-today | 1300 / 0.5 | 875 / 16.8 | 1500 / 0.0 | 925 / 8.6 | 1300 / 0.5 | 875 / 3.1 |
| p-sf7-d2 | 1500 / 0.0 | 1300 / 0.7 | 1500 / 0.0 | 1300 / 0.2 | 1500 / 0.0 | 1300 / 0.3 |
| p-sf8-d0 | 1500 / 0.0 | 1125 / 1.6 | 1500 / 0.0 | 1125 / 0.5 | 575 / 2.1 | 1125 / 0.6 |
| o141-d2-5s | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 |
| o141-d3-3s | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 |
| o500-d2-5s | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 |
| o500-d3-3s | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 | 1500 / 0.0 |

### Suburban plot, house between: epoch delivery % / P(age > 10 s) %

| Option | default | base 1.5 m | base 8 m | +6 dB loss | σ 8 dB |
| --- | ---: | ---: | ---: | ---: | ---: |
| p-today | 94.3 / 0.00 | 87.2 / 0.19 | 100.0 / 0.00 | 86.3 / 0.19 | 90.9 / 0.99 |
| p-sf7-d2 | 99.4 / 0.00 | 97.8 / 0.02 | 100.0 / 0.00 | 97.7 / 0.02 | 97.8 / 0.26 |
| p-sf8-d0 | 99.4 / 0.33 | 97.7 / 1.27 | 100.0 / 0.00 | 97.9 / 1.15 | 97.7 / 1.54 |
| o141-d2-5s | 99.9 / 0.01 | 99.7 / 0.02 | 100.0 / 0.00 | 99.7 / 0.02 | 99.8 / 0.04 |
| o141-d3-3s | 100.0 / 0.00 | 99.9 / 0.00 | 100.0 / 0.00 | 99.9 / 0.00 | 99.8 / 0.00 |
| o500-d2-5s | 99.9 / 0.00 | 99.9 / 0.00 | 100.0 / 0.00 | 99.9 / 0.00 | 99.9 / 0.00 |
| o500-d3-3s | 100.0 / 0.00 | 99.9 / 0.00 | 100.0 / 0.00 | 99.9 / 0.00 | 99.9 / 0.00 |

### Wooded edge: reach (m) / P(age > 10 s) %

| Option | default | Weissberger | base 1.5 m | base 8 m | +6 dB loss | σ 8 dB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| p-today | 382 / 0.0 | 320 / 0.1 | 181 / 2.3 | 402 / 0.0 | 181 / 1.1 | 181 / 0.9 |
| p-sf7-d2 | 402 / 0.0 | 382 / 0.0 | 320 / 0.5 | 402 / 0.0 | 342 / 0.2 | 260 / 0.3 |
| p-sf8-d0 | 220 / 0.6 | 201 / 1.1 | 161 / 4.1 | 362 / 0.2 | 181 / 2.6 | 161 / 1.6 |
| o141-d2-5s | 402 / 0.0 | 402 / 0.0 | 402 / 0.1 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 |
| o141-d3-3s | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 |
| o500-d2-5s | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 |
| o500-d3-3s | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 | 402 / 0.0 |


### Stress case: base at 1.5 m with extra loss

`run open_lawn.yaml --receiver boosted --base-height-m 1.5 --extra-loss-db 15`
(and 20). Reach in metres / P(age > 10 s) % averaged over the 25–1500 m line:

| Option | +15 dB | +20 dB |
| --- | ---: | ---: |
| p-today | 375 / 64.3 | 275 / 74.2 |
| p-sf7-d2 | 550 / 46.9 | 425 / 59.0 |
| p-sf8-d0 | 450 / 47.9 | 375 / 59.9 |
| o141-d2-5s | 800 / 11.7 | 650 / 32.1 |
| o141-d3-3s | 875 / 8.9 | 725 / 28.1 |
| o500-d2-5s | 1125 / 1.3 | 875 / 10.5 |
| o500-d3-3s | 1150 / 0.7 | 875 / 7.5 |

This is where the band O link budget (+17.5 dB with a dipole, +23 dB with
the collinear, against today's profile) shows: about three times the reach.
The collinear's narrow elevation pattern costs nothing at these distances,
because the robot is within a few degrees of the horizon.

## Limitations

- **Terrain is optional and coarse.** Without a `terrain:` grid the ground
  is flat. With one, the regression line and the profile's Deygout edges
  are an approximation that knows nothing of the local slope at the
  reflection point. The ground is one homogeneous half-space; no surface
  wave (Norton), which matters for vertical polarisation with antennas
  within about a wavelength of the ground and could add signal at the robot.
- **Polarisation.** The cross-polarisation discrimination is an assumed
  constant per scenario; it depends on the clutter and was not measured.
- **Obstacles.** Boxes with flat tops; no pitched roofs, no reflections from
  walls, no scattering off trees; obstacles combine in series by adding
  losses and paths by power sum. Diffraction and two-ray are added, not
  combined: an obstacle does not remove the ground reflection.
- **Low antenna details.** Grass height and wetness, the mower body,
  antenna detuning and the robot's own noise (motors, DC-DC converters) are
  not modelled. The `--extra-loss-db` override stands in for them.
- **Fading.** Block fading per packet with an AR(1) Doppler model; K factor
  fixed per scenario; no frequency-selective effects (the LoRa bandwidth is
  far below the coherence bandwidth at garden ranges, so this is reasonable).
- **Receiver.** The PER curve is AWGN shifted by a calibration; preamble
  detection, synchronisation and capture effects are not modelled separately.
  The power-saving and LNA figures are assumptions.
- **Interference.** Generic bursts, no measured occupancy of band P or O.
  869.525 MHz is also the EU868 LoRaWAN RX2 downlink channel, where gateways
  may transmit at up to 27 dBm e.r.p.; its real occupancy near a given
  garden is unknown.
- **Traffic.** MSM sizes from the conservative model; no retransmission (the
  link has none for RTCM); the robot's own uplink traffic beyond telemetry
  (ACKs, challenges) is not simulated.
- **RTK.** Correction age is a proxy. How a rover's fix rate depends on age
  and on partial epochs was not modelled; see RANGE_OPTIONS.md for what the
  receivers tolerate.

## Calibrating with field data

1. Mount the base antenna where it will stay and walk the robot's antenna
   (on the robot, at its real height) over the garden with
   `range_probe rx --nmea … --reference LAT,LON --csv walk.csv`, as in
   docs/HIL_RUNBOOK.md. Cover the far and obstructed areas, not just the
   near lawn.
2. Fit the walk:

   ```bash
   python -m tools.rf_sim fit walk.csv --tx-erp-dbm 6.99 --rx-gain-dbi 2.15
   ```

   It estimates the signal power from RSSI and SNR (RadioLib's packet RSSI
   is total in-band power, so `S = RSSI - 10 log10(1 + 10^(-SNR/10))`),
   averages fast fading over 5 m of travel, and fits
   `L = L(d0) + 10 n log10(d/d0)` by least squares. It reports the shadowing
   sigma from the local means, the per-packet sigma (shadowing plus fading)
   and the decorrelation distance from the residuals' autocorrelation.
3. Lost packets carry no RSSI, so near the edge of coverage the log keeps
   only the strong packets and biases the fit towards low loss. Distance
   bins with more than 10 % packet loss are reported and excluded
   (`--max-bin-per`). Walk past the edge and check those bins' PER against
   the simulator's prediction instead.
4. Paste the printed `environment:` snippet into a scenario. Remove the
   obstacles the walk already crossed, because the fitted loss includes
   them, or fit only an unobstructed walk and keep the obstacles.
5. Compare the walk's per-bin PER with `run --csv` for the same positions.
   A consistent offset points at e.r.p., antenna or noise figure; a
   different slope at the propagation model.

The SX1262 RSSI has an accuracy of a few dB and an offset that depends on
the module; one reference measurement at a known short distance, or a
conducted check with an attenuator, removes most of it.

## Sources

- ITU-R P.525-4, Calculation of free-space attenuation.
- ITU-R P.526-15, Propagation by diffraction, eqs. (26), (31).
- ITU-R P.527, Electrical characteristics of the surface of the Earth.
- ITU-R P.2040, Effects of building materials and structures on radiowave
  propagation above about 100 MHz, Table 3 (ground coefficients).
- ITU-R P.833-10, Attenuation in vegetation, eqs. (1), (2), Fig. 2, §3.1:
  <https://www.itu.int/rec/R-REC-P.833-10-202109-I/en>.
- ITU-R P.372, Radio noise (man-made noise).
- ITU-R P.2109, Prediction of building entry loss.
- J. D. Parsons, *The Mobile Radio Propagation Channel*, 2nd ed., Wiley 2000.
- T. S. Rappaport, *Wireless Communications*, 2nd ed., Prentice Hall 2002.
- H. T. Friis, "Noise figures of radio receivers", Proc. IRE 32, 1944.
- W. S. Ament, "Toward a theory of reflection by a rough surface", Proc. IRE
  41, 1953.
- J. Deygout, "Multiple knife-edge diffraction of microwaves", IEEE Trans.
  Antennas Propag. 14(4), 1966.
- M. Gudmundson, "Correlation model for shadow fading in mobile radio
  systems", Electronics Letters 27(23), 1991.
- M. A. Weissberger, "An initial critical summary of models for predicting
  the attenuation of radio waves by trees", ESD-TR-81-101, 1982.
- R. H. Clarke, "A statistical theory of mobile-radio reception", Bell Syst.
  Tech. J. 47, 1968.
- T. Elshabrawy and J. Robert, "Closed-form approximation of LoRa modulation
  BER performance", IEEE Communications Letters 22(9), 2018:
  <https://ieeexplore.ieee.org/document/8392707>.
- O. Afisiadis, A. Burg and A. Balatsoukas-Stimming, "Coded LoRa frame error
  rate analysis", arXiv:1911.10245: <https://arxiv.org/abs/1911.10245>.
- Semtech SX1261/2 datasheet rev. 2.1 (sensitivity, SNR limits).
- docs/research/RANGE_OPTIONS.md (options, legal limits, diets, capacity).
