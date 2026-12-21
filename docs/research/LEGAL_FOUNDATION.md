# Legal foundation for running the link in Sweden

Date: 2026-12-12

Status: desk research in primary sources, linked at the end. This is an
engineering reading of the rules, not legal advice or a ruling. Nothing has
been measured: no e.r.p., bandwidth, emission mask or duty cycle.

Labels: **[R]** read in the cited primary source; **[I]** our inference from
it. Confidence is high (H), medium (M) or low (L).

## Short answer

- **Sound options.** Band P (5 mW, no duty-cycle rule), a sparser band P
  profile, and band O (500 mW e.r.p., at most 10 % airtime per hour) are the
  sound options [R, H].
- **One modem, two bands.** A modem may use band O within 10 % and band P
  without limit in the same hour. Each band's own limit applies to the
  transmissions in that band [R in EN 300 220-2; I for the Swedish reading,
  M–H].
- **Firmware duties.** It must cap e.r.p. per band, lock the frequency and
  bandwidth, and in band O count every emission in any rolling hour, per
  transmitter. The base and the robot each have their own budget [R+I, H].
- **Self-built equipment.** Obligations on placing radio equipment on the
  market (CE marking, declaration of conformity) appear not to apply to a
  one-off private build for own use [R in the Blue Guide; I, M]. The
  conditions for *using* the transmitter apply in full, and breaking them is
  punishable [R, H].

## Who must ensure what

### The equipment

- **RED scope.** The Radio Equipment Directive 2014/53/EU covers "making
  available on the market and putting into service". "Making available"
  needs a commercial activity [R].
- **Own use.** The EU Blue Guide (2022) footnote 49: "When Union
  harmonisation legislation covers own use, this does not refer to the
  occasional manufacturing for own use by a private person in a
  non-commercial context." [R]
- **Swedish law.** Radioutrustningslagen (2016:392) 5 § states that radio
  equipment shall meet the essential requirements, without limiting this to
  marketed equipment. Only amateur equipment is expressly excluded, and the
  sanctions target economic operators [R; I that a private one-off build is
  in practice outside its enforcement, M].
- **Selling changes it.** Selling or handing over modems or kits as a
  commercial activity changes the answer completely [I, H].
- **CE-marked parts do not make a compliant whole.** The Blue Guide says CE
  marking of components "does not automatically guarantee that the finished
  product also complies" [R].
  - Seeed's CE test certificate for the Wio-SX1262 module lists EN 300 220-2
    V3.2.1 [R].
  - The EU declaration for the Wio-SX1262 kit 102010611 lists V3.3.1 [R].
  - Neither states antenna type, gain, power or host conditions. They do not
    cover our antenna, our power setting or our firmware [I, H].

### Using the transmitter

- **Conditions of the exemption.** Licence exemption applies only while the
  conditions in PTSFS 2025:1 are met. Transmitting outside them, knowingly or
  through negligence, is punishable under lag (2022:482) om elektronisk
  kommunikation 13 kap. 1 § (fines or up to six months) [R].
- **Interference and enforcement.** Harmful interference must be stopped or
  reduced at once (3 kap. 23 §). The authority can issue orders with penalty
  payments (11 kap. 5–6 §§) [R].
- **No protection.** Short-range devices have no protection from
  interference and must not cause it [R, ERC/REC 70-03].
- **No other duties found.** No identification, logging or encryption rule
  applies to these bands, and continuous operation is not prohibited [I from
  a search of the texts, M].
- **Keep a file anyway.** Record the profile per band, the e.r.p. calculation
  or measurement, occupied bandwidth, airtime logs, module certificates and
  the antenna datasheet.
- **Authority name.** From 2027-01-01 PTS's tasks move to
  Digitaliseringsmyndigheten [R]. The regulations are expected to carry over.

## Options

PTSFS 2025:1 chapter 3 and the harmonised standards.

| Option | Legal basis | Power, bandwidth, access | Must be enforced | Verdict |
| --- | --- | --- | --- | --- |
| Band P, today | §148; EN 300 220-2 Table 4 | 5 mW e.r.p.; ≤300 kHz; no access rule | e.r.p. cap; frequency and bandwidth lock | Sound [H] |
| Sparse band P (SF7/SF8, BW125) | §148 | As above | As above; the decimation is a capacity choice, not a legal one | Sound [H] |
| Band O, duty-cycle route | §146 "alternativt … ≤ 10 %" | 500 mW e.r.p.; ≤250 kHz (BW125 fits, BW250 does not) | e.r.p. cap; airtime governor in the modem | Sound [H] |
| Band O, polite route | §146; EN 300 220-2 4.6 | 500 mW; 100 s per hour per 200 kHz | Listen before talk, timing below | Worse than 10 % (360 s per hour) [H] |
| Band O plus band P | EN 300 220-2 4.4.3.2; Decision (EU) 2025/105 | Each band's own rule | A separate band O budget; band chosen per packet | Sound [H on the EU text, M on the Swedish reading] |
| 865–868 MHz data network | §140; EN 303 659 | 500 mW; four 200 kHz channels; network access point ≤10 % | Automatic power control (or equivalent); duty cycle | Possible; is one base and one robot a "datanät"? [M] |
| Band Q, polite route | §149; EN 300 220-2 4.6 | 25 mW; 300 kHz; 100 s per hour | Listen before talk | Not worth it: sparse band P gains as much without a limit [H] |
| 2.4 GHz LoRa, non-specific | §186 | 25 mW e.i.r.p.; no access, airtime or bandwidth rule. ERC/REC 70-03 annex 1 and EN 300 440 give 10 mW, so 25 mW is a Swedish limit | e.i.r.p. cap; frequency lock | Sound [H]; new hardware, see [LANE_2G4.md](LANE_2G4.md) |
| 2.4 GHz LoRa, wideband data | §188; EN 300 328 | 100 mW e.i.r.p. with hopping, otherwise 10 mW per MHz | Adaptive hopping, at most 60 ms channel occupancy | Does not fit packets of up to 170 ms [H] |
| Licence | Lag 2022:482 3 kap. | Set by the licence | Licence conditions | No route found to 500 mW without a duty cycle near 869 MHz [M] |

### Band O in detail

- **Text of §146.** "Högsta effekt: 500 mW e.r.p. Teknik för spektrumtillträde
  … ska användas; alternativt får också en sändningscykelbegränsning om
  ≤ 10 % användas." [R]
- **Bandwidth.** EN 300 220-2 Table 4 gives band O a maximum occupied
  bandwidth of 250 kHz. LoRa BW125 at 869.525 MHz fits; BW250 does not [R].
- **No Ton or Toff limits.** The duty-cycle route sets no maximum on-time and
  no minimum off-time in bands O and P. Clause 4.4.12 covers other bands.
  CEPT's 36 s maximum transmission is advisory [R, H].
- **Polite access (Tables 17–18).**
  - Listen for at least 160 µs; transmit at most 1 s at a time (4 s for a
    dialogue); stay off the frequency for at least 100 ms; random back-off.
  - Clear-channel threshold, computed for a 0 dBd antenna: −85 dBm for
    125 kHz at 100–500 mW.
  - LoRa channel activity detection is not energy detection [R; I].
- **No adaptive power control** alternative exists for band O in
  EN 300 220-2 [R].

### Duty cycle: what counts

- **Definition.** Decision (EU) 2025/105: "Σ(Ton)/(Tobs) where Ton is the 'on'
  time of a single transmitter device … Tobs is a continuous one hour period
  and Fobs is the applicable frequency band" [R].
  - The budget is therefore per transmitter and per band. The base and the
    robot each have 10 % in band O [R+I, H].
- **Rolling window.** Enforce over any rolling 3600 s window, not clock
  hours [I, H].
- **What counts as on-time.** Every emission counts: preamble, header, CRC,
  retries, acknowledgements, beacons and test transmissions. Gaps shorter
  than Tdisregard (declared, at most 5 ms) merge into one transmission [R,
  EN 300 220-2 4.4.3].
- **Two bands.** EN 300 220-2 4.4.3.2: equipment on several bands applies
  "the Duty Cycle limit of each individual band" to its transmissions in
  that band. No rule against switching between bands was found [R; I, M–H].

### The 865–868 MHz data-network lane (§140)

- **Text.** 500 mW e.r.p., ≤10 % for nätanslutningspunkter, ≤2.5 % otherwise.
  Four 200 kHz channels. "Automatisk effektreglering krävs, alternativt annan
  teknik för undvikande av störning som har minst en likvärdig nivå av
  spektrumkompatibilitet." [R]
- **EN 303 659 V1.1.1**, now cited in the Official Journal:
  - A fixed 500 mW network access point (type 2) may use 10 %.
  - A 500 mW network node may use 2.5 %; a 500 mW terminal node 0.25 %.
  - The 25 mW types exist only at 915–919.4 MHz [R].
- **Adaptive power control test (5.4.10).** With 75 dB between the base and
  its companion, the peak power must settle at or below +7 dBm. This needs
  feedback from the robot [R].
- **No listen-before-talk.** The standard relies on duty cycle and power
  control [I from the text, H].
- **Network access point.** It must relay between the network and a service
  outside it, with at most 60 minutes delay (4.6.1, 5.6.2). The base relays to
  the web UI and Mowgli Connect [R; I that it qualifies, M].
- **Is one robot enough for a "datanät"?** The EN says "one or more terminal
  nodes"; PTSFS says "flera kortdistansanordningar, inklusive
  nät-anslutningspunkten" [R; I that two devices suffice, M].

## What the firmware and host must enforce

1. **e.r.p. cap per profile at compile time.**
   e.r.p. = conducted − cable loss + antenna dBi − 2.15. Caps: 6.99 dBm
   (band P), 13.97 dBm (band Q), 26.99 dBm (band O). With 22 dBm conducted,
   band O allows just under 5 dBd of net antenna gain (gain minus cable loss).
2. **Fixed profiles only.** Allow only the listed frequency, bandwidth and
   power profiles, including in test and debug commands.
3. **Band O airtime governor in the modem.**
   - Count every emission (time-on-air or measured, whichever is longer).
   - Reserve the airtime before transmitting.
   - Enforce over any rolling 3600 s.
   - Treat the budget as used after a reboot unless it was persisted, so a
     reboot loop cannot exceed it.
   - Target 9 % (324 s per hour) under a hard 10 % cap.
4. **Low supply voltage.** On a battery robot, stay within the limits or
   stop transmitting (EN 300 220-2 4.4.10).
5. **Measure before relying on it** (EN 300 220-2 clause 4):
   - occupied bandwidth over temperature;
   - band-edge limits (0 dBm/1 kHz at the edge, −36 dBm 200 kHz beyond);
   - spurious emissions (−36 dBm below 1 GHz, −54 dBm in broadcast bands,
     −30 dBm above 1 GHz);
   - e.r.p. with the real antenna.

## Practical notes

- **Antenna mast.** A mast may need a building permit, depending on the
  municipality, its height and its distance to the plot boundary. Check
  locally.
- **Which Wio board?** Our docs name the Wio-SX1262 B2B kit; the XIAO header
  board (113010003) carries a different certificate. Check which one you
  have.

## Not verified

- Any RF measurement.
- Any PTS decision on what counts as a "datanät".
- The EU RED Guide's text on modules (the official link was dead).
- Fee changes after PTSFS 2025:3, and the 2027 handover to
  Digitaliseringsmyndigheten.

## Sources

- PTSFS 2025:1:
  <https://pts.se/contentassets/b05c8a7d01a64783aafc6a19e1b78590/ptsfs-2025-1-foreskrifter-om-undantag-fran-tillstandsplikt-for-anvandning-av-vissa-radiosandare.pdf>
- ETSI EN 300 220-2 V3.3.1:
  <https://www.etsi.org/deliver/etsi_en/300200_300299/30022002/03.03.01_60/en_30022002v030301p.pdf>
- ETSI EN 303 659 V1.1.1:
  <https://www.etsi.org/deliver/etsi_en/303600_303699/303659/01.01.01_60/en_303659v010101p.pdf>
- Commission Implementing Decision (EU) 2025/105 (SRD technical annex):
  <https://publications.europa.eu/resource/celex/32025D0105>
- Commission Implementing Decision (EU) 2025/2499 (harmonised standards):
  <https://publications.europa.eu/resource/celex/32025D2499>
- ERC Recommendation 70-03: <https://docdb.cept.org/download/4635>
- Directive 2014/53/EU: <https://publications.europa.eu/resource/celex/32014L0053>
- The Blue Guide 2022:
  <https://publications.europa.eu/resource/uriserv/OJ.C_.2022.247.01.0001.01.ENG>
- Radioutrustningslag (2016:392):
  <https://www.riksdagen.se/sv/dokument-och-lagar/dokument/svensk-forfattningssamling/radioutrustningslag-2016392_sfs-2016-392/>
- Lag (2022:482) om elektronisk kommunikation:
  <https://www.riksdagen.se/sv/dokument-och-lagar/dokument/svensk-forfattningssamling/lag-2022482-om-elektronisk-kommunikation_sfs-2022-482/>
- PTSFS 2025:3 (fees):
  <https://pts.se/contentassets/75482acb47a74e4a8cdf94a55a69d393/ptsfs-2025_3-foreskrifter-om-avgifter.pdf>
- Seeed certificate documents (the module's CE test certificate is in the same
  directory as its declaration):
  <https://files.seeedstudio.com/Seeed_Certificate/documents_certificate/113010003-EUDOC.pdf>
  and
  <https://files.seeedstudio.com/Seeed_Certificate/documents_certificate/102010611-EUDOC.pdf>
