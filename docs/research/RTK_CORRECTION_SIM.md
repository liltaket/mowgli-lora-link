# RTK with sparse corrections: simulation on Nordic data

Date: 2026-12-12

Status: simulation. An open RTK engine (RTKLIB) processed recorded
observations from two pairs of permanent stations. The base data was thinned
the way a sparse correction link would deliver it. No LoRa link, mower or
mass-market receiver was involved.

Labels:

- **[S]** simulated in this study with RTKLIB on the recorded data stated;
- **[A]** taken from a cited source and not checked here.

Tooling and exact reproduction steps: [tools/rtk_sim](../../tools/rtk_sim/README.md).
The link options this feeds are in [RANGE_OPTIONS.md](RANGE_OPTIONS.md).

## Answer

On two Nordic short baselines, RTKLIB keeps an RTK fix with corrections
every 2–5 s, with lost epochs, and with any of the content diets D0–D4 [S].
What changes is how fast the rover fixes after a cold start or a reset.

- **Interval.**
  - From 1 to 60 s, fix-and-hold was fixed 99.4–99.6 % of the time on both
    pairs. The missing 0.5 % is the first 30–45 s after start.
  - No fixed epoch was more than 5 cm off.
  - Accuracy degrades slowly:
    - 11 m: H95 0.2 cm at 1 s, 0.3 cm at 5 s, 0.6 cm at 15 s.
    - 2.8 km: H95 0.9 cm up to 5 s, 1.1 cm at 15 s.
- **Re-fix is what age costs.** Single-epoch AR, the proxy for re-fixing
  after a slip, at 2.8 km:
  - 90.8 % at 1 s, 90.3 % at 3 s, 88.6 % at 5 s;
  - 82.3 % at 15 s and 66 % at 60 s.

  At 11 m it stays above 97 % up to 15 s.
- **Loss** acts like a longer interval. Random loss of up to 50 % at 2 or
  5 s, or 30 % in bursts, left the fix-and-hold fix rate at 99.2 % or more.
  At 2.8 km it lowered single-epoch AR by up to 6 points, to 82.7 % at 5 s
  with 50 % loss.
- **Content costs time to first fix, not accuracy.** Median TTFF from a cold
  start:
  - 31–36 s for D0 at any interval up to 15 s;
  - 35–38 s with BeiDou capped at 8 (D2);
  - 42–45 s without BeiDou (D3, D4) or on one band (SF0);
  - 63 s on one band without BeiDou (SF4);
  - GLONASS, even float, saves 3–6 s.

  H95 stays within 1.6 cm at 2.8 km for every diet.
- **Per-constellation packet loss is the one harmful case.** At 2.8 km, D1
  every 5 s:
  - Losing each constellation's packet with 10 % / 30 % probability gave
    96.1 % / 83.8 % fix and 0.15 % / 1.5 % wrong single-epoch fixes. Almost
    every wrong fix in any mode came from these variants.
  - Dropping the whole epoch whenever a packet is missing loses more data
    (27 % / 66 % of epochs) but gave 99.5 % / 98.9 % fix and no wrong fix.
- **The tool matters.** Stock RTKLIB pairs a sparse base with the *nearest*
  base epoch, which is often a future one. It understated the error at a
  15 s interval (H95 0.39 cm instead of 0.66 cm). All results here use a
  patched build that only uses past corrections, verified on 7.5 million
  epochs.

For the link design in [RANGE_OPTIONS.md](RANGE_OPTIONS.md#capacity-what-fits-each-profile):

- **Every listed combination passes.** The band P (D2/D3 every 2 s, D0
  every 3 s, D0 every 5 s, D3 every 3 s) and band O (D1/D2 every 5 s,
  D3/D4 every 3 s) combinations all held a fix with H95 ≤ 1.6 cm in this
  simulation. What separates them is TTFF and re-fix speed, not whether
  they fix.
- **3 s costs no more than 2 s;** at 5 s the cost is still small. 10 s and
  more lower re-fix ability at 2.8 km noticeably.
- **Cap before dropping BeiDou** if start-up time matters: capping at 8
  costs 1–4 s of TTFF, dropping BeiDou 6–11 s. GPS+Galileo (D3/D4) is
  still a sound minimum: no measurable loss of accuracy and the fastest
  single-epoch AR in this data (see [BeiDou](#content)).
- **Forward only complete epochs.** If each constellation travels in its
  own packet, the robot side should drop an epoch when any of its packets
  is missing, or the base should keep an epoch in one packet.
- **Then bench-test on the real receivers.** These are RTKLIB results on
  geodetic stations under open sky. Absolute fix rates on a mower under
  trees will be lower, and the F9P and UM98x engines differ (see
  [Limitations](#limitations)).

## Method

### Data

Two pairs of co-located permanent stations, 1 Hz multi-GNSS RINEX from the
BKG GNSS data centre (IGS high-rate archive, 15-minute files), merged
broadcast ephemerides (`BRDC00WRD_S`) for each day, and the IGS ANTEX file
`igs20.atx`.

| Pair | Base | Rover | Baseline | Sky |
| --- | --- | --- | --- | --- |
| MAR | MAR600SWE (Mårtsbo, Sweden), Septentrio PolaRx5 5.7.0, JAVRINGANT_DM | MAR700SWE, Trimble Alloy 6.60, TPSCR.G5 | 10.9 m (E −4.5, N −9.9, U −1.1 m) | 60.6° N, 17.3° E |
| MET | METG00FIN (Metsähovi, Finland), Septentrio PolaRx5 5.6.0, TRM59800.00 | MET300FIN, Javad TRE_3 Delta, JAVRINGANT_DM | 2.79 km (E 572, N −2731, U 19 m) | 60.2° N, 24.4° E |

Two windows of 2 hours each, for different geometry and ionosphere:

- **a:** 2026-12-01, 10:00–12:00 GPS time (daytime);
- **b:** 2026-12-08, 19:00–21:00 GPS time (evening).

Each run uses all 7200 rover epochs of a window. Results pool the two windows
of a pair (14 400 epochs, 46 cold starts).

- **Mårtsbo is the main case.** It is under a Swedish sky, but its 11 m
  baseline is shorter than a typical base-to-mower distance, so spatial errors cancel almost
  completely.
- **Metsähovi adds distance.** At 2.8 km, ionosphere and troposphere no
  longer cancel fully, which is closer to the worst case for a mower whose
  base is on a neighbour's roof or a few hundred metres away.
- **No other Swedish pair was found.** In the BKG 1 Hz archives on the
  days checked, Onsala, Borås, Visby, Kiruna, Skellefteå and Sundsvall each
  have a single station.

### Signals

The rover keeps the signals a dual-band mass-market receiver tracks, at
1 Hz with Doppler. The base keeps code, phase and CNR, which is what MSM4
carries.

| System | Band 1 | Band 2 |
| --- | --- | --- |
| GPS | L1 C/A | L2C (L2 P(Y) is not used; satellites without L2C stay single band) |
| Galileo | E1 | E5b |
| BeiDou | B1I | B2I, else B2b (same carrier, 1207.14 MHz) |
| GLONASS | G1 C/A | G2 C/A (variants with R only; float, see below) |

Both receivers of each pair record BeiDou B2b, not B2I, so BeiDou dual band
here means B1I+B2b. A UM98x tracks B2b. A ZED-F9P tracks B2I, which only
the older BeiDou-2 satellites broadcast. The F9P0 variants show the F9P
case, in which BeiDou is single band.

### Processing

RTKLIB-EX 2.5.1 (the demo5 line), `rnx2rtkp`. Settings start from its F9P
example configuration:

- kinematic mode with dynamics, forward filter only, as a receiver runs;
- elevation mask 15°, broadcast ephemerides, broadcast ionosphere,
  Saastamoinen troposphere;
- AR ratio threshold 3, lock count 5 before a satellite enters AR,
  AR elevation mask 25°;
- GLONASS ambiguities float. The pairs mix receiver makers, and an F9P
  without GLONASS bias messages also keeps them float [A];
- base position and antenna heights from the RINEX headers, antenna models
  from ANTEX;
- correction age limit 60 s, the F9P default [A].

Three AR modes run on every variant:

- **Fix-and-hold** is the headline mode. Fixed ambiguities feed back into
  the filter, as receivers typically do.
- **Continuous** resolves every epoch without feedback.
- **Instantaneous** resolves from a single epoch. RTKLIB-EX resets every
  phase ambiguity each epoch in this mode. Its gate on float position
  variance (`pos2-arthres1`) would then block every attempt, so it is opened
  for these runs only. This is the proxy for re-fixing after a slip or an
  outage.

**Truth.** For each window, a static fix-and-hold solution over the whole
2 hours with every 1 s base epoch. The rover is static, so every kinematic
epoch should land on that point.

- Mårtsbo's two truths agree within 0.4 mm. Metsähovi's agree within 11 mm,
  because ionosphere and troposphere are not estimated at 2.8 km.
- The truth is not compared with published coordinates. Errors measure how
  far each epoch strays from the long static solution with the same models.

### Real-time pairing

A real rover only has base epochs from the past. A post-processing tool
may also use later ones. In RTKLIB-EX 2.5.1 (`src/postpos.c`,
`inputobs()`, forward pass):

- With `misc-timeinterp=off`, each rover epoch is paired with the base epoch
  nearest in time, before or after. On a tie it takes the later one.
- With `misc-timeinterp=on`, it takes the first base epoch at or after the
  rover epoch and interpolates the base residuals (`intpres()` in
  `src/rtkpos.c`).
- `rtkpos.c` only checks |age| against `pos2-maxage`, so a future base epoch
  passes.

A small patch, applied at build time, gives real-time semantics:

- Each rover epoch uses the latest base epoch at or before it.
- Before the first base epoch, it has none.
- The age limit still applies.

Interpolation stays off. RTKLIB then forms the base residuals at the base
epoch's own time and does not extrapolate them; the stale corrections are
simply reused.

Verification [S]:

- RTKLIB reports the age of differential for every float or fixed epoch.
  The test requires it to equal the rover time minus the latest base epoch
  at or before it in the thinned base file.
- Unit tests check the test itself on synthetic cases: a future epoch and
  an older-than-latest epoch.

Stock and patched builds on the same thinned base files (MAR, window a,
fix-and-hold, D0):

| Variant | Build | Relative epochs | Paired with a later base epoch | Max age (s) | Fix % | H95 fix (cm) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| D0-2s | stock | 7200 | 3599 | 1 | 99.51 | 0.22 |
| D0-2s | patched | 7200 | 0 | 1 | 99.51 | 0.23 |
| D0-15s | stock | 7200 | 3353 | 14 | 99.51 | 0.39 |
| D0-15s | patched | 7200 | 0 | 14 | 99.53 | 0.66 |
| D0-5s-loss30 | stock | 7200 | 3185 | 14 | 99.51 | 0.32 |
| D0-5s-loss30 | patched | 7195 | 0 | 29 | 99.44 | 0.51 |

- **Stock pairing reaches into the future.** At 2 s it paired every second
  rover epoch with the next base epoch. At 15 s and with loss it used base
  epochs up to 15 s in the future.
- **That roughly halves the effective age** and hides part of the
  degradation: H95 0.39 cm instead of 0.66 cm at 15 s.
- **The patched build passed on every run.** Every run of every variant
  (full windows, all AR modes, cold starts) was checked: 7 503 032 float or
  fixed epochs, none paired with a later base epoch, none with anything but
  the latest earlier one.

### Variants

Base content follows the diets of [RANGE_OPTIONS.md](RANGE_OPTIONS.md#what-the-corrections-weigh):

| Diet | Base content |
| --- | --- |
| D0 | GPS+Galileo+BeiDou, dual band, full sky |
| D1 / D2 | D0 capped at 10 / 8 satellites per constellation |
| D3 / D4 | GPS+Galileo, dual band, capped at 10 / 8 |
| D0R / D3R | D0 / D3 plus GLONASS (float) |
| SF0 / SF4 | D0 / D4 on band 1 only |
| F9P0 | D0 with the F9P's BeiDou signals: B1I only, as B2b is not tracked |

- **Caps.** A cap keeps, per constellation and epoch, the satellites with
  the strongest CNR on band 1, as a base-side filter would. `-sticky` keeps
  the previous choice while a satellite stays within 3 dB of the cut-off.
- **Interval.** Only epochs at multiples of the interval in GPS time are
  kept.
- **Loss.**
  - `lossN`: each kept epoch is lost with probability N %.
  - `burst30-bK`: Gilbert–Elliott bursts with 30 % average loss and a mean
    burst of K epochs.
  - `pktN`: each constellation's packet is lost independently with
    probability N %, as when each constellation is one LoRa packet.
  - Loss patterns are seeded, and differ between windows.

### Metrics

- **Fix %.** Fixed epochs (Q=1) out of all 1 Hz rover epochs.
- **H95 / V95.** 95th percentile of the horizontal error and of the absolute
  vertical error, for fixed epochs or for all epochs with a solution.
- **Wrong fix.** Fixed epochs with a horizontal error above 5 or 10 cm, as a
  share of fixed epochs.
- **Inst fix %.** Instantaneous-AR fix rate, the re-fix proxy.
- **TTFF.** Time to first fix from a cold start: fix-and-hold restarted
  every 5 minutes with 10-minute runs, median (50) and 90th percentile.
  "No fix" counts starts that did not fix within 10 minutes.
- **Mean age.** Mean age of differential over float and fixed epochs.

## Results

All results are [S]: RTKLIB-EX 2.5.1 with the real-time pairing patch, on the
data above. Each row pools both windows of a pair (14 400 epochs, 46 cold
starts).

Columns:

- **Fix %, H95, V95.** Fix-and-hold. H95 and V95 are in cm, over fixed
  epochs.
- **Inst %.** Single-epoch AR fix rate.
- **TTFF 50/90.** Median and 90th percentile time to first fix, in seconds.
  Every cold start fixed within 10 minutes.

**Wrong fixes.**

- **Fix-and-hold.** Across all 53 variants it produced 1.5 million fixed
  epochs, and none was more than 5 cm off horizontally.
- **Continuous AR and cold starts.** Wrong fixes appeared only in the
  per-constellation packet-loss variants
  ([below](#lost-constellation-packets)).
- **Single-epoch AR.** Fixes more than 10 cm off appeared only in those
  variants, plus one epoch in SF4-2s. Fixes 5–10 cm off appeared rarely
  (≤ 0.14 % of fixed epochs) at high correction age on the 2.8 km pair:
  D0-60s, D0-5s-burst30-b3, D1-5s-loss66 and D3-3s-loss30.

The appendix lists every variant with all metrics, including H95 over all
epochs and continuous AR.

### Interval

| Variant | MAR fix % | MAR H95 | MAR V95 | MAR inst % | MAR TTFF | MET fix % | MET H95 | MET V95 | MET inst % | MET TTFF |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| D0-1s | 99.5 | 0.2 | 0.4 | 98.6 | 31 / 35 | 99.6 | 0.9 | 2.0 | 90.8 | 36 / 50 |
| D0-2s | 99.5 | 0.2 | 0.4 | 98.6 | 31 / 36 | 99.6 | 0.9 | 2.0 | 90.8 | 36 / 50 |
| D0-3s | 99.5 | 0.2 | 0.4 | 98.6 | 31 / 34 | 99.6 | 0.9 | 2.0 | 90.3 | 36 / 50 |
| D0-5s | 99.5 | 0.3 | 0.5 | 98.3 | 31 / 35 | 99.6 | 0.9 | 2.0 | 88.6 | 36 / 50 |
| D0-10s | 99.5 | 0.4 | 0.7 | 97.5 | 33 / 36 | 99.5 | 1.0 | 2.1 | 84.5 | 36 / 58 |
| D0-15s | 99.5 | 0.6 | 0.9 | 97.3 | 33 / 36 | 99.5 | 1.1 | 2.1 | 82.3 | 36 / 51 |
| D0-30s | 99.5 | 1.0 | 1.6 | 94.5 | 34 / 36 | 99.5 | 1.4 | 2.6 | 76.5 | 37 / 68 |
| D0-60s | 99.5 | 1.9 | 2.9 | 82.3 | 40 / 46 | 99.4 | 2.1 | 3.6 | 66.0 | 44 / 72 |

- **Fix-and-hold does not lose the fix.** With D0 it held a fix through
  every interval up to 60 s, which is the age limit.
- **Accuracy degrades slowly with age.** RTKLIB reuses the last base epoch
  without extrapolating it, so errors grow with the age of the corrections:
  - 11 m: 0.2 cm H95 at 1–3 s, 0.6 cm at 15 s, 1.9 cm at 60 s.
  - 2.8 km: 0.9 cm up to 5 s, 1.1 cm at 15 s, 2.1 cm at 60 s.
- **Single-epoch AR shows the age cost most clearly.** At 2.8 km it loses
  2 points from 1 to 5 s, then about 0.5 point per second up to 15 s, and
  keeps falling.
- **Median TTFF hardly depends on the interval up to 30 s.** RTKLIB waits
  for 5 epochs of lock and a converged float position before attempting
  AR. That wait, not the base interval, sets the start-up time.

### Loss

| Variant | MAR fix % | MAR H95 | MAR V95 | MAR inst % | MAR TTFF | MET fix % | MET H95 | MET V95 | MET inst % | MET TTFF |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| D0-2s | 99.5 | 0.2 | 0.4 | 98.6 | 31 / 36 | 99.6 | 0.9 | 2.0 | 90.8 | 36 / 50 |
| D0-2s-loss10 | 99.5 | 0.2 | 0.4 | 98.7 | 31 / 36 | 99.6 | 0.9 | 2.0 | 90.3 | 36 / 56 |
| D0-2s-loss30 | 99.5 | 0.3 | 0.5 | 98.3 | 31 / 34 | 99.6 | 0.9 | 2.0 | 89.2 | 36 / 57 |
| D0-2s-loss50 | 99.5 | 0.3 | 0.5 | 98.1 | 32 / 35 | 99.6 | 0.9 | 2.0 | 87.5 | 37 / 50 |
| D0-2s-burst30-b5 | 99.4 | 0.4 | 0.6 | 97.6 | 32 / 37 | 99.4 | 1.0 | 2.1 | 86.8 | 43 / 68 |
| D0-5s | 99.5 | 0.3 | 0.5 | 98.3 | 31 / 35 | 99.6 | 0.9 | 2.0 | 88.6 | 36 / 50 |
| D0-5s-loss10 | 99.5 | 0.3 | 0.5 | 98.1 | 32 / 35 | 99.6 | 0.9 | 2.0 | 86.2 | 36 / 50 |
| D0-5s-loss30 | 99.5 | 0.4 | 0.7 | 97.7 | 32 / 36 | 99.6 | 1.0 | 2.0 | 85.3 | 36 / 65 |
| D0-5s-loss50 | 99.4 | 0.6 | 0.9 | 96.9 | 34 / 37 | 99.5 | 1.1 | 2.2 | 82.7 | 38 / 60 |
| D0-5s-burst30-b3 | 99.2 | 0.7 | 1.1 | 96.3 | 33 / 37 | 99.4 | 1.0 | 2.2 | 83.8 | 38 / 61 |

- **Random loss raises the mean age of the corrections.** The effect
  follows that age:
  - 5 s with 50 % loss (mean age 7.3 s) behaves like 15 s without loss
    (7.0 s).
  - 2 s with 50 % loss (2.5 s) behaves like 5 s without loss.
- **Bursts cost a little more than random loss of the same rate.**
  - 30 % loss in bursts of 5 epochs (10 s on average) at 2 s cost 4 points
    of single-epoch AR at 2.8 km and 7 s of median TTFF.
  - At 5 s, bursts of 3 epochs (15 s) cost 5 points.
  - Neither lost the hold.

### Content

| Variant | MAR fix % | MAR H95 | MAR V95 | MAR inst % | MAR TTFF | MET fix % | MET H95 | MET V95 | MET inst % | MET TTFF |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| D0-1s | 99.5 | 0.2 | 0.4 | 98.6 | 31 / 35 | 99.6 | 0.9 | 2.0 | 90.8 | 36 / 50 |
| D1-1s | 99.5 | 0.2 | 0.4 | 98.6 | 32 / 35 | 99.6 | 1.0 | 2.1 | 89.9 | 36 / 50 |
| D2-1s | 99.5 | 0.2 | 0.4 | 98.7 | 35 / 37 | 99.2 | 1.5 | 2.2 | 91.3 | 37 / 52 |
| D3-1s | 99.4 | 0.3 | 0.6 | 100.0 | 42 / 46 | 99.4 | 1.0 | 1.7 | 100.0 | 42 / 46 |
| D4-1s | 99.4 | 0.3 | 0.6 | 100.0 | 44 / 49 | 99.4 | 1.1 | 1.8 | 100.0 | 44 / 50 |
| D0R-1s | 99.6 | 0.2 | 0.3 | 98.6 | 28 / 31 | 99.6 | 0.9 | 1.9 | 90.5 | 32 / 54 |
| F9P0-1s | 99.5 | 0.2 | 0.4 | 99.6 | 34 / 37 | 99.5 | 1.0 | 1.6 | 99.4 | 34 / 37 |
| SF0-1s | 99.4 | 0.3 | 0.5 | 100.0 | 44 / 48 | 99.4 | 0.9 | 1.5 | 100.0 | 44 / 47 |
| D0-5s | 99.5 | 0.3 | 0.5 | 98.3 | 31 / 35 | 99.6 | 0.9 | 2.0 | 88.6 | 36 / 50 |
| D1-5s | 99.5 | 0.3 | 0.5 | 98.3 | 32 / 35 | 99.5 | 1.0 | 2.1 | 88.5 | 36 / 52 |
| D2-5s | 99.5 | 0.3 | 0.5 | 98.1 | 35 / 38 | 99.5 | 1.5 | 2.3 | 89.1 | 38 / 52 |
| D3-5s | 99.4 | 0.4 | 0.8 | 100.0 | 42 / 46 | 99.4 | 1.1 | 1.9 | 99.9 | 42 / 46 |
| D4-5s | 99.4 | 0.4 | 0.8 | 100.0 | 44 / 49 | 99.4 | 1.1 | 1.9 | 100.0 | 45 / 50 |
| D0R-5s | 99.6 | 0.3 | 0.6 | 98.1 | 28 / 31 | 99.6 | 0.9 | 1.9 | 88.5 | 33 / 58 |
| F9P0-5s | 99.5 | 0.3 | 0.5 | 99.6 | 35 / 38 | 99.5 | 1.0 | 1.6 | 99.1 | 34 / 38 |
| SF0-5s | 99.4 | 0.3 | 0.6 | 100.0 | 45 / 48 | 99.4 | 0.9 | 1.5 | 100.0 | 45 / 48 |

- **Accuracy hardly changes with content.** All diets stay within 1.5 cm
  H95 at 2.8 km.
  - Capping BeiDou at 8 satellites (D2) raised H95 there from 0.9 to
    1.5 cm.
  - Dropping BeiDou (D3/D4) raised it by at most 0.2 cm.
- **Content mostly changes time to first fix:**
  - GLONASS (float) speeds it up by 3–4 s with D0 and by 6 s with D3.
  - A cap of 10 costs nothing; a cap of 8 costs 1–4 s.
  - Dropping BeiDou costs 6–11 s.
  - Single band (SF0) costs as much as dropping BeiDou.
- **BeiDou B2b lowered single-epoch AR.** With BeiDou on B1I+B2b (D0–D2),
  single-epoch AR reached 98–99 % at 11 m and 88–91 % at 2.8 km. Without
  BeiDou (D3/D4), with BeiDou on B1I only (F9P0), or on one band (SF0), it
  reached 99–100 % on both pairs.
  - The failures come in stretches of minutes, which points at one or a few
    satellites' B2b phase not matching between the receiver makers.
  - The cause was not investigated; it may be specific to these stations.
  - The F9P0 rows show what an F9P would use: BeiDou on B1I only.

### Link-design candidates

The combinations that fit the capacity table, with and without loss, and
the "sticky" cap.

| Variant | MAR fix % | MAR H95 | MAR V95 | MAR inst % | MAR TTFF | MET fix % | MET H95 | MET V95 | MET inst % | MET TTFF |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| D0-3s | 99.5 | 0.2 | 0.4 | 98.6 | 31 / 34 | 99.6 | 0.9 | 2.0 | 90.3 | 36 / 50 |
| D2-2s | 99.5 | 0.2 | 0.4 | 98.5 | 35 / 37 | 99.5 | 1.5 | 2.2 | 90.8 | 38 / 52 |
| D3-2s | 99.4 | 0.3 | 0.6 | 100.0 | 42 / 46 | 99.4 | 1.0 | 1.8 | 100.0 | 42 / 46 |
| D3-3s | 99.4 | 0.3 | 0.7 | 100.0 | 42 / 46 | 99.4 | 1.1 | 1.8 | 100.0 | 42 / 46 |
| D3R-3s | 99.5 | 0.3 | 0.6 | 100.0 | 36 / 38 | 99.5 | 1.1 | 1.8 | 100.0 | 36 / 38 |
| D4-2s | 99.4 | 0.3 | 0.6 | 100.0 | 44 / 49 | 99.4 | 1.1 | 1.8 | 100.0 | 44 / 50 |
| SF4-2s | 99.1 | 0.4 | 0.8 | 98.5 | 63 / 68 | 99.1 | 1.0 | 1.8 | 98.2 | 63 / 73 |
| D1-5s | 99.5 | 0.3 | 0.5 | 98.3 | 32 / 35 | 99.5 | 1.0 | 2.1 | 88.5 | 36 / 52 |
| D2-5s | 99.5 | 0.3 | 0.5 | 98.1 | 35 / 38 | 99.5 | 1.5 | 2.3 | 89.1 | 38 / 52 |
| D3-3s-loss10 | 99.4 | 0.4 | 0.7 | 100.0 | 42 / 46 | 99.4 | 1.1 | 1.8 | 99.9 | 42 / 46 |
| D3-3s-loss30 | 99.4 | 0.5 | 0.8 | 100.0 | 42 / 46 | 99.4 | 1.1 | 1.9 | 99.7 | 42 / 46 |
| D2-5s-loss10 | 99.5 | 0.4 | 0.6 | 97.8 | 36 / 39 | 99.5 | 1.5 | 2.4 | 88.8 | 38 / 52 |
| D2-5s-loss30 | 99.5 | 0.5 | 0.8 | 97.4 | 37 / 40 | 99.5 | 1.6 | 2.4 | 86.1 | 40 / 54 |
| D4-2s-loss30 | 99.4 | 0.4 | 0.7 | 100.0 | 44 / 49 | 99.4 | 1.1 | 1.9 | 100.0 | 46 / 50 |
| D4-3s-sticky | 99.4 | 0.4 | 0.7 | 100.0 | 44 / 49 | 99.4 | 1.1 | 1.8 | 100.0 | 45 / 49 |
| D2-5s-sticky | 99.5 | 0.3 | 0.6 | 98.3 | 36 / 38 | 99.5 | 2.0 | 2.1 | 90.7 | 38 / 54 |

- **Every candidate held a fix.** Fix-and-hold reached 99.1–99.6 %, with
  H95 ≤ 1.6 cm at 2.8 km (2.0 cm for the sticky D2).
- **SF4-2s, one band and no BeiDou, needed the longest start-up:** a
  median TTFF of 63 s.
- **The sticky cap brought nothing.** It did not improve on the per-epoch
  CNR cap; at 2.8 km D2-5s-sticky had the higher H95 (2.0 vs 1.5 cm). Cap
  churn is not a problem for RTKLIB.

### Lost constellation packets

Variant `pktN` loses each constellation's packet of an epoch independently.
The `lossN` rows beside them show the same packet loss when the robot drops
every incomplete epoch: with three constellations an epoch survives with
probability (1 − p)³, so 10 % packet loss becomes 27 % epoch loss and 30 %
becomes 66 %.

| Variant | MAR fix % | MAR H95 | MAR V95 | MAR inst % | MAR TTFF | MET fix % | MET H95 | MET V95 | MET inst % | MET TTFF |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| D1-5s | 99.5 | 0.3 | 0.5 | 98.3 | 32 / 35 | 99.5 | 1.0 | 2.1 | 88.5 | 36 / 52 |
| D1-5s-pkt10 | 99.5 | 0.3 | 0.6 | 98.6 | 35 / 38 | 96.1 | 1.1 | 2.3 | 79.4 | 38 / 53 |
| D1-5s-loss27 | 99.5 | 0.4 | 0.7 | 97.6 | 33 / 36 | 99.5 | 1.0 | 2.2 | 85.2 | 38 / 60 |
| D1-5s-pkt30 | 99.4 | 0.4 | 0.7 | 98.2 | 40 / 44 | 83.8 | 1.6 | 3.3 | 71.0 | 42 / 52 |
| D1-5s-loss66 | 98.5 | 1.0 | 1.5 | 94.2 | 36 / 44 | 98.9 | 1.3 | 2.6 | 79.6 | 42 / 58 |
| D3-3s | 99.4 | 0.3 | 0.7 | 100.0 | 42 / 46 | 99.4 | 1.1 | 1.8 | 100.0 | 42 / 46 |
| D3-3s-pkt30 | 99.3 | 0.5 | 0.8 | 98.6 | 50 / 55 | 99.3 | 1.1 | 2.0 | 99.3 | 50 / 57 |

Single-epoch wrong fixes (> 10 cm) in these variants:

| Variant | MAR | MET |
| --- | ---: | ---: |
| D1-5s-pkt10 | 0.02 % | 0.15 % |
| D1-5s-pkt30 | 0.13 % | 1.48 % |
| D3-3s-pkt30 | 0.39 % | 0.35 % |
| D1-5s-loss27, D1-5s-loss66 | 0 | 0 |

- **Partial epochs are worse than lost epochs.** On the 2.8 km pair:
  - D1-5s-pkt30 fixed only 83.8 % of epochs.
  - Continuous AR gave 0.2 % fixed epochs more than 5 cm off.
  - Two of its 46 cold starts produced a fix more than 10 cm off.
- **Dropping incomplete epochs avoided all of it.** It throws away more
  data, yet it kept 98.9 % fix and gave no wrong fix.
- **The mechanism was not isolated.** In RTKLIB a constellation missing
  from the latest base epoch is missing until the next one. That changes
  the satellite set from epoch to epoch.
- **A receiver may behave differently.** One that keeps the last received
  observations per satellite might cope better, but no such behaviour is
  documented for the F9P or UM98x.

## Limitations

- **Engine.** RTKLIB is not the F9P or UM98x RTK engine.
  - Their filters, AR, validation and handling of old corrections differ,
    and are not documented.
  - RTKLIB reuses stale base observations without extrapolating them.
  - Single-epoch AR needed RTKLIB's position-variance gate opened.
  - TTFF is dominated by RTKLIB's AR gating (lock count, variance gate) and
    will differ on a receiver.
- **Site.** The rovers are geodetic receivers with choke-ring or geodetic
  antennas on permanent monuments under open sky, processed kinematically
  but not moving. A mower has a low-cost antenna, moves, and works near
  trees and walls. Absolute fix rates and TTFF will be worse there.
  - The relative effects of interval, loss and content should carry over
    better than the absolute numbers.
- **Data.** Two station pairs and two 2-hour windows each, in December.
  - Ionospheric activity during the windows was not checked.
  - The baselines are 11 m and 2.8 km; a garden base at 20–300 m lies
    between them.
  - Each loss model ran with one seeded pattern per window.
- **Latency.** A base epoch is usable at its own epoch time. A real link
  adds airtime and processing (a few hundred milliseconds), so a 1 Hz rover
  pairs each base epoch one epoch later. That adds about 1 s of age, which
  the interval sweep shows matters little.
- **Per-constellation loss.** RTKLIB drops a constellation missing from the
  latest base epoch until the next one. A receiver that keeps older
  per-satellite data may behave differently.
- **Signals.** BeiDou dual band is B1I+B2b here; its single-epoch AR
  problem may be specific to these receivers. GLONASS was kept float.
  - MAR6's antenna radome is not in the ANTEX file, so RTKLIB used the
    model without radome. That shift is the same in truth and solutions.
- **Truth.**
  - The truth is the long static solution with the same models, not
    published coordinates.
  - At 2.8 km the two windows' truths differ by 11 mm.
  - Cold starts reuse the base epoch received just before the start time.
- **Content model.**
  - Caps rank satellites by the base's CNR only, not by elevation.
  - The base keeps code, phase and CNR, as MSM4 does. MSM resolution limits
    are not modelled.

## Reproduce

See [tools/rtk_sim/README.md](../../tools/rtk_sim/README.md): the build
with the pairing patch, the download (BKG and IGS, no login), `simulate
run`, `simulate pairing` and `simulate report`. On a 16-core machine the
run takes about 1.5 hours.

## Sources

- RTKLIB-EX 2.5.1 (rtklibexplorer), tag `v2.5.1`, commit `62d4677`:
  <https://github.com/rtklibexplorer/RTKLIB>. The F9P example configuration
  is `data/config/f9p_ppk.conf`.
- BKG GNSS data centre, IGS high-rate and broadcast navigation archives:
  <https://igs.bkg.bund.de/root_ftp/IGS/highrate/>,
  <https://igs.bkg.bund.de/root_ftp/IGS/BRDC/>
- IGS ANTEX `igs20.atx`: <https://files.igs.org/pub/station/general/igs20.atx>
- GSI RNXCMP 4.2.0 (CRX2RNX): <https://terras.gsi.go.jp/ja/crx2rnx.html>
- u-blox ZED-F9P Integration Manual UBX-18010802 (correction age limit,
  GLONASS biases):
  <https://content.u-blox.com/sites/default/files/ZED-F9P_IntegrationManual_UBX-18010802.pdf>

## Appendix: all variants

Fix-and-hold unless the column says otherwise. "Cont" is continuous AR,
"Inst" single-epoch AR. Errors in cm, wrong fixes as a share of fixed
epochs, mean age over float and fixed epochs.

### MAR, 11 m

| Variant | Fix % | H95 fix (cm) | V95 fix (cm) | H95 all (cm) | Wrong >5 cm % | Wrong >10 cm % | Cont fix % | Inst fix % | Inst wrong >10 cm % | TTFF50 (s) | TTFF90 (s) | No fix | Mean age (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| D0-1s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.6 | 0.00 | 31 | 35 | 0/46 | 0.0 |
| D0-2s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.6 | 0.00 | 31 | 36 | 0/46 | 0.5 |
| D0-3s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.6 | 0.00 | 31 | 34 | 0/46 | 1.0 |
| D0-5s | 99.5 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.5 | 98.3 | 0.00 | 31 | 35 | 0/46 | 2.0 |
| D0-10s | 99.5 | 0.4 | 0.7 | 0.4 | 0.00 | 0.00 | 99.5 | 97.5 | 0.00 | 33 | 36 | 0/46 | 4.5 |
| D0-15s | 99.5 | 0.6 | 0.9 | 0.6 | 0.00 | 0.00 | 99.5 | 97.3 | 0.00 | 33 | 36 | 0/46 | 7.0 |
| D0-30s | 99.5 | 1.0 | 1.6 | 1.0 | 0.00 | 0.00 | 99.5 | 94.5 | 0.00 | 34 | 36 | 0/46 | 14.5 |
| D0-60s | 99.5 | 1.9 | 2.9 | 2.0 | 0.00 | 0.00 | 99.5 | 82.3 | 0.00 | 40 | 46 | 0/46 | 29.5 |
| D0-2s-loss10 | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.7 | 0.00 | 31 | 36 | 0/46 | 0.7 |
| D0-2s-loss30 | 99.5 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.5 | 98.3 | 0.00 | 31 | 34 | 0/46 | 1.4 |
| D0-2s-loss50 | 99.5 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.5 | 98.1 | 0.00 | 32 | 35 | 0/46 | 2.5 |
| D0-5s-loss10 | 99.5 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.5 | 98.1 | 0.00 | 32 | 35 | 0/46 | 2.6 |
| D0-5s-loss30 | 99.5 | 0.4 | 0.7 | 0.4 | 0.00 | 0.00 | 99.5 | 97.7 | 0.00 | 32 | 36 | 0/46 | 4.2 |
| D0-5s-loss50 | 99.4 | 0.6 | 0.9 | 0.7 | 0.00 | 0.00 | 99.4 | 96.9 | 0.00 | 34 | 37 | 0/46 | 6.8 |
| D0-2s-burst30-b5 | 99.4 | 0.4 | 0.6 | 0.4 | 0.00 | 0.00 | 99.4 | 97.6 | 0.00 | 32 | 37 | 0/46 | 3.0 |
| D0-5s-burst30-b3 | 99.2 | 0.7 | 1.1 | 0.7 | 0.00 | 0.00 | 99.2 | 96.3 | 0.00 | 33 | 37 | 0/46 | 6.6 |
| D1-1s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.6 | 0.00 | 32 | 35 | 0/46 | 0.0 |
| D1-2s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.5 | 0.00 | 32 | 35 | 0/46 | 0.5 |
| D1-3s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.4 | 0.00 | 32 | 36 | 0/46 | 1.0 |
| D1-5s | 99.5 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.5 | 98.3 | 0.00 | 32 | 35 | 0/46 | 2.0 |
| D2-1s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.7 | 0.00 | 35 | 37 | 0/46 | 0.0 |
| D2-2s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 98.5 | 0.00 | 35 | 37 | 0/46 | 0.5 |
| D2-3s | 99.5 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.5 | 98.4 | 0.00 | 35 | 37 | 0/46 | 1.0 |
| D2-5s | 99.5 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.5 | 98.1 | 0.00 | 35 | 38 | 0/46 | 2.0 |
| D3-1s | 99.4 | 0.3 | 0.6 | 0.3 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 0.0 |
| D3-2s | 99.4 | 0.3 | 0.6 | 0.3 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 0.5 |
| D3-3s | 99.4 | 0.3 | 0.7 | 0.4 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 1.0 |
| D3-5s | 99.4 | 0.4 | 0.8 | 0.4 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 2.0 |
| D4-1s | 99.4 | 0.3 | 0.6 | 0.3 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 49 | 0/46 | 0.0 |
| D4-2s | 99.4 | 0.3 | 0.6 | 0.3 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 49 | 0/46 | 0.5 |
| D4-3s | 99.4 | 0.4 | 0.7 | 0.4 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 49 | 0/46 | 1.0 |
| D4-5s | 99.4 | 0.4 | 0.8 | 0.4 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 49 | 0/46 | 2.0 |
| SF0-1s | 99.4 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 48 | 0/46 | 0.0 |
| SF0-2s | 99.4 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 48 | 0/46 | 0.5 |
| SF0-5s | 99.4 | 0.3 | 0.6 | 0.3 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 45 | 48 | 0/46 | 2.0 |
| SF4-2s | 99.1 | 0.4 | 0.8 | 0.4 | 0.00 | 0.00 | 99.1 | 98.5 | 0.00 | 63 | 68 | 0/46 | 0.5 |
| D0R-1s | 99.6 | 0.2 | 0.3 | 0.2 | 0.00 | 0.00 | 99.6 | 98.6 | 0.00 | 28 | 31 | 0/46 | 0.0 |
| D0R-5s | 99.6 | 0.3 | 0.6 | 0.3 | 0.00 | 0.00 | 99.6 | 98.1 | 0.00 | 28 | 31 | 0/46 | 2.0 |
| D3R-3s | 99.5 | 0.3 | 0.6 | 0.4 | 0.00 | 0.00 | 99.5 | 100.0 | 0.00 | 36 | 38 | 0/46 | 1.0 |
| F9P0-1s | 99.5 | 0.2 | 0.4 | 0.2 | 0.00 | 0.00 | 99.5 | 99.6 | 0.00 | 34 | 37 | 0/46 | 0.0 |
| F9P0-5s | 99.5 | 0.3 | 0.5 | 0.3 | 0.00 | 0.00 | 99.5 | 99.6 | 0.00 | 35 | 38 | 0/46 | 2.0 |
| D3-3s-loss10 | 99.4 | 0.4 | 0.7 | 0.4 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 1.4 |
| D3-3s-loss30 | 99.4 | 0.5 | 0.8 | 0.5 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 2.3 |
| D2-5s-loss10 | 99.5 | 0.4 | 0.6 | 0.4 | 0.00 | 0.00 | 99.5 | 97.8 | 0.00 | 36 | 39 | 0/46 | 2.6 |
| D2-5s-loss30 | 99.5 | 0.5 | 0.8 | 0.5 | 0.00 | 0.00 | 99.5 | 97.4 | 0.00 | 37 | 40 | 0/46 | 4.2 |
| D4-2s-loss30 | 99.4 | 0.4 | 0.7 | 0.4 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 49 | 0/46 | 1.4 |
| D1-5s-pkt10 | 99.5 | 0.3 | 0.6 | 0.3 | 0.00 | 0.00 | 99.5 | 98.6 | 0.02 | 35 | 38 | 0/46 | 2.0 |
| D1-5s-pkt30 | 99.4 | 0.4 | 0.7 | 0.4 | 0.00 | 0.00 | 99.4 | 98.2 | 0.13 | 40 | 44 | 0/46 | 2.1 |
| D3-3s-pkt30 | 99.3 | 0.5 | 0.8 | 0.5 | 0.00 | 0.00 | 99.3 | 98.6 | 0.39 | 50 | 55 | 0/46 | 1.3 |
| D1-5s-loss27 | 99.5 | 0.4 | 0.7 | 0.4 | 0.00 | 0.00 | 99.5 | 97.6 | 0.00 | 33 | 36 | 0/46 | 3.9 |
| D1-5s-loss66 | 98.5 | 1.0 | 1.5 | 1.1 | 0.00 | 0.00 | 98.5 | 94.2 | 0.00 | 36 | 44 | 0/46 | 11.4 |
| D4-3s-sticky | 99.4 | 0.4 | 0.7 | 0.4 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 49 | 0/46 | 1.0 |
| D2-5s-sticky | 99.5 | 0.3 | 0.6 | 0.3 | 0.00 | 0.00 | 99.5 | 98.3 | 0.00 | 36 | 38 | 0/46 | 2.0 |

### MET, 2.8 km

| Variant | Fix % | H95 fix (cm) | V95 fix (cm) | H95 all (cm) | Wrong >5 cm % | Wrong >10 cm % | Cont fix % | Inst fix % | Inst wrong >10 cm % | TTFF50 (s) | TTFF90 (s) | No fix | Mean age (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| D0-1s | 99.6 | 0.9 | 2.0 | 0.9 | 0.00 | 0.00 | 99.5 | 90.8 | 0.00 | 36 | 50 | 0/46 | 0.0 |
| D0-2s | 99.6 | 0.9 | 2.0 | 0.9 | 0.00 | 0.00 | 99.5 | 90.8 | 0.00 | 36 | 50 | 0/46 | 0.5 |
| D0-3s | 99.6 | 0.9 | 2.0 | 0.9 | 0.00 | 0.00 | 99.5 | 90.3 | 0.00 | 36 | 50 | 0/46 | 1.0 |
| D0-5s | 99.6 | 0.9 | 2.0 | 0.9 | 0.00 | 0.00 | 99.5 | 88.6 | 0.00 | 36 | 50 | 0/46 | 2.0 |
| D0-10s | 99.5 | 1.0 | 2.1 | 1.0 | 0.00 | 0.00 | 99.5 | 84.5 | 0.00 | 36 | 58 | 0/46 | 4.5 |
| D0-15s | 99.5 | 1.1 | 2.1 | 1.1 | 0.00 | 0.00 | 99.4 | 82.3 | 0.00 | 36 | 51 | 0/46 | 7.0 |
| D0-30s | 99.5 | 1.4 | 2.6 | 1.4 | 0.00 | 0.00 | 99.4 | 76.5 | 0.00 | 37 | 68 | 0/46 | 14.5 |
| D0-60s | 99.4 | 2.1 | 3.6 | 2.2 | 0.00 | 0.00 | 99.4 | 66.0 | 0.00 | 44 | 72 | 0/46 | 29.5 |
| D0-2s-loss10 | 99.6 | 0.9 | 2.0 | 0.9 | 0.00 | 0.00 | 99.5 | 90.3 | 0.00 | 36 | 56 | 0/46 | 0.7 |
| D0-2s-loss30 | 99.6 | 0.9 | 2.0 | 0.9 | 0.00 | 0.00 | 99.5 | 89.2 | 0.00 | 36 | 57 | 0/46 | 1.4 |
| D0-2s-loss50 | 99.6 | 0.9 | 2.0 | 1.0 | 0.00 | 0.00 | 99.5 | 87.5 | 0.00 | 37 | 50 | 0/46 | 2.5 |
| D0-5s-loss10 | 99.6 | 0.9 | 2.0 | 1.0 | 0.00 | 0.00 | 99.5 | 86.2 | 0.00 | 36 | 50 | 0/46 | 2.6 |
| D0-5s-loss30 | 99.6 | 1.0 | 2.0 | 1.0 | 0.00 | 0.00 | 99.5 | 85.3 | 0.00 | 36 | 65 | 0/46 | 4.3 |
| D0-5s-loss50 | 99.5 | 1.1 | 2.2 | 1.1 | 0.00 | 0.00 | 99.4 | 82.7 | 0.00 | 38 | 60 | 0/46 | 7.3 |
| D0-2s-burst30-b5 | 99.4 | 1.0 | 2.1 | 1.0 | 0.00 | 0.00 | 99.4 | 86.8 | 0.00 | 43 | 68 | 0/46 | 3.6 |
| D0-5s-burst30-b3 | 99.4 | 1.0 | 2.2 | 1.1 | 0.00 | 0.00 | 99.3 | 83.8 | 0.00 | 38 | 61 | 0/46 | 5.7 |
| D1-1s | 99.6 | 1.0 | 2.1 | 1.0 | 0.00 | 0.00 | 99.5 | 89.9 | 0.00 | 36 | 50 | 0/46 | 0.0 |
| D1-2s | 99.6 | 1.0 | 2.1 | 1.0 | 0.00 | 0.00 | 99.5 | 90.7 | 0.00 | 36 | 51 | 0/46 | 0.5 |
| D1-3s | 99.6 | 1.0 | 2.1 | 1.0 | 0.00 | 0.00 | 99.5 | 89.6 | 0.00 | 36 | 50 | 0/46 | 1.0 |
| D1-5s | 99.5 | 1.0 | 2.1 | 1.0 | 0.00 | 0.00 | 99.5 | 88.5 | 0.00 | 36 | 52 | 0/46 | 2.0 |
| D2-1s | 99.2 | 1.5 | 2.2 | 1.5 | 0.00 | 0.00 | 99.5 | 91.3 | 0.00 | 37 | 52 | 0/46 | 0.0 |
| D2-2s | 99.5 | 1.5 | 2.2 | 1.5 | 0.00 | 0.00 | 99.5 | 90.8 | 0.00 | 38 | 52 | 0/46 | 0.5 |
| D2-3s | 99.5 | 1.5 | 2.3 | 1.5 | 0.00 | 0.00 | 99.4 | 90.8 | 0.00 | 38 | 51 | 0/46 | 1.0 |
| D2-5s | 99.5 | 1.5 | 2.3 | 1.5 | 0.00 | 0.00 | 99.4 | 89.1 | 0.00 | 38 | 52 | 0/46 | 2.0 |
| D3-1s | 99.4 | 1.0 | 1.7 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 0.0 |
| D3-2s | 99.4 | 1.0 | 1.8 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 0.5 |
| D3-3s | 99.4 | 1.1 | 1.8 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 42 | 46 | 0/46 | 1.0 |
| D3-5s | 99.4 | 1.1 | 1.9 | 1.1 | 0.00 | 0.00 | 99.4 | 99.9 | 0.00 | 42 | 46 | 0/46 | 2.0 |
| D4-1s | 99.4 | 1.1 | 1.8 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 50 | 0/46 | 0.0 |
| D4-2s | 99.4 | 1.1 | 1.8 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 50 | 0/46 | 0.5 |
| D4-3s | 99.4 | 1.1 | 1.9 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 50 | 0/46 | 1.0 |
| D4-5s | 99.4 | 1.1 | 1.9 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 45 | 50 | 0/46 | 2.0 |
| SF0-1s | 99.4 | 0.9 | 1.5 | 0.9 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 47 | 0/46 | 0.0 |
| SF0-2s | 99.4 | 0.9 | 1.5 | 0.9 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 44 | 47 | 0/46 | 0.5 |
| SF0-5s | 99.4 | 0.9 | 1.5 | 0.9 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 45 | 48 | 0/46 | 2.0 |
| SF4-2s | 99.1 | 1.0 | 1.8 | 1.0 | 0.00 | 0.00 | 99.1 | 98.2 | 0.01 | 63 | 73 | 0/46 | 0.5 |
| D0R-1s | 99.6 | 0.9 | 1.9 | 0.9 | 0.00 | 0.00 | 99.6 | 90.5 | 0.00 | 32 | 54 | 0/46 | 0.0 |
| D0R-5s | 99.6 | 0.9 | 1.9 | 0.9 | 0.00 | 0.00 | 99.6 | 88.5 | 0.00 | 33 | 58 | 0/46 | 2.0 |
| D3R-3s | 99.5 | 1.1 | 1.8 | 1.1 | 0.00 | 0.00 | 99.5 | 100.0 | 0.00 | 36 | 38 | 0/46 | 1.0 |
| F9P0-1s | 99.5 | 1.0 | 1.6 | 1.0 | 0.00 | 0.00 | 99.5 | 99.4 | 0.00 | 34 | 37 | 0/46 | 0.0 |
| F9P0-5s | 99.5 | 1.0 | 1.6 | 1.0 | 0.00 | 0.00 | 99.5 | 99.1 | 0.00 | 34 | 38 | 0/46 | 2.0 |
| D3-3s-loss10 | 99.4 | 1.1 | 1.8 | 1.1 | 0.00 | 0.00 | 99.4 | 99.9 | 0.00 | 42 | 46 | 0/46 | 1.4 |
| D3-3s-loss30 | 99.4 | 1.1 | 1.9 | 1.1 | 0.00 | 0.00 | 99.4 | 99.7 | 0.00 | 42 | 46 | 0/46 | 2.4 |
| D2-5s-loss10 | 99.5 | 1.5 | 2.4 | 1.5 | 0.00 | 0.00 | 99.4 | 88.8 | 0.00 | 38 | 52 | 0/46 | 2.6 |
| D2-5s-loss30 | 99.5 | 1.6 | 2.4 | 1.6 | 0.00 | 0.00 | 99.4 | 86.1 | 0.00 | 40 | 54 | 0/46 | 4.3 |
| D4-2s-loss30 | 99.4 | 1.1 | 1.9 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 46 | 50 | 0/46 | 1.4 |
| D1-5s-pkt10 | 96.1 | 1.1 | 2.3 | 1.1 | 0.00 | 0.00 | 95.5 | 79.4 | 0.15 | 38 | 53 | 0/46 | 2.0 |
| D1-5s-pkt30 | 83.8 | 1.6 | 3.3 | 1.5 | 0.00 | 0.00 | 82.7 | 71.0 | 1.48 | 42 | 52 | 0/46 | 2.1 |
| D3-3s-pkt30 | 99.3 | 1.1 | 2.0 | 1.1 | 0.00 | 0.00 | 99.3 | 99.3 | 0.35 | 50 | 57 | 0/46 | 1.3 |
| D1-5s-loss27 | 99.5 | 1.0 | 2.2 | 1.0 | 0.00 | 0.00 | 99.5 | 85.2 | 0.00 | 38 | 60 | 0/46 | 4.0 |
| D1-5s-loss66 | 98.9 | 1.3 | 2.6 | 1.4 | 0.00 | 0.00 | 98.8 | 79.6 | 0.00 | 42 | 58 | 0/46 | 10.9 |
| D4-3s-sticky | 99.4 | 1.1 | 1.8 | 1.1 | 0.00 | 0.00 | 99.4 | 100.0 | 0.00 | 45 | 49 | 0/46 | 1.0 |
| D2-5s-sticky | 99.5 | 2.0 | 2.1 | 2.0 | 0.00 | 0.00 | 99.5 | 90.7 | 0.00 | 38 | 54 | 0/46 | 2.0 |
