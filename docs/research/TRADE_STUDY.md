# Power or airtime: what buys the most range

Date: 2026-12-12

Status: calculation and simulation only. No radio, antenna or receiver was
measured, and the link model is not yet calibrated against field data. The
evidence behind each statement is labelled:

- **[E]** arithmetic with the repository's airtime, sensitivity and link
  models (`tools/lora_usb`, `tools/rf_sim`);
- **[S-RF]** Monte Carlo runs of `tools/rf_sim`
  ([RF_SIMULATION.md](RF_SIMULATION.md)), twelve independent shadowing and
  fading realisations per case.

The question: is range better bought with power (band O, up to 500 mW
e.r.p. but 10 % of the hour) or with airtime (band P, 5 mW with no limit,
so slower and more sensitive modulation)? And how does the answer change with
the base antenna's height, obstacles and interference?

## Answer

- **Power wins in every case simulated.** [E, S-RF]
  - Slower modulation buys about 3.1 dB per doubling of airtime.
  - Band O buys +14.5 dB (141 mW, dipole) or +19.9 dB (490 mW, collinear at
    the base) at the same modulation, with no extra airtime.
  - The best band O setting kept corrections fresh 1.9 to 2.7 times as far
    as the best band P setting, at every base height, obstacle level and
    interference level in the sweep.
- **Interference widens the gap.** [E, S-RF]
  - A packet is lost when any part of it overlaps a burst, so the long
    packets of slow modulation are hit far more often.
  - Processing gain helps only against noise. Power also lifts the signal
    over the interferer.
  - Under heavy interference the best band P setting did barely better than
    today's link (289 m against 273 m), while band O reached 2.7 times as
    far.
- **Many small epochs beat fewer large ones.** [S-RF]
  - In band O, GPS and Galileo every 3 s (D3) matched or beat three
    constellations every 5 s (D1) in every case: 4.2 km against 3.8 km in the open, and 1.8 km
    against 0.8 km under moderate interference.
  - Each epoch has fewer packets to lose, and more epochs fall inside the
    robot's freshness window.
- **Height is the cheapest decibel.** [E, S-RF]
  - Past the two-ray breakpoint (about 50 m for a 5 m base and a 0.3 m robot
    antenna), each doubling of the base antenna's height adds about 6 dB.
    That is as much as two doublings of airtime, and it costs no airtime.
  - Moving the base from 5 m to 12 m took today's link from 1.5 to 2.0 km,
    and band O at 490 mW from 4.2 to 7.5 km.
- **Recommended lane:** band O, SF5/BW125, GPS + Galileo (D3) every 3 s
  (8.4 % airtime), 490 mW e.r.p. through a collinear at the base, mounted as
  high as practical. Today's band P profile stays the fallback. A slower
  band P profile pays off only on a quiet channel.

## The exchange rate [E]

Slowing band P down, with the correction set fixed at D1 every 2 s:

| Profile | Airtime | Link budget | dB per doubling of airtime |
| --- | ---: | ---: | ---: |
| SF5/BW250 (today) | 9.2 % | 127.3 dB | |
| SF5/BW125 | 18.3 % | 130.3 dB | 3.01 |
| SF6/BW125 | 30.8 % | 132.8 dB | 3.15 |
| SF7/BW125 | 53.4 % | 135.3 dB | 3.15 |
| SF8/BW125 | 94.3 % | 137.8 dB | 3.13 |

Link budget is the downlink's maximum path loss at the SX1262's datasheet
sensitivity, with dipoles at both ends.

The best budget each transmitter reaches for a given correction quality. A
setting must fit its airtime cap, finish each epoch's burst within half the
interval, and keep every packet under 2 s:

| Quality | Band P, 5 mW | Band O, 141 mW, dipoles | Band O, 490 mW, base collinear |
| --- | --- | --- | --- |
| A: full, D0 or D1 every 2 s or faster | 134.8 dB: SF8/BW250, D1 every 2 s, 47 % airtime | not possible within 9 % | not possible within 9 % |
| B: D0–D2 every 5 s or faster, or any set every 3 s or faster | 138.3 dB: SF7/BW62.5, D3 every 3 s, 49 % | 144.8 dB: SF5/BW125, D3 every 3 s, 8.4 % | 150.2 dB: as for 141 mW |
| C: any set every 10 s or faster | 143.3 dB: SF9/BW62.5, D4 every 10 s, 47 % | 150.3 dB: SF6/BW62.5, D4 every 10 s, 8.6 % | 155.7 dB: as for 141 mW |

The correction sets are those of [RANGE_OPTIONS.md](RANGE_OPTIONS.md):

- **full:** MSM4 for four constellations;
- **D0–D2:** GPS, Galileo and BeiDou with two signals, with all satellites,
  at most 10 or at most 8 per constellation;
- **D3–D4:** GPS and Galileo, at most 10 or 8 satellites.

The RTKLIB study ([RTK_CORRECTION_SIM.md](RTK_CORRECTION_SIM.md)) found the
fix holds with any of them every 2–5 s. Thinner sets mainly lengthen the time
to first fix.

At quality B, band P must keep the channel busy half of every hour to reach
138 dB. Band O reaches 145–150 dB with a sixth of that airtime.

Band Q (§149: the same frequencies as band P, 25 mW, 1 % of the hour) gives
7 dB over band P. But even D4 every 15 s at SF5/BW250 uses 0.9 % airtime, so
it carries only hold-level corrections. Band O gives more power and ten times
the airtime, so band Q is not considered further.

## Reach in different gardens [S-RF]

The sweep runs ten radio options (five per band) on a straight line from
25 m to 12 km, with 300 s at each point and twelve realisations. The
conditions are:

- **Base antenna height:** 1.5, 3, 5, 8 or 12 m. The robot antenna is at
  0.3 m.
- **Obstacle loss:** 0, 10, 20 or 30 dB on every path. The Rician K factor
  drops from 9 to 3, 0 and −3 dB, since blockage weakens the direct ray.
- **Interference:** random bursts at both receivers, treated as noise:
  - light: 1 % of the time, 0.1 s bursts, −105 dBm;
  - moderate: 5 %, 0.2 s, −100 dBm;
  - heavy: 20 %, 0.3 s, −95 dBm.

  These are assumptions, not measurements of the band.
- **Ground and shadowing:** medium-dry ground with two-ray propagation, 4 dB
  shadowing, Rx boosted gain at both ends.

Reach below is the distance up to which 90 % of locations keep corrections
fresh: at most a 1 % chance that the newest complete epoch is more than
10 s old. Options that send only every 10 s cannot meet that by
construction (0 below); the hold table covers them.

### Base height (open ground, no interference)

| Option | 1.5 m | 3 m | 5 m | 8 m | 12 m |
| --- | ---: | ---: | ---: | ---: | ---: |
| Band P today: SF5/BW250, full every 1 s | 778 | 1170 | 1477 | 1759 | 1976 |
| Band P: SF7/BW125, D2 every 2 s | 1170 | 1659 | 1976 | 2645 | 3150 |
| Band P: SF8/BW125, D0 every 5 s | 927 | 1240 | 1659 | 1976 | 2804 |
| Band P: SF7/BW62.5, D3 every 3 s | 1240 | 1759 | 2221 | 2972 | 3540 |
| Band O 141 mW: D1 every 5 s | 1865 | 2495 | 3339 | 3752 | 3977 |
| Band O 141 mW: D3 every 3 s | 1865 | 2972 | 3540 | 3977 | 5322 |
| Band O 490 mW: D1 every 5 s | 2354 | 3540 | 3752 | 5641 | 6719 |
| Band O 490 mW: D3 every 3 s | 2645 | 3752 | 4216 | 6339 | 7549 |

All band O options here use SF5/BW125. Distances are in metres.

### Obstacles (base at 5 m, no interference)

| Option | 0 dB | 10 dB | 20 dB | 30 dB |
| --- | ---: | ---: | ---: | ---: |
| Band P today | 1477 | 778 | 387 | 216 |
| Band P: SF7/BW125, D2 every 2 s | 1976 | 1041 | 548 | 289 |
| Band P: SF8/BW125, D0 every 5 s | 1659 | 434 | 216 | 101 |
| Band P: SF7/BW62.5, D3 every 3 s | 2221 | 982 | 517 | 273 |
| Band O 141 mW: D1 every 5 s | 3339 | 1240 | 653 | 306 |
| Band O 141 mW: D3 every 3 s | 3540 | 1865 | 927 | 488 |
| Band O 490 mW: D1 every 5 s | 3752 | 1659 | 778 | 410 |
| Band O 490 mW: D3 every 3 s | 4216 | 2354 | 1240 | 692 |

Every 10 dB of obstacle loss roughly halves the reach of every option, as
expected where the signal falls 12 dB per doubling of distance. The options
keep their order, except where long packets meet deep fades:

- SF8 with D0 every 5 s drops below today's link from 10 dB on;
- its epochs take 2.5 s on air in five packets, much longer than a fade
  lasts.

### Interference (base at 5 m, 10 dB obstacle loss)

| Option | None | Light | Moderate | Heavy |
| --- | ---: | ---: | ---: | ---: |
| Band P today | 778 | 734 | 734 | 273 |
| Band P: SF7/BW125, D2 every 2 s | 1041 | 1041 | 778 | 289 |
| Band P: SF8/BW125, D0 every 5 s | 434 | 306 | 128 | 96 |
| Band P: SF7/BW62.5, D3 every 3 s | 982 | 825 | 365 | 204 |
| Band O 141 mW: D1 every 5 s | 1240 | 1041 | 616 | 257 |
| Band O 141 mW: D3 every 3 s | 1865 | 1759 | 1566 | 548 |
| Band O 490 mW: D1 every 5 s | 1659 | 1314 | 778 | 410 |
| Band O 490 mW: D3 every 3 s | 2354 | 2354 | 1759 | 778 |

The chance that a full 218-byte fragment meets a burst, under the
interference model:

| Profile | Fragment | Light | Moderate | Heavy |
| --- | ---: | ---: | ---: | ---: |
| SF5/BW250 | 60 ms | 1.6 % | 6.4 % | 23.5 % |
| SF5/BW125 | 119 ms | 2.2 % | 7.9 % | 26.8 % |
| SF7/BW125 | 347 ms | 4.4 % | 13.1 % | 38.2 % |
| SF8/BW125 | 613 ms | 6.9 % | 18.8 % | 49.3 % |
| SF7/BW62.5 | 695 ms | 7.7 % | 20.5 % | 52.3 % |

An epoch is lost when any of its fragments is lost. So the options with long
packets and many packets per epoch fall furthest:

- SF8 with D0 under moderate interference keeps less than a third of its
  quiet-channel reach.
- Band O with D3 every 3 s keeps three quarters.

### Holding the fix and the robot's uplink

The ZED-F9P keeps using corrections up to 60 s old, so the robot can hold
its fix through longer gaps, with slowly growing error. Reach with at most a 1 % chance that the newest
complete epoch is more than 30 s old, base at 5 m:

| Option | Open, quiet | 10 dB, quiet | 10 dB, moderate | 10 dB, heavy |
| --- | ---: | ---: | ---: | ---: |
| Band P today | 1566 | 982 | 927 | 653 |
| Band P: SF9/BW62.5, D4 every 10 s | 2972 | 1240 | 344 | 204 |
| Band O 490 mW: D3 every 3 s | 5322 | 3339 | 3150 | 2645 |
| Band O 490 mW: SF6/BW62.5, D4 every 10 s | 7122 | 3339 | 1477 | 778 |

Slow settings that send every 10 s go furthest on a quiet channel, but they
collapse under interference: SF9/BW62.5 sends 1.9 s packets, and SF6/BW62.5
needs 0.7 s per epoch. They can hold a fix but
never keep it fresh.

The robot's telemetry uplink, at least 90 % of packets received, base at
5 m:

| Option | 0 dB | 10 dB | 20 dB | 30 dB |
| --- | ---: | ---: | ---: | ---: |
| Band P today | 1240 | 548 | 273 | 128 |
| Band O 141 mW: D3 every 3 s | 3339 | 1477 | 778 | 410 |
| Band O 490 mW: D3 every 3 s | 3977 | 1976 | 1170 | 616 |

On today's profile the uplink gives out before the downlink. In band O the
base collinear's receive gain makes up most of the robot's lower power
(141 mW), so the uplink and downlink run out at similar distances.

## Why power wins

1. **Price in airtime.** Each doubling of airtime buys about 3 dB, so band P
   needs four doublings (16 times the airtime) to gain 12 dB. Band O gets
   14.5–19.9 dB free, and its 9 % budget still carries D3 every 3 s.
2. **Exposure.** Slower modulation lengthens every packet, and the chance of
   meeting an interfering burst grows with packet length. Against a strong
   interferer the extra processing gain does little. Power raises the
   signal-to-interference ratio directly.
3. **Freshness.** The robot cares about the age of the newest complete epoch.
   Slow profiles must send larger, rarer epochs to stay inside the channel.
   Fewer epochs per 10 s window and more packets per epoch both raise the
   chance of a stale window.
4. **Where slow modulation helps.** It is the only option on a quiet band P
   channel when band O cannot be used. There, SF7 at 62.5 or 125 kHz extended
   fresh reach by 34–50 % over today's link (open ground, base at 5 m). It
   also suits a hold-only fallback every 10 s, for which band O's SF6/BW62.5
   reaches furthest.

## The live calculator

[`tools/rf_sim/calculator.html`](../../tools/rf_sim/calculator.html) computes
the same comparison in a browser, live, for any base height, robot antenna
height, obstacle loss, interference level, freshness limit, location
coverage and shadowing spread. It also accepts any band, power, antenna, SF,
BW, correction set and interval, and checks the result against the Swedish
limits:

- e.r.p. limit;
- channel bandwidth;
- the 9 % band O budget;
- the SX1262's +22 dBm.

It is a closed-form version of the simulator's model [E]:

- the same time-on-air, sensitivity, packet error, two-ray and interference
  formulas;
- Rician fading taken as one value per 0.4 s of burst (the coherence time at
  the simulator's 0.5 Hz Doppler floor), independent between epochs;
- shadowing at the chosen share of locations;
- the probability that a window of the freshness limit holds no complete
  epoch, worked out from the interval and the epoch success probability.

Checked against the sweep's tables in the 88 cases with a non-zero fresh
reach, it reads 7 % longer on average (spread about ±8 %, worst case +42 %).
In the 110 cases for the hold and uplink criteria it reads 3 % longer.

The largest gaps are at 5 s intervals: there, 300 s of simulated time per
point holds only 60 epochs, so the Monte Carlo's estimate of a 1 % tail is
noisy and errs short.

## Limits

- **Uncalibrated model.** Absolute distances depend on the ground, the
  antennas' real patterns and the losses of the robot's body and the grass.
  The ratios between options are more robust than the distances. Field walks
  with `python -m tools.lora_usb.range_probe` and `python -m tools.rf_sim fit`
  are the calibration route ([RF_SIMULATION.md](RF_SIMULATION.md)).
- **Assumed interference.** The three levels are illustrations, not a survey
  of 869 MHz in Swedish gardens. Bursts are treated as noise, which is
  pessimistic for narrowband FSK interferers that LoRa partly rejects. That
  pessimism falls hardest on the long packets, so the gap under interference
  may be smaller than shown, though not reversed.
- **Shared band O.** 869.525 MHz is also the LoRaWAN RX2 channel. The
  simulation treats other band O traffic as the same random bursts.
- **Obstacles as a constant loss.** Real hedges and houses shadow some
  directions and not others. The sweep shows how reach scales with loss;
  the scenario files in `tools/rf_sim/scenarios` place real obstacles.
- **Flat ground.** Two-ray propagation over flat, medium-dry ground. Slopes
  and terrain are not modelled.

## Reproducing

```sh
python -m tools.rf_sim.trade_study exchange          # the exchange-rate tables
python -m tools.rf_sim.trade_study sweep --workers 8 # the reach tables, minutes
```

The sweep is deterministic: the same command prints the same tables.
