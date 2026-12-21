# Mowgli Application Protocol v1

Status: prototype host-layer contract. It is carried as the opaque payload of
the [USB/radio modem protocol](USB_MODEM_PROTOCOL.md). The ESP32 firmware does
not interpret these messages.

The frame itself has no authentication, encryption, or replay protection.
Only `SECURE_REQUEST` and `SECURE_RESPONSE` bodies are protected, with OSCORE
(RFC 8613); they are the only messages that can lead to robot behaviour, and
only when authenticated commands are explicitly enabled. Telemetry and
freshness challenges are unauthenticated. `STOP_REQUEST` (`0x10`) remains a
mock request used to test ordering and idempotency; it is not connected to a
robot. No command here is a safety-rated emergency stop.

## Frame

All multibyte values are big-endian. Signed values use two's complement.

| Offset | Field | Size |
| ---: | --- | ---: |
| 0 | magic, ASCII `MA` | 2 |
| 2 | version, `1` | 1 |
| 3 | message type | 1 |
| 4 | flags, zero | 1 |
| 5 | reserved, zero | 1 |
| 6 | sender session, nonzero | 4 |
| 10 | message ID, nonzero and increasing | 4 |
| 14 | source age in milliseconds | 2 |
| 16 | body length | 2 |
| 18 | body, 0-180 bytes | variable |
| 18 + length | CRC16-CCITT-FALSE | 2 |

Maximum encoded application frame size is 200 bytes. CRC16 uses polynomial
`0x1021`, initial value `0xffff`, no reflection, and XOR-out zero. The CRC
covers every preceding application-frame byte.

The sender chooses a random nonzero session when its host process starts and
changes session before message-ID wrap. Sessions are correlation/restart
markers, not identities or authentication.

## Message types

| ID | Name | Body |
| ---: | --- | --- |
| `0x01` | `HELLO` | `role:u8, capabilities:u16` |
| `0x10` | `STOP_REQUEST` | `target_session:u32, command:u8, reason:u8` |
| `0x11` | `COMMAND_ACK` | `request_session:u32, request_id:u32, result:u8, state:u8` |
| `0x20` | `TELEMETRY` | fixed 24-byte schema below |
| `0x21` | `TELEMETRY_V2` | 20-52 bytes, [telemetry v2](#telemetry-v2-body) |
| `0x30` | `RTCM_FRAGMENT` | `rtcm_type:u16, total_length:u16, index:u8, count:u8, data[]` |
| `0x40` | `CHALLENGE` | 15 bytes, [freshness challenge](#freshness-challenge) |
| `0x50` | `SECURE_REQUEST` | OSCORE-protected CoAP request, [commands](#authenticated-commands) |
| `0x51` | `SECURE_RESPONSE` | OSCORE-protected CoAP response bound to one request |

HELLO roles are `BASE=1` and `ROBOT=2`. The only command currently defined is
`STOP_REQUEST=1`.

ACK result values are:

| Value | Meaning |
| ---: | --- |
| 0 | applied |
| 1 | already stopped |
| 2 | expired |
| 3 | wrong target session |
| 4 | unsupported command |
| 5 | ID conflict |
| 6 | stale ID |

Mock state values are `UNKNOWN=0`, `RUNNING=1`, and `STOPPED=2`.

## STOP idempotency

The receiver keys a request by `(sender_session, message_id)` and also retains
the exact command body:

- The first current, correctly targeted STOP changes mock state once.
- An identical retry returns the cached ACK result without applying twice.
- The same key with a different body returns `ID_CONFLICT`.
- IDs below the retained high-water mark return `STALE_ID`, including an old
  ID whose cache entry has been evicted.
- `target_session` must match the current mock robot host session, preventing
  an old command from applying after that process restarts.
- STOP expires after 2,000 ms of source age.
- The prototype retains 64 recent results per process.

A future real host may retry at 250 and 500 ms with the same application ID
but a new USB request sequence. A local modem TX result is never a peer ACK.
There is deliberately no radio command that re-arms or restarts a mower.

## Telemetry body

```text
uptime_ms:u32
latitude_e7:i32
longitude_e7:i32
speed_mm_s:u16
battery_mv:u16
last_rtcm_transport_age_ms:u16
status_flags:u16
fix_type:u8
satellites:u8
reserved:u16 = 0
```

Status bit 0 means mock stopped and bit 1 means fresh RTCM is available. Fix
values are `0 unknown`, `1 standalone`, `2 differential`, `3 RTK float`, and
`4 RTK fixed`. Unknown signed coordinates use `INT32_MIN`; unknown unsigned
measurements use `0xffff`.

The nominal test rate is 2 Hz with a latest-only queue. An unsent older sample
is replaced rather than accumulated. `source_age_ms` lets the eventual Pi
receiver apply an explicit staleness policy before publishing the sample.

## Telemetry v2 body

Robot to base, unauthenticated, for display only. `source_age_ms` in the
frame header is the age of the newest local sample when it was queued.

| Offset | Field | Unknown value |
| ---: | --- | --- |
| 0 | `battery_mv:u16` | `0xffff` |
| 2 | `battery_percent:u8`, 0-100 | `0xff` |
| 3 | `latitude_e7:i32`, ±900,000,000 | `INT32_MIN` |
| 7 | `longitude_e7:i32`, ±1,800,000,000 | `INT32_MIN` |
| 11 | `speed_mm_s:i16` | `INT16_MIN` |
| 13 | `fix_type:u8` | `0xff` |
| 14 | `satellites:u8` | `0xff` |
| 15 | `rtcm_age_ms:u16` (receiver correction age) | `0xffff` |
| 17 | `high_level_state:u8` | `0xff` |
| 18 | `emergency:u8`, 0 or 1 | `0xff` |
| 19 | `state_name_length:u8`, 0-32 | 0 |
| 20 | `state_name`, ASCII `A-Z`, `0-9`, `_` | empty |

Fix types follow MowgliNext `GnssStatus`: 0 no fix, 1 GPS fix, 2 RTK float,
3 RTK fixed, 4 dead reckoning, 5 2D, 6 3D, 7 DGPS. High-level states follow
`HighLevelStatus`: 0 NULL, 1 IDLE, 2 AUTONOMOUS, 3 RECORDING, 4 MANUAL_MOWING.
The default rate is 0.5 Hz (`telemetry.interval_s: 2.0`, range 0.5-60 s) and
the queue is latest-only. The v1 `TELEMETRY` type is unchanged.

## Freshness challenge

Robot to base, unauthenticated hint:

```text
target:u32          nonzero random robot process target, new on every start
value[8]            random challenge
valid_for_ms:u16    remaining lifetime when queued
flags:u8            bit 0 commands ready, bit 1 executor connected
```

The robot broadcasts a challenge every 3 s, each time with a new value, only
while authenticated commands are enabled and its OSCORE context is usable. It
accepts any transmitted value for at most 20 s after creation. A value is never
repeated: expiry counts from its transmission, so a base that heard only a
repeat would have its commands expire early. A challenge proves nothing by
itself: the base copies `value` into the OSCORE-protected Echo option and
`target` into the protected command, and the robot accepts a command only if
both match its own state.

## Authenticated commands

`SECURE_REQUEST` and `SECURE_RESPONSE` bodies are complete CoAP messages in
the RFC 7252 UDP encoding (type NON, 2-byte token), protected with OSCORE
using aiocoap's OSCORE implementation (AES-CCM-16-128-128, HKDF-SHA-256,
1-byte sender IDs base `01` and robot `02`). The request is an inner `POST`
with the RFC 9175 Echo option set to the robot challenge; the response is an
inner `2.04 Changed` protected with the request's nonce, so it verifies only
against that exact request. OSCORE sender sequence numbers are the replay
counters; they are independent of the logical command ID and of the
application message ID.

Command plaintext, 18 bytes:

```text
version:u8 = 1
command_id[8]       random, nonzero, chosen by the base, same on every retry
command:u8          1 stop, 2 home, 3 start
target:u32          robot target copied from the challenge
issued_ms:u16       ms between the base first seeing the challenge and issuing
expiry_ms:u16       1-5000
```

ACK plaintext, 10 bytes: `version:u8 = 1, command_id[8], result:u8`.

| Result | Name | Meaning |
| ---: | --- | --- |
| 0 | `applied` | executor confirmed the high-level service call |
| 1 | `rejected_not_allowed` | command not in the robot allowlist, or ID reused with a different body |
| 2 | `expired` | past `first_tx + issued_ms + expiry_ms` |
| 3 | `stale` | challenge unknown, not yet transmitted, or older than 20 s |
| 4 | `wrong_target` | target does not match the current robot process |
| 5 | `failed_service_call` | executor unavailable, timed out, or the call failed; outcome not confirmed |
| 6 | `busy` | another command is still executing |

The command codes are logical. Only the robot's executor maps them, to
MowgliNext `HighLevelControl` values 8 (stop), 2 (home) and 1 (start).

Robot processing order, all before any side effect:

1. OSCORE verification: tag, key, replay window. After unclean loss of the
   replay window, a request is accepted only if its Echo equals a live
   challenge. Failures are dropped silently and counted.
2. Strict plaintext decoding.
3. The peer sequence number is persisted as a high-water mark; a number at or
   below it is dropped as counter rollback.
4. A known `command_id` with an identical body returns the cached result (or
   the result once execution finishes); it is never executed twice.
5. Target, live and transmitted challenge, `issued_ms` within the challenge
   lifetime, deadline, allowlist, busy, executor availability.

Expiry is anchored to the robot's own clock: `deadline = first_tx_at +
(issued_ms + expiry_ms) / 1000`, where `first_tx_at` is when the robot first
handed the challenge to its modem. Because the base measures `issued_ms` from
its first reception, network delay makes the deadline earlier, never later.

The base sends one command at a time with at most three attempts, at 0, 300
and 700 ms after the first at SF5/BW250. The times scale with the robot's quiet
time below on slower profiles (0, 562 and 1,311 ms at SF9/BW812). Each attempt uses a new USB request sequence, a
new application message ID, a new CoAP token and a new OSCORE sequence
number, with the same plaintext. A command issued while another is still
waiting to be transmitted replaces it (`failed`, result `superseded`).

Measured sizes with aiocoap 0.4.17 (2-byte token, 8-byte Echo):

| Message | OSCORE body | Application frame | Radio packet | SF5/BW250 airtime |
| --- | ---: | ---: | ---: | ---: |
| request, sequence number < 256 | 57 B | 77 B | 95 B | 28.3 ms |
| request, largest sequence number | 61 B | 81 B | 99 B | 29.6 ms |
| response (no own partial IV) | 36 B | 56 B | 74 B | 23.2 ms |
| challenge | - | 35 B | 53 B | 17.4 ms |
| telemetry v2, 10-character state | - | 50 B | 68 B | 21.3 ms |

All are far below the 180-byte body limit, so commands are never fragmented.

## Golden vectors

```text
TELEMETRY_V2 body (25.12 V, 87 %, 59.329321, 18.068581, 0.35 m/s, RTK fixed,
24 satellites, 900 ms, AUTONOMOUS, no emergency):
  622057235cef9a0ac50bf2015e0318038402000a4155544f4e4f4d4f5553
TELEMETRY_V2 body, all unknown:
  ffffff80000000800000008000ffffffffffff00
TELEMETRY_V2 frame (session 0x01020304, message 7, source age 120 ms):
  4d410121000001020304000000070078001e
  622057235cef9a0ac50bf2015e0318038402000a4155544f4e4f4d4f5553b900
CHALLENGE body (target 0x1a2b3c4d, value 0011223344556677, 20 s, flags 3):
  1a2b3c4d00112233445566774e2003
Command plaintext (id 0102030405060708, stop, target 0x1a2b3c4d, 1250 ms,
4000 ms):
  010102030405060708011a2b3c4d04e20fa0
ACK plaintext (id 0102030405060708, applied):
  01010203040506070800
```

Protected bodies depend on fresh keys and are not fixed vectors. The OSCORE
implementation is checked against RFC 8613 Appendix C.4 in
`host/tests/test_secure.py`.

## RTCM3 fragmentation and freshness

Each fragment contains 6 bytes of metadata and up to 174 bytes of the complete
RTCM3 frame, including its `D3` header and CRC24Q. Frames are limited to 1,029
bytes and therefore at most six fragments.

- The key is `(sender_session, message_id)`.
- Every non-final fragment is exactly 174 data bytes.
- All metadata must agree and the final assembled length must be exact.
- Identical duplicate fragments are ignored; a conflicting duplicate
  invalidates the assembly.
- At most eight assemblies are held.
- The hard deadline is 600 ms from the first fragment and duplicates never
  extend it.
- A fragment with source age of 1,000 ms or more is stale.
- Reassembled data must pass RTCM3 reserved-bit, length, CRC24Q, and message
  type validation before delivery.
- There is no RTCM fragment ACK or retry. Fresh correction data takes
  precedence over an old incomplete frame.

CRC24Q uses initial value zero, polynomial `0x1864CFB`, no reflection, and no
XOR-out. It covers the RTCM header and payload; its three bytes are big-endian.

## Synthetic 1 Hz transport profile

The test generator creates deterministic RTCM3 frames with correct transport
framing, message number, length, and CRC24Q. Their GNSS observation fields are
not semantically valid corrections and must never be sent to a receiver.

Every synthetic epoch contains:

| Type | Intended constellation/bands | Frame size |
| ---: | --- | ---: |
| 1077 | GPS MSM7, three-band load surrogate | 446 B |
| 1087 | GLONASS MSM7, two-band load surrogate | 226 B |
| 1097 | Galileo MSM7, three-band load surrogate | 446 B |
| 1127 | BeiDou MSM7, three-band load surrogate | 586 B |

Types 1005 (25 B) and 1230 (18 B) are added every tenth epoch. The nominal
load is 1,704 bytes per observation epoch and 1,708.3 bytes/s on average with
the static messages. This is a repeatable transport load, not proof that an
actual triple-band base emits the same distribution.

## Scheduling and RF boundary

The base chooses one packet at a time: a due command attempt goes ahead of the
next RTCM fragment, but never preempts a fragment that is already in flight.
RTCM is otherwise unchanged. After the last fragment of a burst, and after each
robot packet, commands wait long enough for the robot to transmit one packet
(80 ms at SF5/BW250, 130 ms at SF9/BW812); RTCM never waits.

The robot transmits only in an uplink window, because the link is
half-duplex and the base is busy with RTCM for part of every epoch. The
window opens when a received RTCM frame completes an MSM message whose
multiple-message bit (DF393) is 0, which marks the last MSM of an epoch, or
after a quiet time without any base packet. The quiet time exceeds the longest
packet of the modem's profile: 120 ms at SF5/BW250, 156 ms at SF6/BW250, 174 ms
at SF5/BW125 and 225 ms at SF9/BW812. Once it has seen four complete epochs, the
robot also predicts the next burst and starts no packet that would run into it,
except directly after a burst. Within the window the order is:

1. authenticated ACK;
2. due challenge;
3. latest telemetry.

`python -m host.mowgli_lora.uplink_sim` measures the effect in a deterministic
model (SF5/BW250, one hour, telemetry every 2 s, challenge every 3 s, one ACK
every 20 s, base gaps 2-20 ms, any overlap loses both packets). With the RF
assessment's MSM4 profile (`msm4-4c`, 35.9% base airtime) and seed 1:

| Run | Base fragments missed | RTCM frames lost | Robot packets lost | Robot wait mean / max |
| --- | ---: | ---: | ---: | ---: |
| no window | 1,321 / 25,920 (5.1%) | 1,267 / 15,120 | 1,201 / 3,180 | 0.1 / 24 ms |
| window | 0 / 25,920 | 0 / 15,120 | 0 / 3,180 | 113 / 540 ms |
| no window, static messages after MSM | 1,322 | 1,268 | 1,201 | 0.1 / 24 ms |
| window, static messages after MSM | 115 | 115 | 113 | 112 / 535 ms |

Seeds 2 and 3 give 1,394 and 2,069 missed fragments without the window and
none with it. With the synthetic MSM7 load (62% airtime) the figures are 2,582
and 0 of 43,920. On profile 5 with its two-constellation corrections
(`--modem-profile 5 --profile msm4-2c-2f`) they are 1,310 and 1 of 7,920.
Static messages (1005, 1230) sent after the last MSM arrive inside the window.
Link loss hides burst ends and weakens the prediction: with 10% (`--loss 0.1`)
the robot's own transmissions cost 305 fragments on profile 2 and 256 on
profile 5. This is a timing model, not a radio measurement.

At SF5/BW500/CR4/5 with a 12-symbol preamble (the retired bench profile), the
nominal RTCM plus 2 Hz telemetry profile consumes roughly 33% of RF airtime
before interference, retries, or distributed-host contention; at the current
SF5/BW250 band-P profile the same traffic needs roughly 66%. The retired
profile is not approved for continuous EU868 use.
Long full-rate tests therefore run in the simulator; physical full-rate tests
are duration-limited, and longer physical tests use a reduced-duty profile.
