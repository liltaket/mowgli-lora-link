# Security and EU868 design boundary

Status: authenticated high-level commands are implemented in host software
and off by default. They have been tested without hardware or ROS only. The
firmware now builds only band-P profiles, but no radio measurement has been
made for them and no compliance is claimed.

## Command security decision

CRC, LoRa's private sync word, sessions, sequence numbers, and mock STOP
idempotency do not authenticate a peer. Real mower commands therefore remain
disabled by default, and no radio request maps to Mowgli behaviour without
OSCORE authentication and replay protection.

### Implemented

Host-to-host command protection is OSCORE (RFC 8613) using aiocoap's OSCORE
module, not custom cryptography. Only its message and OSCORE layers are used;
it opens no sockets. The implementation reproduces the RFC 8613 Appendix C.4
request vector in the test suite.

- One random 256-bit master secret and 64-bit salt per paired base and robot,
  generated locally by `mowgli-lora-pair` into `0700` directories with `0600`
  files. The secret is never printed. There are no factory, default or
  repository keys and no radio reset-to-default-key path.
- Distinct fixed 1-byte sender IDs (base `01`, robot `02`), HKDF-SHA-256 and
  AES-CCM-16-128-128 with a 128-bit tag.
- Persistent sender sequence numbers: aiocoap reserves blocks on disk before
  use (fsync, atomic rename). A failed write would let the library continue
  with unpersisted numbers, so the wrapper latches the context unusable until
  restart. Exhaustion also latches.
- Standard replay window. After an unclean robot restart the window is
  unknown, and aiocoap accepts only a request whose protected Echo option
  (RFC 9175) equals the robot's current challenge.
- Freshness: a rotated, short-lived robot challenge (8 random bytes, rotated
  every 10 s, accepted for at most 20 s and only after the robot sent it)
  carried in the protected Echo option, plus a random per-process robot
  target inside the protected payload. Expiry is at most 5 s, anchored to the
  robot clock at the challenge's first transmission.
- The robot persists the highest accepted peer sequence number before any
  side effect and drops anything at or below it (counter rollback, for
  example a restored base backup).
- Logical command IDs are separate from OSCORE sequence numbers. Retries reuse
  the command ID with a new OSCORE sequence number and are answered from a
  cache, never executed twice.
- Authenticated ACKs are protected with the request's nonce and therefore
  verify only against that exact request. They carry `applied`,
  `rejected_not_allowed`, `expired`, `stale`, `wrong_target`,
  `failed_service_call` or `busy`.
- Fail closed before any side effect on missing or malformed keys, wrong
  ownership or permissions, tag failure, replay, unproven freshness, stale
  challenge, wrong target, expiry, counter rollback, or storage failure.
  Unauthenticated failures are dropped without a response.
- A robot allowlist (default `stop`, `home`; `start` opt-in) and an executor
  that calls only `HighLevelControl` with 8, 2 or 1. Nothing maps to
  `/cmd_vel`, PWM, motors, blade, joystick or
  `/hardware_bridge/emergency_stop`.
- The base API listens on loopback only unless explicitly configured, checks
  the `Host` header and requires `application/json`, so a web page in a local
  browser cannot submit commands. The robot's local control socket is `0600`
  and checks the peer UID.

### Not protected or still design

- RTCM, telemetry v2 and the challenge frame are unauthenticated and
  unencrypted. Telemetry discloses the robot position and state to any
  receiver in range and can be forged; use it for display only. A forged
  challenge cannot cause execution (the robot rejects a foreign target or
  value with an authenticated `wrong_target` or `stale`), but it can make
  commands fail.
- `POST /v1/robot/commands` needs a bearer token from a `0600` file owned
  by the service user (`api.token_file`, created on first start when
  commands are enabled), because loopback TCP cannot tell local users apart.
  Any process running as that user, or root, can still send allowed
  commands. Exposing the API beyond loopback (`api.allow_non_loopback`)
  needs an authenticating proxy as well.
- A jammer can always block commands and ACKs. A command whose ACK is lost is
  reported `expired`, meaning unknown outcome.
- STOP is not a safety-rated emergency stop and does not replace local mower
  safety.
- Hardware evidence for timeouts, restarts, power loss and range with the
  security overhead is still missing.

Measured overhead: a protected request is 57-61 bytes and a response 36 bytes
of the 180-byte application body; see
[APPLICATION_PROTOCOL.md](lora/APPLICATION_PROTOCOL.md#authenticated-commands).

Primary standards:

- [RFC 8613: OSCORE](https://www.rfc-editor.org/rfc/rfc8613)
- [RFC 9053: COSE algorithms](https://www.rfc-editor.org/rfc/rfc9053)
- [RFC 9175: OSCORE Echo and request freshness](https://www.rfc-editor.org/rfc/rfc9175)

## Retired 868.3 MHz profile (profile id 1)

The firmware no longer builds this profile; the section describes why. The
band-P profiles that replace it (ids 2 and 3) are described in
[HARDWARE.md](HARDWARE.md). Modems still flashed with the old firmware report
profile id 1, and the host refuses it by default.

The calculated assessment with sources, the per-band arithmetic, and the
recommended path are in
[RF_COMPLIANCE_ASSESSMENT.md](RF_COMPLIANCE_ASSESSMENT.md).

The retired bench profile was 868.3 MHz, 500 kHz, SF5, CR4/5, +10 dBm radio
setting, and about 33% aggregate airtime at the synthetic nominal RTCM load.
It is not approved for continuous operation.

For Sweden, a nominal 500 kHz signal centered at 868.3 MHz spans
868.05–868.55 MHz within the 868.0–868.6 MHz range in
PTSFS 2025:1 section 141: at most 25 mW ERP and at most 1% duty cycle, or
channel access that provides at least equivalent performance. The radio's
+10 dBm setting is conducted output configuration, not measured ERP.

EN 300 220-2 V3.3.1 polite access still imposes clear-channel assessment,
transmission/dialogue/off-time rules, and a 100 seconds/hour limit per 200 kHz.
LoRa CAD detects LoRa activity and is not by itself a calibrated all-signal
energy detector or compliance proof. LBT/AFA cannot make the current roughly
33% single-channel traffic unrestricted.

## Lower-power band candidate (now the firmware default)

The firmware default is now the band-P candidate below (profile ids 2 and 3);
the measurement list that follows still applies and is still open. The
candidate is 869.85 MHz,
250 kHz, at no more than 5 mW measured ERP. PTSFS 2025:1 section 148 lists
869.7–870.0 MHz with a 5 mW ERP limit and without the corresponding duty-cycle
condition. At 869.85 MHz a nominal 250 kHz signal spans 869.725–869.975 MHz,
leaving only 25 kHz nominal margin at each band edge.

This is a design target, not a compliance claim. Before relying on it, measure with the final board, antenna, cable, enclosure, frequency
tolerance, and firmware:

- maximum ERP;
- occupied bandwidth and frequency drift;
- band-edge, out-of-band, and spurious emissions;
- receiver blocking and coexistence;
- range and packet performance with final security overhead;
- full traffic and retry behavior.

For 868.3 MHz operation, firmware would additionally need a persistent
per-transmitter/sub-band airtime budget across retries and restarts, plus a
fully verified channel-access implementation if relying on that alternative.
Functional throughput and regulatory evidence must remain separate reports.

Primary regulatory sources:

- [PTSFS 2025:1, sections 141 and 148](https://www.pts.se/contentassets/b05c8a7d01a64783aafc6a19e1b78590/ptsfs-2025-1-foreskrifter-om-undantag-fran-tillstandsplikt-for-anvandning-av-vissa-radiosandare.pdf)
- [ETSI EN 300 220-2 V3.3.1](https://www.etsi.org/deliver/etsi_en/300200_300299/30022002/03.03.01_60/en_30022002v030301p.pdf)
- [EU Implementing Decision 2025/2499](https://eur-lex.europa.eu/legal-content/SV/ALL/?uri=CELEX%3A32025D2499)
  (lists EN 300 220-2 V3.3.1 as a harmonised standard; the band conditions are
  Decision 2006/771/EC as amended by (EU) 2025/105)
- [Semtech CAD technical note](https://www.semtech.com/uploads/technology/LoRa/cad-ensuring-lora-packets.pdf)
