# Antenna placement and range (band P, 869.85 MHz)

Status: practical guidance written from textbook relations, the repository's
own link-budget calculator and manufacturer data. No range was measured with
it. Nothing here promises a distance: terrain, buildings, vegetation, mower
construction and interference decide that. Use it to choose between options,
then measure with `range_probe` (see
[HIL_RUNBOOK.md](HIL_RUNBOOK.md)).

Context: the link runs at 869.85 MHz, SF5/BW250, at no more than 5 mW e.r.p.
(PTSFS 2025:1 band P, see [RF_COMPLIANCE_ASSESSMENT.md](RF_COMPLIANCE_ASSESSMENT.md)).
Because power is capped, range comes from the parts the cap does not cover.

## What counts against the 5 mW and what does not

e.r.p. is the power radiated in the direction of maximum gain, referenced to a
half-wave dipole (EN 300 220-2, the standard cited in the compliance
assessment). A dipole has 2.15 dBi, so:

```text
e.r.p. [dBm] = conducted power [dBm] + antenna gain [dBi] - 2.15 - cable and connector loss [dB]
5 mW = +6.99 dBm
```

| Item | Counts against the 5 mW? | Effect on range |
| --- | --- | --- |
| Transmit antenna gain | Yes, one for one | None, if you lower the conducted power to stay at 5 mW |
| Transmit cable loss | Yes (it lowers e.r.p.) | Only lost if conducted power cannot be raised to compensate |
| Receive antenna gain | No | Adds to the link budget, dB for dB |
| Receive cable loss | No | Subtracts from the link budget, dB for dB |
| Antenna height (either end) | No | Large, see below |

Worked example. A 3 dBi antenna with 1 dB of cable loss at +4 dBm conducted
radiates 4 + 3 - 2.15 - 1 = 3.85 dBm = 2.4 mW: within the limit. The most the
chip may be set to with that antenna and cable is 6.99 - 3 + 2.15 + 1 =
7.14 dBm. Gain on the transmit side is therefore not a range improvement under
a fixed e.r.p. cap; it only reshapes where the power goes (a higher-gain
vertical antenna concentrates it toward the horizon, which suits a flat
garden). The firmware's configured power is the value at the SX1262 output
setting; the module's matching network and connector add losses that nobody
has measured here, so the e.r.p. must be checked by measurement before it is
relied on. The compliance assessment lists this as open evidence.

The consequence for placement: put money and effort into the receive side and
into height, and keep the transmit side honest.

## Heights, and why they matter more than antennas

Over open ground with a reflected path, received power falls with distance as
the fourth power and rises with the product of the two antenna heights, beyond
the breakpoint distance `4 * h1 * h2 / wavelength`
(flat-earth two-ray model; it is what `rf_budget --range` uses). Doubling one
height is worth about 6 dB. The wavelength at 869.85 MHz is 0.345 m.

`rf_budget --range` with a robot antenna at 0.5 m and the `band P, 5 mW,
SF5/BW250` row (model output for comparison only; no terrain, no buildings):

| Base antenna height | Range at 10 dB margin | Range at 25 dB margin |
| ---: | ---: | ---: |
| 1.5 m | 742 m | 313 m |
| 3 m | 1049 m | 442 m |
| 6 m | 1484 m | 626 m |

Reproduce with:

```bash
python3 -m tools.lora_usb.rf_budget --range --base-height-m 3 --robot-height-m 0.5
python3 -m tools.lora_usb.rf_budget --range --base-height-m 3 --robot-height-m 0.5 \
    --rx-gain-dbi 5.15 --margin-db 15       # a better receive antenna, one more margin
```

The margin stands in for everything the model leaves out: walls, trees,
hedges, wet foliage, fading, antenna mismatch, interference. A garden with
trees and buildings will be at the pessimistic end. Do not read the table as
a range; read it as "height buys more than any antenna". SF6 adds 2.5 dB of
sensitivity (the `band P, 5 mW, SF6/BW250` row) at the cost of about 1.7 times
the airtime, see [the SF6 option](#the-sf6-range-option) below.

### Base antenna: mast, roof, eaves

- Mount it as high as is practical and safe, clear of the roof edge and of
  metal roofing, gutters, chimneys and the house's wiring. A mast on a roof or
  gable end beats a window sill by several metres.
- Keep the antenna a few wavelengths (about 1 m or more) away from large
  metal objects and walls. Nearby conductors distort the pattern and detune a
  small antenna.
- A mast, a roof mount and a long cable run are outdoor electrical work.
  Lightning protection, grounding, wind loading and any building or planning
  rules are outside this document and are your responsibility.
- Moving the base modem to the mast is an alternative to a long cable (see
  [coax](#cable-connectors-and-the-position-of-the-modem)): the USB side can be
  run over a powered USB hub or by moving the whole base host, which keeps the
  RF cable short.

### First Fresnel zone clearance

Radio energy travels in an ellipsoid around the line between the antennas, not
a line. The first Fresnel zone radius at a point `d1` from one end and `d2`
from the other (path length `D = d1 + d2`) is

```text
r1 = sqrt(wavelength * d1 * d2 / D)       (or 17.32 * sqrt(d1 * d2 / (f_GHz * D_km)) metres)
```

A common planning rule keeps at least 60 % of `r1` free of obstacles so that
the loss stays close to the free-space value (ITU-R P.530 is the usual
reference; see sources).

At 869.85 MHz and `D = 300 m`:

| Point on the path | d1 | r1 | 60 % of r1 |
| --- | ---: | ---: | ---: |
| Middle | 150 m | 5.1 m | 3.1 m |
| 30 m from the base | 30 m | 3.1 m | 1.8 m |

Worked example. Base antenna 3 m above ground, robot antenna 0.5 m, robot 300 m
away, a 1.8 m hedge 30 m from the base. The straight line is 2.75 m above
ground at the hedge, which clears the hedge by 0.95 m, only about a third of
`r1` (3.1 m): the hedge is inside the Fresnel zone and costs some dB. Raising
the base antenna to 6 m puts the line 5.45 m up at the hedge: 3.65 m of
clearance, more than the 1.8 m (60 % of `r1`) target. The geometry is
cheap to check from a plan view.

Two caveats. First, a mower antenna at 0.5 m cannot have 60 % clearance over a
whole path of several hundred metres (the middle radius alone is 3 m): the
model's two-ray reflection and the ground's roughness decide the result. What
you control is the end near the base, where the zone is narrow: keep hedges,
roof edges, parked vehicles and the house itself out of the first tens of
metres of the line. Second, the rule is for a flat, open path; ground that
rises into the line is a more serious problem than any amount of clearance
elsewhere. Use the walk test to find where the link falls apart instead of
guessing.

## Polarisation: vertical at both ends

Use vertically polarised antennas at both ends and keep them upright. A
mismatch of angle `theta` between the two polarisations costs a factor
`cos^2(theta)` in power: 3 dB at 45 degrees, in principle unlimited at 90
degrees and in practice commonly quoted at 20 dB or more for crossed linear
antennas. A mower that tilts on slopes, or a whip bent over by a roof edge,
will move the loss around. Vertical whips and vertical collinear antennas
also radiate toward the horizon, which is where the robot is.

Real surroundings scatter part of the signal into the other polarisation,
so a crossed pair loses about the environment's cross-polarisation
discrimination rather than an unlimited amount. The site study assumed
8 dB around a house and 15 dB in the open: a robot antenna lying flat cost
8–15 dB in the model, and on an open field at 300–400 m it was the
difference between covering the area and losing it
([SITE_STUDY.md](research/SITE_STUDY.md)). Neither value was measured; the
walk test can measure it by turning the robot's antenna flat at the far
edge.

## Antennas

### The kit's FPC antenna

The XIAO ESP32-S3 and Wio-SX1262 kit ships with a 40 × 7 mm flexible printed
antenna on a 50 mm IPEX cable, 0.04 dBi peak gain, which the manufacturer
describes as for testing. It is not a patch: at about 0.12 wavelength it is
an electrically short radiator whose pattern is a ring around its long
axis, polarised along it. Stick it upright (long axis vertical), on the
inside of the enclosure wall or better outside it, and away from the
battery and metal. Declare its gain in the build: with
`MOWGLI_LORA_ANTENNA_GAIN_CDBI=4` the band P power may be +6 dBm for the
same e.r.p. margin as the default, 2 dB more than with the default dipole
declaration. The manufacturer's 2 dBi rod (195 mm, SMA) with its 120 mm
SMA-to-IPEX cable has about 1.7 dB more gain net of the cable. In band P
that helps only on receive, because the e.r.p. cap holds the transmit side;
in band O it helps at both ends. Mounted outside the enclosure, it is also
less detuned by its surroundings. See
[SITE_STUDY.md](research/SITE_STUDY.md), and [What to buy](#what-to-buy)
for rods that fit.

### What to buy

For each modem, buy one 868 MHz rod with an SMA male plug and one
U.FL-to-SMA-female pigtail, so the rod can stand upright outside the
enclosure. Buy one set per end and a spare. If only one end gets a rod, put
it on the robot: in band P the e.r.p. cap holds the base's transmit side, so
the corrections gain most from the robot's receive antenna. In band O a rod
helps at both ends.

What to look for:

- **Tuned for 868 MHz.** A range of 863–870 or 860–930 MHz is fine; a
  915 MHz or 433 MHz rod is not. Seeed's 915 MHz rod looks the same as its
  868 MHz one.
- **About 2–3 dBi, vertical, omnidirectional.** A 195 mm rod is about a
  half wave at 868 MHz, and a half-wave antenna has little more than its
  2.15 dBi. Claims of 5–10 dBi for a rod that size are not credible. In
  band P extra gain cannot raise the e.r.p. anyway.
- **Ground-plane independent** (a half-wave or sleeve design). Neither the
  board nor a plastic enclosure is a ground plane, so a quarter-wave whip
  loses its match (next section).
- **SMA male, not RP-SMA male.** They look alike. The SMA male plug has a
  centre pin; the RP-SMA male plug has a socket. An RP-SMA antenna on an SMA
  female jack makes no centre contact, and the modem then transmits into
  what is in effect an open port.
- **No stubby antennas** of about 70 mm. They are electrically short, like
  the kit's FPC.
- **The pigtail:** a U.FL plug (also sold as IPEX, I-PEX MHF1 or IPX) to an
  SMA female jack, 100–120 mm of 1.13 mm coax, ideally a bulkhead jack with
  a nut for a hole in the enclosure wall. MHF4 is a smaller connector and
  does not fit. The U.FL socket on the module survives only a few tens of
  matings; fit the pigtail once and change antennas at the SMA end.

Checked 12 December 2026. Prices include VAT, exclude shipping, and change.
No shop is endorsed.

| Antenna | Range | Gain | Length | Where |
| --- | --- | ---: | ---: | --- |
| Seeed 318020269, SMA male | 868 MHz | 2.8 dBi | 195 mm | [Seeed](https://www.seeedstudio.com/External-Antenna-868MHz-L195mm-black-folding-antena-With-Male-SMA-J-p-5045.html) USD 2.49; [Kiwi Electronics](https://www.kiwi-electronics.com/en/2-8dbi-lora-antenna-sma-male-868mhz-195mm-20047) (NL) €3.11, out of stock until 18 December 2026 |
| Seeed 113070002, SMA male, foldable | 868–915 MHz | 2 dBi | 195 mm | [Seeed](https://www.seeedstudio.com/External-Antenna-868-915MHZ-2dBi-SMA-L195mm-Foldable-p-5863.html) USD 2.49; also listed at [Mouser](https://eu.mouser.com/en/ProductDetail/Seeed-Studio/113070002?qs=LnCj936TGbVPf7yIu2VVfA%3D%3D) |
| Delock 89769, SMA plug, tilt joint | 860–870 MHz | 3 dBi | about 135 mm | [BerryBase](https://www.berrybase.de/en/lora-868-mhz-antenne-sma-stecker-3-dbi-omnidirektional-mit-kippgelenk-schwarz) (DE) €19.90, in stock |

- The Seeed 2 dBi rod matches the rod Seeed lists as an accessory for this
  kit, which the site study modelled. Its listing calls it ground-plane
  independent.
- The Seeed 2.8 dBi rod is the 868 MHz-only version, sold for Seeed's E5
  modules. Its listing does not say whether it needs a ground plane.
- The Delock datasheet gives VSWR 1.5 and 45.9 % efficiency. Together with
  3 dBi of gain that implies about 6.4 dBi of directivity, more than a rod
  this size has, so take 3 dBi as an upper bound. Declaring it errs on the
  safe side.

| Pigtail | Length | Where |
| --- | ---: | --- |
| Seeed 321990397, U.FL to SMA-K (female), 1.13 mm | 120 mm | [Seeed](https://www.seeedstudio.com/UF-L-SMA-K-1-13-120mm-p-5046.html) USD 1.90; [BerryBase](https://www.berrybase.de/en/seeed-studio-sma-zu-i-pex-antennen-kabel-gold-flash-sma-120mm-lora-antennenkabel) (DE) €2.50, in stock |
| Delock 88965, U.FL-compatible plug to SMA female bulkhead, splash-proof, 1.13 mm | 100 mm | [BerryBase](https://www.berrybase.de/en/antenna-cable-sma-socket-for-installation-mhf-u.fl-lp-068-compatible-plug-100-mm-1.13-thread-length-10-mm-splash-proof) (DE) €8.50, in stock |
| Electrokit 41013985, U.FL to SMA female, 1.13 mm | 100 mm | [Electrokit](https://www.electrokit.com/en/adapterkabel-sma-u.fl-150mm) (SE) 69 SEK, in stock |

Seeed alone sells both rods and the 120 mm pigtail. BerryBase has the
Delock rod and both of its pigtails in stock.

Declare the antenna you fit; the build flags are in
[HARDWARE.md](HARDWARE.md#erp-guard-and-build-flags). With 0.3 dB for the
pigtail and the firmware's 3 dB band P margin (at most 396 cdBm):

| Antenna | Band P flags | Band P e.r.p. | Band O e.r.p. at +22 dBm |
| --- | --- | ---: | ---: |
| Seeed 2.8 dBi | `TX_POWER_DBM=3`, `ANTENNA_GAIN_CDBI=280`, `CABLE_LOSS_CDB=30` | 3.35 dBm (2.2 mW) | 22.35 dBm (172 mW) |
| Seeed 2 dBi | `TX_POWER_DBM=4`, `ANTENNA_GAIN_CDBI=200`, `CABLE_LOSS_CDB=30` | 3.55 dBm (2.3 mW) | 21.55 dBm (143 mW) |
| Delock 3 dBi | `TX_POWER_DBM=3`, `ANTENNA_GAIN_CDBI=300`, `CABLE_LOSS_CDB=30` | 3.55 dBm (2.3 mW) | 22.55 dBm (180 mW) |

Each flag takes the `MOWGLI_LORA_` prefix. A declared cable loss below the
real one errs on the safe side, as does a declared gain above the real one;
the reverse does not. Nothing in these tables has been measured on this
hardware.

### Quarter-wave whips and ground planes

A quarter-wave whip is 86 mm long at 869.85 MHz in free space
(wavelength / 4, 0.345 m / 4); a physical whip is usually trimmed a few
percent shorter by its manufacturer. It is half of a dipole: the other half is
a conducting surface it works against. Without a ground plane that surface is
the cable shield, the PCB ground and the host, and the pattern and impedance
become unpredictable.

- Give a whip a ground plane of at least about a quarter wavelength of
  radius (about 9 cm) around the feed, or four radials of that length, or use
  an antenna that includes its own counterpoise (a ground-plane or
  colinear antenna with radials, or a half-wave design).
- Mount the whip with the plane horizontal and the whip vertical. Radials
  that droop 30 to 45 degrees lower the pattern toward the ground and are
  commonly used to bring the feed impedance closer to 50 ohm; follow the
  antenna's own datasheet.
- A bare whip screwed onto a board that sits on a table, next to a laptop, is
  the worst case. It is fine for bench use at a metre. Do not judge range with
  it.
- The module connectors are small (u.FL type). Do not strain them; use a
  short pigtail to a panel or bulkhead connector and mount the antenna on the
  enclosure's exterior.

### Distance from metal, the mower body and motors

- Keep the antenna at least a quarter wavelength (9 cm) from any metal and
  prefer a position where it is clear of the body on all sides, at the top
  of the mower. Metal near a small antenna detunes it and shadows one side.
- A mower's blade motor, wheel motors and their controllers radiate
  broadband noise, which raises the receiver noise floor and costs sensitivity
  directly. Keep the antenna and its cable away from motor and power wiring,
  and route the RF cable away from them.
- Measure it. The probe's report includes `noise_floor_dbm`, computed as
  RSSI minus SNR for every received packet. Compare it with the motors off and
  running, and with the mower in the garage and outside: the change tells you
  what the mounting costs without any range test.
- The plastic mower body is not a good ground plane. A whip on a plastic top
  with no counterpoise behaves like the bare-whip case above.

### GNSS and LoRa antenna separation

The 869.85 MHz transmitter is far from the GNSS bands (1.2 and 1.6 GHz), but
a nearby, strong transmitter can overload or desensitise a GNSS front end
and the transmit antenna sits close to the GNSS antenna on a small mower.
No universal minimum distance is reliable, so verify it:

1. Place the antennas as far apart as the mower allows (a metre or more on the
   robot is easy to defend; tens of centimetres needs a check).
2. With the rover tracking in the open, log C/N0 for the GNSS signals
   with the LoRa modem idle, then with the robot-side modem transmitting
   telemetry at its normal rate.
3. A consistent drop of more than 1 or 2 dB-Hz on the weakest tracked signals
   when the modem transmits means the antennas are too close, the GNSS
   antenna needs a better filter, or the cable routing couples them.

Keep GNSS and LoRa coax cables apart for the same reason.

## Cable, connectors and the position of the modem

Loss at 900 MHz, from manufacturer data (see sources):

| Cable | Loss | 3 m | 10 m |
| --- | ---: | ---: | ---: |
| RG174 (thin pigtail coax) | 21.5 dB / 100 ft (about 0.7 dB/m) | 2.1 dB | 7 dB |
| LMR-400 (low-loss 10 mm coax) | 3.9 dB / 100 ft (about 0.13 dB/m) | 0.4 dB | 1.3 dB |

- Keep the RF cable between the radio and the antenna short, and use the thin
  pigtail only for the last few centimetres. A 7 dB loss on the receive side
  costs more range than raising the antenna by a metre earns.
- If the base antenna must sit far from the base host, use a low-loss
  50 ohm cable, or move the modem to the mast and extend the USB side instead
  (USB 2.0 is limited to 5 m per cable segment, so it needs a powered hub or
  a small host at the mast). Keep every connector count low; each adds a
  fraction of a dB and a failure point.
- Seal outdoor connectors and drip-loop the cable. Water in the cable shows
  up as slowly worsening loss, visible in `range_probe` as RSSI trending down
  with distance unchanged.
- Never transmit into an open RF port. Attach the antenna before power.

## Robot antenna mounting

- Vertical, near the top of the mower, as high as the mower's design and any
  shape rules allow, and clear of its body on every side.
- Away from motors, controller and power cables; away from the GNSS antenna as
  above; on a mount that does not flex.
- A compact, ground-independent antenna (a half-wave sleeve design, or a small
  vertical antenna with its own radials) is usually a safer choice than a bare
  quarter-wave whip on a plastic body.
- The mower sits 0.3 to 0.5 m above ground. That height is low for the model,
  so lifting the antenna by even 10 to 20 cm on a short mast is worth testing.

## The SF6 range option

Firmware profile 3 is the same channel with spreading factor 6:

```text
python3 -m tools.lora_usb.rf_budget --plan p-sf6-bw250 --scenario msm4-4c
python3 -m tools.lora_usb.rf_budget --plan p-sf6-bw250 --scenario msm4-3c
```

SF6/BW250 has 2.5 dB more sensitivity (-118.5 dBm against -116.0 dBm) but
every packet is about 1.7 times longer: a full packet takes 101.4 ms instead
of 59.7 ms. With the MSM4 four-constellation diet that is about 68 % shared
occupancy (above the 60 % planning ceiling) and 70.3 % of the host's
transaction capacity (just over the 70 % flag), so it needs a thinner diet:
three constellations (59 %), dual-band (47 %) or every second epoch (33 %), see
`rf_budget --list-scenarios`. Treat SF6 as
a last step after height, antenna and cable have been exhausted, and prove the
RTK result with the thinner content before relying on it.

## Deciding with `rf_budget --range` and `range_probe`

1. Run `rf_budget --range` with your real heights and receive-side gain (net of
   cable loss). Use it to rank options such as a taller mast against SF6, not
   to predict a distance.
2. Put the base on its real mount and run the walk test from
   [HIL_RUNBOOK.md](HIL_RUNBOOK.md) (`range_probe` with an NMEA receiver on
   the robot side). Read the distance bins: the range where PER stays below
   your limit, and the p5 RSSI/SNR there.
3. Change one thing at a time (base height, antenna, cable, robot mount, SF) and
   repeat the same walk. A change that does not move the p5 RSSI by more than
   about 2 dB is within the noise of a walk test.
4. The practical pass criterion is the rover: RTK time to fix, fix retention and
   correction age at the intended working area, with the real diet and the
   mower running.

## Sources

- e.r.p. definition and band-P limits: ETSI EN 300 220-2 V3.3.1 and PTSFS
  2025:1 §148 (links in [RF_COMPLIANCE_ASSESSMENT.md](RF_COMPLIANCE_ASSESSMENT.md)).
- First Fresnel zone radius and the 60 % clearance rule, citing ITU-R P.530:
  [antennadesign.wiki](https://antennadesign.wiki/fresnel-zones) and
  [rftools.io](https://rftools.io/calculators/rf/fresnel-zone/).
- Flat-earth two-ray model, receiver sensitivity and SNR limits: implemented in
  `tools/lora_usb/rf_budget.py`; SNR limits from the Semtech SX1261/2 datasheet.
- Coax loss: [Times Microwave LMR-400 datasheet](https://timesmicrowave.com/wp-content/uploads/2022/06/lmr-400-datasheet-1.pdf)
  (3.9 dB per 100 ft at 900 MHz) and [CoaxRF RG174 guide](https://www.coaxrf.com/cables/rg174/guide)
  (21.5 dB per 100 ft at 900 MHz).
- Polarisation loss `cos^2(theta)` and monopole/ground-plane behaviour:
  standard antenna textbooks (for example Balanis, *Antenna Theory*).
