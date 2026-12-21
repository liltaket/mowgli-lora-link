# What makes the link work well, legally: the foundation

Date: 2026-12-12

Status: this document joins the separate studies into one decision basis.
Nothing in it was measured on a radio, an antenna or a GNSS receiver. The
evidence behind each statement is labelled:

- **[L]** legal text read in the primary source
  ([LEGAL_FOUNDATION.md](LEGAL_FOUNDATION.md));
- **[C]** read in MowgliNext, Universal GNSS or RTKLIB source code;
- **[E]** arithmetic with the repository's airtime and link models
  ([RANGE_OPTIONS.md](RANGE_OPTIONS.md));
- **[S-RF]** Monte Carlo link simulation, uncalibrated
  ([RF_SIMULATION.md](RF_SIMULATION.md));
- **[S-RTK]** RTKLIB processing of recorded Nordic base and rover data with
  corrections thinned, delayed and lost
  ([RTK_CORRECTION_SIM.md](RTK_CORRECTION_SIM.md));
- **[S-T]** the power-against-airtime sweep over base height, obstacles and
  interference ([TRADE_STUDY.md](TRADE_STUDY.md)), the same uncalibrated
  link model as [S-RF];
- **[S-Site]** the short-range site study with the kit antennas
  ([SITE_STUDY.md](SITE_STUDY.md)), the same uncalibrated link model;
- **[T]** software tests and builds in this repository.

## Answer

- **Three lanes are legal for 24/7 use in Sweden** [L]:
  - band P at 5 mW e.r.p. with no airtime limit (today's link);
  - the same band with a slower, more sensitive profile;
  - band O at up to 500 mW e.r.p. with at most 10 % airtime per hour and
    transmitter.

  Nothing else near 869 MHz gives more without a licence.
- **The robot does not need 1 Hz corrections** [C, S-RTK]:
  - MowgliNext acts on RTK Fixed and accuracy, not on correction age.
  - The F9P accepts corrections up to 60 s old.
  - In RTKLIB a fix held with corrections every 2–5 s, with lost epochs, and
    with fewer constellations, within 1.6 cm (H95) on baselines up to
    2.8 km.
  - What sparser corrections cost is time to first fix and re-fix speed,
    not the fix itself.
- **The one harmful case is a partial epoch** [S-RTK]: an epoch from which
  one constellation's message was lost.
  - In RTKLIB it produced wrong fixes. Dropping the whole epoch did not.
  - The robot therefore forwards only complete epochs; the robot service
    does this by default [T].
- **Band O gives the most range by far** [E, S-RF]:
  - +17.5 to +23 dB over today's link.
  - In the simulated gardens it kept more than 99.7 % epoch delivery in
    every sensitivity case, with margin to spare.
  - The price is a correction every 3–5 s and a thinned message set, which
    the RTK results say the robot tolerates.
- **Power beats airtime** [E, S-T]:
  - Slower modulation buys about 3.1 dB per doubling of airtime. Band O
    buys 14.5–19.9 dB at the same modulation with no extra airtime.
  - The best band O setting kept corrections fresh 1.9–2.7 times as far as
    the best band P setting at every base height, obstacle level and
    interference level swept. Interference widens the gap, because long
    packets are hit more often.
  - In band O, GPS + Galileo every 3 s matched or beat three constellations
    every 5 s in every case.
  - Each doubling of the base antenna's height adds about 6 dB, as much as
    two doublings of airtime.
- **At short range the antennas' orientation matters more than the
  profile** [S-Site]:
  - The kit's antenna is a small printed strip (0.04 dBi), polarised along
    its length. Lying flat at the robot it cost 8–15 dB in the model.
  - With both kit antennas upright, today's profile covered at least 95 %
    of a garden up to 100 m from an indoor base when each wall loses up to
    20 dB, and 97 % of an open field to 400 m from a base at 1 m or higher.
  - No slower band P profile beat today's 1 s cadence with the full
    four-constellation set, which also gives the fastest first fix.
- **Recommended order:**
  1. Raise the base antenna and use Rx boosted gain (built). Measure the
     range on band P.
  2. If band P does not cover the garden, switch both modems to the band O
     lane (built, not flashed). GPS + Galileo every 3 s is the more robust
     choice; three constellations every 5 s keeps more satellites.
  3. Keep NTRIP over Wi-Fi or LTE as the full-rate path wherever the robot
     has it.

## Decision

2026-12-21: development continues on the 2.4 GHz lane, profile 5
([LANE_2G4.md](LANE_2G4.md)). It has no airtime limit, so corrections go out
every second at three times band P's radiated power. Accepted costs: new
modem boards, two constellations instead of four, and shorter reach through
dense woodland. Bands P and O stay available for the SX1262 boards.

## The legal frame

| Lane | Rule | Must be enforced | Built |
| --- | --- | --- | --- |
| Band P 869.7–870.0 MHz | PTSFS 2025:1 §148: 5 mW e.r.p., ≤ 300 kHz, no duty cycle [L] | e.r.p. cap, frequency and bandwidth lock | Profiles 2 and 3; compile-time e.r.p. guard [T] |
| Band O 869.40–869.65 MHz | §146: 500 mW e.r.p., ≤ 250 kHz, ≤ 10 % airtime per rolling hour per transmitter [L] | e.r.p. cap; airtime governor in the modem | Profile 4 (`modem_band_o`); e.r.p. guard at 500 mW; governor at 9 % with a flash ledger across resets [T] |
| 2400–2483.5 MHz | §186: 25 mW e.i.r.p., no duty cycle [L] | e.i.r.p. cap, frequency lock | Profile 5 (`modem_2g4`) for SX1280 boards; guard at 25 mW [T] |
| 865–868 MHz data network | §140: 500 mW, four channels, ≤ 10 % for a network access point, power control required [L] | Adaptive power control | Not built: whether one base and one robot form a "data network" is open |

- **Duty cycle** is counted per transmitter and per band over any continuous
  hour [L]. The base and the robot each have their own budget.
- **Self-built modems.** CE marking obligations appear not to apply to a
  one-off private build for own use. The conditions for using the
  transmitter apply in full [L].

## What the robot needs

From MowgliNext `main` and Universal GNSS
([MOWGLI_INTEGRATION.md](../MOWGLI_INTEGRATION.md#sparser-corrections-what-the-robot-tolerates)) [C]:

- **Blades** run only with RTK Fixed and horizontal accuracy of at most
  5 cm.
- **The localization guard** stops the robot after 3 s at worse than 0.30 m,
  or when GNSS status is more than 5 s old.
- **Correction age** has no limit of its own in MowgliNext. The receiver's
  limits are far above 5 s: 60 s on the F9P, 120 s in the Unicore profile.
- **Settings:**
  - With sparse corrections, raise Universal GNSS's
    `rtcm_forwarding_activity_timeout_s` (5 s) to about three intervals.
  - The receivers' own age limits stay as they are.

What RTK tolerates, from RTKLIB on two Nordic baselines (11 m and 2.8 km,
static geodetic receivers processed kinematically, open sky) [S-RTK]:

| Corrections | Fix % (11 m / 2.8 km) | H95 cm (11 m / 2.8 km) | Median time to first fix s |
| --- | --- | --- | --- |
| Full set every 1 s | 99.5 / 99.6 | 0.2 / 0.9 | 31 / 36 |
| Full set every 5 s | 99.5 / 99.6 | 0.3 / 0.9 | 31 / 36 |
| GPS + Galileo, 10 satellites each, every 3 s | 99.4 / 99.4 | 0.3 / 1.1 | 42 / 42 |
| Full set every 5 s, half of the epochs lost | 99.4 / 99.5 | 0.6 / 1.1 | 34 / 38 |
| Three constellations every 5 s, 30 % of each constellation's messages lost | 99.4 / **83.8** | 0.4 / 1.6 | 40 / 42 |
| The same, but incomplete epochs dropped | 98.5 / 98.9 | 1.0 / 1.3 | 36 / 42 |

A mower under trees will do worse than these open-sky stations. The F9P
and UM98x engines also differ from RTKLIB. These numbers rank the options;
they do not predict the garden.

## What each lane carries and reaches

Base airtime for the correction stream, SF5/BW125 for band O [E]:

| Diet (per epoch) | Band P SF5/BW250 every 1 s | Band O every 3 s | Band O every 5 s |
| --- | ---: | ---: | ---: |
| D0: G/E/C, 2 signals, all satellites (605 B) | 23.3 % | 15.9 % | 9.7 % |
| D1: as D0, at most 10 satellites each (519 B) | 18.1 % | 12.4 % | 7.6 % |
| D2: as D0, at most 8 satellites each (432 B) | 15.8 % | 10.8 % | 6.7 % |
| D3: GPS + Galileo, at most 10 each (346 B) | 12.2 % | 8.4 % | 5.2 % |
| D4: GPS + Galileo, at most 8 each (288 B) | 10.6 % | 7.4 % | 4.6 % |

Band O's governor allows 9 %, so D1/D2 every 5 s and D3/D4 every 3 s fit.
The robot's telemetry at its default 0.5 Hz takes about 2 % of its own
budget.

Range, relative to today's band P profile (maximum path loss 127.3 dB) [E]:

| Step | Gain |
| --- | ---: |
| Base antenna at 4 m instead of 1.5 m (two-ray) | +8.5 dB |
| Base antenna at 8 m | +14.5 dB |
| Rx boosted gain (datasheet) | up to ~4 dB |
| Band O at 141 mW e.r.p. (dipole, SF5/BW125) | +17.5 dB |
| Band O at 500 mW e.r.p. (collinear) | +23 dB |

In the simulated gardens (open lawn to 1.5 km, a house between base and
robot, a wooded edge), every lane worked with Rx boosted gain [S-RF]:

- **Today's profile is the weakest:** 91.7–96.6 % epoch delivery.
- **Band O** delivered 99.9–100 % of epochs.
- **Stress case** (base at 1.5 m, 15–20 dB of extra loss): band O at 500 mW
  still reached 875–1150 m, against 275–375 m for today's profile.
- **Calibration:** the model is uncalibrated, so these are comparisons. The
  calibration route is `python -m tools.lora_usb.range_probe` walks, then
  `python -m tools.rf_sim fit`.

## Tradeoffs

| Lane | Range | Correction rate and content | Robot effect [S-RTK] | Complexity | Status |
| --- | --- | --- | --- | --- | --- |
| Band P SF5/BW250, full set every 1 s | Baseline | Everything | Fastest fix and re-fix | Lowest | Built; boosted gain added [T] |
| Band P, slower profile (SF7/SF8 BW125) | +8 to +10.5 dB; most of it lost under interference [S-T] | Every 2–5 s, thinned; 35–50 % airtime on a shared channel | Fix held; slower re-fix | Needs a new firmware profile and longer link time-outs | Not built |
| Band O SF5/BW125, three constellations every 5 s | +17.5 to +23 dB | Every 5 s, 10 satellites per constellation | Fix held; TTFF about unchanged; re-fix slightly slower at 2.8 km | Airtime governor, flash ledger, thinning, complete-epoch gate | Built, not flashed [T] |
| Band O SF5/BW125, GPS + Galileo every 3 s | +17.5 to +23 dB | Every 3 s, two constellations | Fix held; TTFF +6–11 s; fastest single-epoch re-fix in the data | As above | Built, not flashed [T]; close to the 9 % budget |
| NTRIP over Wi-Fi or LTE | Network coverage | Full rate | Best | Robot needs connectivity | Caster built into the base station |

Band O also brings costs that no simulation covers:

- **Channel sharing.** 869.525 MHz is the LoRaWAN RX2 downlink channel.
  Other band O users and gateways share the band.
- **Airtime use.** The governor refuses sends once the hour's budget is used,
  so a misconfigured diet loses corrections rather than breaking the law.
- **Restarts.** After a reset the modem resumes from its flash ledger. Only
  without a usable record (the first boot of an image) does it wait an hour.

## What is built

All of it is software-tested only [T]:

- **Firmware.**
  - Rx boosted gain in every profile.
  - The band O profile with its e.r.p. guard.
  - The 2.4 GHz profile for SX1280 boards with its e.i.r.p. guard.
  - The airtime governor with a write-ahead flash ledger, tested in host
    simulation with resets and power loss.
- **Base.**
  - RTCM thinning: epoch decimation by GNSS time, constellation selection,
    and signal and satellite caps with an MSM re-encoder.
  - An epoch's end mark is kept on a queued frame where possible, and also
    when the preset drops the epoch's last MSM.
  - Airtime handling, with the budget shown on the web page.
  - Station position and GLONASS bias messages (1005/1006/1230) every 2 s on
    band P, every 10 s on a thinned band O link, for a faster first fix.
  - A Raspberry Pi 4 installer and serial device detection, tested in amd64
    Debian Bookworm and Trixie containers, not on a Pi.
- **Robot.**
  - The epoch gate: MSMs are held per epoch and released only as complete
    epochs, checked against the base's message IDs and the expected
    constellations. On by default.
- **Tools.**
  - `rf_budget` with a band O plan and `--filter-config`.
  - `tools/rf_sim`: the link simulator and its field-data fit.
  - `tools/rtk_sim`: the RTKLIB thinning and loss study.
  - `tools/rf_sim/trade_study.py` and `tools/rf_sim/calculator.html`: the
    power-against-airtime sweep and a live browser version of it.

## What only hardware can settle

Before any lane is used 24/7:

1. **Emissions.** Measure e.r.p. with the real antenna, cable and board,
   plus occupied bandwidth and frequency error. The firmware guard only
   checks declared values.
2. **Airtime.** Measure the duty cycle on real band O traffic, the governor's
   lease margin, and the ledger's flash write latency.
3. **Range.** Do `range_probe` walks with the base antenna where it will
   stand. Fit the simulator to them and re-run the comparison.
4. **Receiver behaviour.** On the robot's own receiver (F9P or UM98x), with
   the chosen diet and interval, check:
   - time to fix, fix rate and accuracy under the garden's trees;
   - acceptance of re-encoded MSMs, of frames with the end mark moved, and
     of gated epochs.
5. **Robot settings.** Check MowgliNext's blade and guard behaviour with the
   longer RTCM activity timeout.

## Open decisions

- **Which band O diet**, if band O is used. Three constellations every 5 s (more satellites,
  more margin under the budget), or GPS + Galileo every 3 s (fresher
  corrections, little budget margin). The trade study favours GPS + Galileo
  every 3 s for range and against interference.
- **Whether to pursue a slow band P profile at all.** Band O gives about
  twice its gain in dB, and slow profiles suffer most from interference.
