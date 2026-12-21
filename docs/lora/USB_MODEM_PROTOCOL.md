# LoRa USB modem protocol v1

Status: Phase 2 prototype contract. The framing, strict validation, session
boundary, correlated responses, and local-TX-versus-peer-receipt distinction
are intended to survive. Message IDs, the 200-byte radio payload ceiling, the
one-command window, and the unauthenticated radio envelope remain prototype
choices until later protocol, scheduler, regulatory, and security review.

## Question under test

Can the two identical ESP32-S3/SX1262 boards act as symmetric binary modems so
that mock host roles can exchange opaque data through this complete path?

```text
mock base -> USB -> ESP -> LoRa -> ESP -> USB -> mock robot
```

The firmware has no BASE/ROBOT role and no knowledge of Mowgli commands or
RTCM. Host software owns all application semantics.

## Common integer and checksum rules

- All multibyte integers are big-endian.
- Signed metric fields use two's-complement representation.
- CRC is CRC16-CCITT-FALSE: polynomial `0x1021`, initial value `0xffff`, no
  reflection, XOR-out zero.
- CRC covers every decoded byte before the CRC field. The CRC itself is stored
  as a big-endian `u16`.
- Check vector: ASCII `123456789` has CRC `0x29b1`.

## USB framing

One USB frame is `COBS(decoded frame) || 0x00`. Empty delimiters are ignored.
Receivers discard an oversized or malformed frame through the next delimiter
and must recover on the next valid frame.

Decoded frame:

| Offset | Field | Size |
| ---: | --- | ---: |
| 0 | magic, ASCII `MU` | 2 |
| 2 | version, `1` | 1 |
| 3 | message type | 1 |
| 4 | flags, must be zero | 1 |
| 5 | reserved, must be zero | 1 |
| 6 | host session | 4 |
| 10 | request sequence | 4 |
| 14 | payload length | 2 |
| 16 | payload | 0-256 |
| 16 + length | CRC16 | 2 |

Maximum decoded size is 274 bytes. Length must match exactly. Bad COBS, CRC,
magic, version, flags, reserved, or length is counted and silently discarded;
untrusted noise must not trigger response floods.

### USB message types

Responses echo the request's session and sequence. Unsolicited events use the
active session and sequence zero.

| ID | Name | Direction | Payload |
| ---: | --- | --- | --- |
| `0x01` | `HELLO` | host -> modem | empty |
| `0x81` | `INFO` | modem -> host | `device_id[6], boot_id:u32, capabilities:u32, max_air_payload:u16, radio_ready:u8, profile_id:u8, uptime_ms:u32` |
| `0x02` | `RADIO_SEND` | host -> modem | 1-200 opaque bytes |
| `0x82` | `RADIO_TX_RESULT` | modem -> host | `boot_id:u32, air_sequence:u32, tx_duration_us:u32` |
| `0x90` | `RADIO_RX` | modem -> host | `sender_boot_id:u32, air_sequence:u32, rssi_centi_dbm:i16, snr_centi_db:i16, receive_uptime_ms:u32, opaque_payload[]` |
| `0x03` | `GET_LINK_STATUS` | host -> modem | empty |
| `0x83` | `LINK_STATUS` | modem -> host | `boot_id:u32, uptime_ms:u32, radio_state:u8, reserved[3], tx_ok:u32, rx_ok:u32, rx_bad:u32, usb_bad:u32, radio_errors:u32, usb_event_drops:u32` |
| `0x04` | `GET_DIAGNOSTICS` | host -> modem | empty |
| `0x84` | `DIAGNOSTICS` | modem -> host | ten `u32` values described below |
| `0x05` | `GET_RADIO_CONFIG` | host -> modem | empty |
| `0x85` | `RADIO_CONFIG` | modem -> host | `frequency_hz:u32, bandwidth_hz:u32, spreading_factor:u8, coding_rate_denominator:u8, preamble_symbols:u16, tx_power_dbm:i8, reserved:u8 = 0, antenna_gain_cdbi:i16, cable_loss_cdb:i16, erp_cdbm:i16` (20 bytes) |
| `0x06` | `GET_AIRTIME` | host -> modem | empty |
| `0x86` | `AIRTIME` | modem -> host | `window_s:u16, bucket_s:u16, limit_ms:u32, budget_ms:u32, used_ms:u32, remaining_ms:u32, warmup_remaining_ms:u32, refused:u32, overruns:u32, charged_total_ms:u32` (36 bytes), optionally followed by `ledger_state:u8, reserved:u8 = 0, ledger_reservation_ms:u16, ledger_writes:u32, ledger_write_failures:u32` (48 bytes) |
| `0xff` | `ERROR` | modem -> host | `code:u16, driver_detail:i16, rejected_type:u8` |

Capability bits are `OPAQUE_RADIO=1<<0`, `RX_METRICS=1<<1`,
`LOCAL_TX_RESULT=1<<2`, `BENCH_PROFILE=1<<3`, `REGULATED_PROFILE=1<<4`,
`RADIO_CONFIG=1<<5` and `AIRTIME_GOVERNOR=1<<6`. Band-P and 2.4 GHz builds clear
`BENCH_PROFILE` and `AIRTIME_GOVERNOR` and set `REGULATED_PROFILE` and
`RADIO_CONFIG`; band-O builds also set `AIRTIME_GOVERNOR`. The retired
868.3 MHz firmware set `BENCH_PROFILE` only.

`INFO.profile_id` identifies the compiled radio profile: `1` is the retired
868.3 MHz / 500 kHz bench profile (reserved), `2` is `P_SF5_BW250`
(869.850 MHz, 250 kHz, SF5), `3` is `P_SF6_BW250` (same channel, SF6), `4`
is `O_SF5_BW125` (869.525 MHz, 125 kHz, SF5, band O, duty-cycle limited) and
`5` is `G_SF9_BW812` (2482.3 MHz, 812.5 kHz, SF9, SX1280 boards).
Hosts that transmit should treat any profile outside an operator-approved set
as unusable, and should refuse profile `4` unless `AIRTIME_GOVERNOR` is set.

### Radio configuration

`GET_RADIO_CONFIG` is an additive read-only request, advertised by capability
bit `RADIO_CONFIG`. It follows the normal request/response, session,
cached-retransmission and error rules; a non-empty payload yields `BAD_PAYLOAD`.
It does not change radio state and does not change the `LINK_STATUS` or
`DIAGNOSTICS` layouts. `RADIO_CONFIG` reports the values compiled into the
image: `frequency_hz` and `bandwidth_hz` in Hz, `coding_rate_denominator` as
the `x` of CR 4/x, `tx_power_dbm` as the SX1262 conducted setting,
`antenna_gain_cdbi` and `cable_loss_cdb` as the build-time declarations in
hundredths of dBi and dB, and `erp_cdbm` as the computed e.r.p. in hundredths of
dBm (`tx_power*100 + antenna_gain - 215 - cable_loss`). These are declared and
computed values, not measurements. Hosts fetch it once per session after
`HELLO`.

### Airtime governor

`GET_AIRTIME` is an additive read-only request, advertised by capability bit
`AIRTIME_GOVERNOR` and answered only by builds for a band with a duty-cycle
limit; other builds answer `UNSUPPORTED_TYPE`. It follows the normal
request/response, session, cached-retransmission and error rules; a non-empty
payload yields `BAD_PAYLOAD`. It does not change any other payload layout.

The governor limits the modem's cumulative on-air time in any window of
`window_s` (3600 s) to `budget_ms`. `limit_ms` is the band's duty-cycle limit
(360 000 ms for 10 %), the compile-time maximum of the budget. `bucket_s` is
the granularity of the sliding window. `used_ms` is the airtime the governor
still counts against new transmissions, rounded up. After a reset it includes
what the modem restored from its ledger or, with no usable ledger record, the
whole budget it assumes for the hour before the reset; `warmup_remaining_ms`
says how long that assumption still applies (3 600 000 ms right after such a
reset, 0 after a restore). `remaining_ms` is the budget left now, rounded
down. `refused`, `overruns` (transmissions measured longer than their lease)
and `charged_total_ms` are wrapping counters since the modem started.

Builds that keep a persistent airtime ledger append 12 bytes. `ledger_state`
says what the last reset found: `0` no record (first boot or erased storage,
full warm-up), `1` a record that was restored, or `2` records that were
damaged, inconsistent or written by a build with another record layout,
budget, window, T_disregard or profile (full warm-up).
`ledger_reservation_ms` is the airtime each record reserves for the
transmissions that follow it. `ledger_writes` (records stored) and
`ledger_write_failures` (record writes or erases that failed) are wrapping
counters since the modem started. Hosts accept the 36-byte and the
48-byte form and reject any other length or a non-zero reserved byte.

A `RADIO_SEND` that would exceed the budget, or that needs a new ledger record
the modem could not store, is refused with `AIRTIME_EXHAUSTED` before anything
is transmitted; both count in `refused`. Its `driver_detail` is the number of
seconds, at least 1, until a packet of that size would fit if nothing else were
sent, or until the modem tries to store a record again if that is later. Hosts
should treat this as a definite non-delivery of that payload, keep the session
and the modem in service, and wait before the next send. No request changes
the governor's state or its ledger.

Error codes are `UNSUPPORTED_TYPE=1`, `BAD_PAYLOAD=2`, `NOT_READY=3`,
`WRONG_SESSION=4`, `BUSY=5`, `STALE_SEQUENCE=6`, `SEQUENCE_REUSED=7`,
`RADIO_FAILURE=8` and `AIRTIME_EXHAUSTED=9`. Only an integrity-validated
request may receive a correlated error.

`RADIO_TX_RESULT` proves only that the local radio finished transmitting. It
is not a peer delivery acknowledgement. A host timeout leaves the transmission
outcome unknown and must not cause an automatic retransmission.

### Diagnostic stage counters

`DIAGNOSTICS` is an additive troubleshooting extension. It does not change
the published `LINK_STATUS` layout. Its 40-byte payload contains these
big-endian `u32` values in order:

1. integrity-valid USB frames received;
2. USB commands accepted by the active session;
3. valid `RADIO_SEND` commands accepted;
4. radio transmissions started;
5. radio transmissions completed successfully;
6. valid radio packets received;
7. `RADIO_RX` events placed in the USB queue;
8. `RADIO_RX` events written to USB CDC;
9. USB event drops;
10. current USB output queue depth.

The first nine values are wrapping counters; hosts calculate deltas modulo
`2^32`. Queue depth is a snapshot, not a counter. An accepted diagnostics
request itself increments the first two counters before its response is
created. All values reset when the ESP restarts, which is visible through the
separate boot ID returned by `INFO` and `LINK_STATUS`.

## Radio envelope

LoRa already preserves packet boundaries, so no COBS is used over the air.
The PHY CRC remains enabled in addition to the application CRC.

| Offset | Field | Size |
| ---: | --- | ---: |
| 0 | magic, ASCII `ML` | 2 |
| 2 | version, `1` | 1 |
| 3 | type, `OPAQUE=1` | 1 |
| 4 | flags, must be zero | 1 |
| 5 | reserved, must be zero | 1 |
| 6 | sender boot ID | 4 |
| 10 | air sequence | 4 |
| 14 | payload length | 2 |
| 16 | opaque payload | 1-200 |
| 16 + length | CRC16 | 2 |

Maximum radio packet size is 218 bytes. A new air sequence is allocated for
each new transmission attempt and is independent of the host request sequence.
Boot IDs distinguish restarts probabilistically; they are not device identity,
authentication, or replay protection.

## Session, retry, and restart contract

1. At boot the modem generates a nonzero boot ID, initializes the radio, and
   listens. It performs no autonomous transmission.
2. A host chooses a random nonzero session and sends `HELLO` with a nonzero
   sequence. `INFO` establishes the session even when `radio_ready` is false.
3. A new session clears request history and pending host work. The host may
   have only one command outstanding.
4. Request sequences strictly increase. An identical retransmission of the
   most recently completed request returns its cached response without a new
   radio transmission. Reusing that sequence with different bytes yields
   `SEQUENCE_REUSED`; an older sequence yields `STALE_SEQUENCE`.
5. `RADIO_SEND` is not queued in Phase 2. A request received while the radio or
   another command is busy yields `BUSY`.
6. After TX completion or failure the modem returns to continuous RX.
7. Serial reopen starts with a delimiter and a fresh `HELLO` session. Delayed
   messages from older sessions cannot satisfy current requests.
8. ESP or host restart makes any outstanding send outcome unknown. Neither
   side automatically resends an opaque payload.
9. Radio events are held only in a bounded USB output queue. Events are dropped
   rather than blocking radio work when USB is unavailable or backpressured;
   drops are observable in `LINK_STATUS`.

## Phase 2 acceptance boundary

- Shared golden frames and corruption/recovery tests agree across C++ and
  Python implementations.
- Wrong length, CRC, version, flags, session, stale sequence, and oversized
  send cannot invoke radio transmission.
- Duplicate completed `RADIO_SEND` causes one physical transmission and the
  cached result is returned.
- Mock BASE and ROBOT exchange tagged opaque request/reply payloads in both
  initiator directions through the two physical modems.
- USB reconnect and device restart are visible and cannot turn a stale result
  into success.
- Hardware tests remain bounded and report request RTT, both RX metrics, modem
  counters, and all errors without claiming Raspberry Pi, ROS, RTCM, range, or
  production EU868 proof.
