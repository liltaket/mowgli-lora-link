# How much computer does the RTK base station need?

Date: 2026-12-12

Status: desk research plus software measurements on one x86 workstation.
Nothing here was run on a Raspberry Pi, another SBC, an ESP32 running base
software, a GNSS receiver, a radio or a real Mowgli Connect relay.

Every value carries one of three labels:

- **[M]** measured in this study, on the machine and with the command stated;
- **[E]** estimated: a measured value scaled with the stated calibration, or
  arithmetic on measured values;
- **[A]** assumed or taken from a cited third party, not checked here.

## Answer

- **Minimum viable: Raspberry Pi Zero 2 W** (512 MB). The estimated CPU load
  is about a quarter of one core, but memory is tight: about 240–365 MB **[E]**
  of the 417 MB the OS can use, with Docker for Mowgli Connect. With today's
  full 14-type RTCM mix, 1 % of frames went stale under an emulated Zero 2 W
  CPU budget **[M]**; the planned MSM4 mix showed none. It has 2.4 GHz
  Wi-Fi only, no Ethernet, and one USB data port, so the GNSS receiver goes on
  the UART (or a powered hub is needed).
- **Recommended: Raspberry Pi 4 Model B, 1 GB** (2 GB for headroom). About
  5–10 % of one core **[E]**, about a third of the RAM, four USB host ports for
  receiver and modem, Gigabit Ethernet and dual-band Wi-Fi, 1.6 W idle
  **[A]**, and the same OS and tooling as the robot.
- **Not sufficient alone: ESP32-S3.** It can read, filter and forward RTCM and
  serve a small web page, but it cannot run Docker or cloudflared, so it cannot
  be reached through Mowgli Connect, and every existing Python service would
  have to be rewritten as firmware.
- **The robot's own Pi cannot be the base.** The base antenna must stay on a
  fixed, surveyed point; the robot's antenna moves with the robot.

The software load is small everywhere. Memory, I/O ports, power, SD-card wear
and availability decide the choice, not CPU.

## Requirements and workload

| Requirement | Workload | Size measured or assumed |
| --- | --- | --- |
| RTCM ingest | Receiver stream at 1 Hz, CRC24Q, split RTCM3 from NMEA/vendor output | 973 B/s (`msm4-4c`) to 2,139 B/s (live 14-type mix, docs/TEST_RESULTS.md) |
| Local fan-out | Raw RTCM3 frames on TCP 127.0.0.1:2101 to `mowgli-lora-base`, bounded queues | 1–3 local readers |
| LoRa scheduling | Unmodified `mowgli-lora-base`: parse, fragment, one USB command window, metrics | One modem, ≈ 1 frame per 30–60 ms of airtime |
| NTRIP caster (optional) | The same frames to a few internet clients | 0–3 clients, off by default |
| HTTP API + web UI | Static page, JSON status, polling every 2 s, command POSTs | 1–2 browsers |
| Mowgli Connect | Agent + cloudflared in one container, **Docker Compose required** | Docker Engine + containerd + one container |
| Future OSCORE | AES-CCM-16-128-128 per command packet | A few packets per minute |
| 24/7 | Watchdog, power loss, SD wear, read-only root | Hardening, not CPU |
| Ports | GNSS (USB or UART) + modem (USB) + network | 2 data links + Wi-Fi or Ethernet |

## Candidates

Prices are Raspberry Pi list prices after the October 2026 memory-driven
increase where known, otherwise last known street prices; they move, so check
before buying. GB6 = Geekbench 6 single-core.

| Board | CPU | RAM | GB6 SC | Idle / load power | USB data / network | Price (USD) |
| --- | --- | --- | ---: | --- | --- | ---: |
| XIAO ESP32-S3 (the modem) | 2× LX7 240 MHz | 512 KB SRAM + 8 MB PSRAM | n/a | ≈ 0.1–0.5 W **[A]** | Native USB to host; Wi-Fi 2.4 GHz | already owned |
| Second XIAO ESP32-S3 | same | same | n/a | same | UART to modem; Wi-Fi 2.4 GHz | ≈ 8 **[A]** |
| Pi Zero 2 W | 4× A53 1.0 GHz | 512 MB (417 usable) | ≈ 100 **[E]** | 0.7 / 3.0 W **[A]** | 1× micro-USB OTG; Wi-Fi 2.4 GHz only | 15 |
| Pi 3A+ | 4× A53 1.4 GHz | 512 MB | ≈ 140 **[E]** | ≈ 1.1–2.5 / 4 W **[A]** | 1× USB-A host; dual-band Wi-Fi | 25 |
| Pi 3B+ | 4× A53 1.4 GHz | 1 GB | ≈ 140 **[E]** | 3.1 / 5.6 W **[A]** | 4× USB-A; 300 Mb/s Ethernet over USB 2 | 35 |
| **Pi 4 B** | 4× A72 1.5–1.8 GHz | 1–8 GB | 289–340 **[A]** | **1.6 / 5.0 W [A]** | 2× USB 3 + 2× USB 2; GbE; dual-band Wi-Fi | **35 (1 GB)**, 67.50 (2 GB) |
| Pi 5 | 4× A76 2.4 GHz | 1–16 GB | 764–904 **[A]** | 2.8 / 9.7 W **[A]** | 2× USB 3 + 2× USB 2; GbE | 45 (1 GB), 77.50 (2 GB) |
| Radxa Zero 3W / 3E | 4× A55 1.6–1.8 GHz (RK3566) | 1–8 GB | 173–178 **[A]** | 0.9 / 2.6 W **[A]** | 1× USB 3 OTG + 1× USB 2 OTG; 3E has GbE | ≈ 20–45 **[A]** |
| Orange Pi Zero 3 | 4× A53 1.5 GHz (H618) | 1–4 GB | ≈ 155 **[A]** (same SoC: Orange Pi Zero 2W) | ≈ 1.1 / 2.4 W **[A]** (Zero 2W) | 1× USB-A host + USB-C OTG; GbE | ≈ 20–35 **[A]** |

The Pi Zero 2 W GB6 figure is derived, not measured by anyone: its only
public GB6 result in the Geekbench Browser (single-core 41) is memory-starved,
and Jeff Geerling's run did not finish because it ran out of memory. PHPBench, an interpreter-bound test like this
Python workload, gives Pi 4 / Pi Zero 2 W = 187,221 / 57,038 = 3.3, so GB6
≈ 289 / 3.3 ≈ 90–100. The PHPBench-to-GB6 ratio is 480–650 across the boards
that have both, which supports using GB6 for an interpreted workload.

## Methods

Host: Intel Core i7-10700K (8 cores, 16 threads, up to 5.1 GHz), 31 GB RAM,
Linux 7.0, Docker 29.1.3 with cgroup v2. Python 3.14.4 on the host and
Python 3.11.18 in the `python:3.11-slim` image (the Python of Debian 12 /
Raspberry Pi OS Bookworm). The Mowgli Connect agent image was
`ghcr.io/liltaket/mowgli-connect-agent@sha256:6053549802b0…` (amd64,
version `main-0e7824cf`), which embeds cloudflared 2026.10.4.

All scripts are in [`tools/base_bench/`](../../tools/base_bench/README.md).
The RTCM3 input is synthetic: valid framing, message numbers, CRC24Q and the
per-type sizes of the `tools/lora_usb/rf_budget.py` scenarios, sent once per
second as a burst like a receiver does. It is not a correction stream.

1. **`mowgli-lora-base` as shipped.** `lora_base_load.py` runs the service's
   own `_run_base` loop (TCP ingress thread, parser, fragmenter, real
   `ModemTransport` and the metrics HTTP server) against `emulated_modem.py`,
   which answers the USB protocol and completes each RADIO_SEND after its LoRa
   time on air. `/healthz` and `/metrics` are scraped every 2 s from another
   process. The source runs in another process too, so `getrusage` counts the
   service only. Not included: the real USB CDC driver and pyserial writes.
2. **Base app stand-in.** `app_proto.py` uses the building blocks the real app
   will use: the repository RTCM3 parser, the existing `TcpRtcmOutput` fan-out
   and a stdlib `ThreadingHTTPServer`. `load_driver.py` adds RTCM readers and
   HTTP pollers and samples the process from `/proc`. Section
   [Phase 2 re-measurement](#phase-2-re-measurement) repeats this against the
   real app.
3. **Mowgli Connect agent, generic profile.** `mc_agent/compose.bench.yaml`
   runs the real agent image in front of the stand-in app with a fake relay
   (`fake_relay.py`, implementing `/v1/robots/self` and minting Ed25519 grants)
   and a scripted browser (`mc_client.py`), on an `internal: true` Docker
   network with no route out. The browser redeems a grant at
   `/_connect/session`, then polls through the agent. The agent's cgroup v2
   `cpu.stat` and `memory.current` are sampled. No tunnel token is issued, so
   cloudflared does not run in this setup, and nothing is paired with the real
   relay.
4. **cloudflared.** Without network it exits after start-up, so only the
   start-up peak (`memory.peak` of its cgroup) could be measured.
5. **Docker overhead.** RSS and CPU of `dockerd`, `containerd` and
   `containerd-shim-runc-v2` from `/proc` on this host.
6. **Small-board approximation.** The `mowgli-lora-base` run inside
   `python:3.11-slim` with `docker run --cpus=Q --memory=128m`. The CFS quota
   covers all threads of the container together and adds up to
   `(1 − Q) × 100 ms` of scheduling delay per period, so it is harsher than a
   real board that has four slow cores.

### Calibration from x86 to Arm

| Board | GB6 SC | i7-10700K / board | CPU quota used for one board core |
| --- | ---: | ---: | ---: |
| i7-10700K | 1,684 (Geekbench Browser average) | 1 | 1.00 |
| Pi 5 | 764 (Raspberry Pi) – 904 (Geerling) | 1.9–2.2 | 0.45 |
| Pi 4 | 289 (Geerling) – 340 (Raspberry Pi) | 5.0–5.8 | 0.17 |
| RK3566 / H618 | 155–178 | 9.5–10.9 | — |
| Pi 3B+/3A+ | ≈ 140 **[E]** | ≈ 12 | — |
| Pi Zero 2 W | ≈ 100 **[E]** | ≈ 17 | 0.06 |

Every board figure below is a host measurement multiplied by the
"i7-10700K / board" factor. The factor is a single-core ratio, so it ignores
the extra cores and treats an in-order A53 as GB6 says. Labelled **[E]**.

## Results

### Measured on the x86 host

| Component | Load | CPU, % of one i7 core | Memory | Label |
| --- | --- | ---: | --- | --- |
| `mowgli-lora-base` | `msm4-4c`, 973 B/s, SF5/BW250 (band P plan), 120 s, Py 3.11 | 0.87 | 26.6 MB peak RSS | [M] |
| `mowgli-lora-base` | live mix, 2,114 B/s, SF5/BW500 (today), 120 s, Py 3.11 | 1.80 | 26.8 MB peak RSS | [M] |
| `mowgli-lora-base` | `msm4-4c`, 60 s, host Py 3.14 | 0.78 | 27.3 MB peak RSS | [M] |
| App stand-in | live mix in, 1 RTCM reader, 1 browser polling status + page every 2 s | 0.30 | 24.5 MB RSS | [M] |
| App stand-in | live mix in, 3 readers, 5 pollers at 2 req/s each (10 req/s) | 0.43 | 24.8 MB RSS | [M] |
| Connect agent | idle, claimed, 60 s | 0.00 | 6.0 MB cgroup (2.1 MB anon) | [M] |
| Connect agent | 1 browser, status + 11 KB page every 2 s | 0.05 | 9.7 MB cgroup peak | [M] |
| Connect agent | 5 browsers, 10 req/s | 0.74 | 15.1 MB cgroup peak | [M] |
| cloudflared | start-up until it gave up (no network) | — | 19.9 MB cgroup peak, incl. `sh` | [M] |
| cloudflared | connected tunnel, light traffic | — | 25–50 MB | [A] |
| `dockerd` | idle, 30 s (this host also runs unrelated containers) | 0.03 | 70 MB RSS (87 MB peak) | [M] |
| `containerd` | idle, 30 s | 0.07 | 49 MB RSS | [M] |
| `containerd-shim-runc-v2` | per running container | ≈ 0 | 10.7 MB RSS | [M] |

Mowgli Connect's own test report adds one hardware number: on the lab robot
(an arm64 Raspberry Pi running Debian 13) the `mowgli-connect` container used
about 1.5 % CPU while streaming the map remotely **[A]**.

The emulated airtime matched `rf_budget`: 35.6 % for `msm4-4c` at BW250 and
43.8 % for the live mix at BW500, without stale drops or USB timeouts
**[M]**. The live mix at BW250 (88 % airtime in `rf_budget`) produced stale
frame drops in every run; that is the radio limit already documented in
RF_COMPLIANCE_ASSESSMENT.md, not CPU.

### Small-board approximation (CPU quota)

`mowgli-lora-base` in `python:3.11-slim`, `--memory=128m`, 120 s per run.

| Quota | Stands for | Scenario | CPU, % of one i7 core | Peak RSS | Stale drops | USB timeouts | Label |
| ---: | --- | --- | ---: | --- | ---: | ---: | --- |
| none | x86 core | `msm4-4c`, BW250 | 0.87 | 26.6 MB | 0 of 498 | 0 | [M] |
| none | x86 core | live, BW500 | 1.80 | 26.8 MB | 0 of 1,666 | 0 | [M] |
| 0.45 | Pi 5 | `msm4-4c`, BW250 | 0.84 | 26.4 MB | 0 of 504 | 0 | [M] |
| 0.17 | Pi 4 | `msm4-4c`, BW250 | 0.85 | 26.6 MB | 0 of 498 | 0 | [M] |
| 0.06 | Pi Zero 2 W | `msm4-4c`, BW250 | 0.84 | 26.7 MB | 0 of 498 | 0 | [M] |
| 0.06 | Pi Zero 2 W | live, BW500 | 1.76 | 26.5 MB | **16 of 1,666** | 0 | [M] |
| 0.03 | half a Pi Zero 2 W | `msm4-4c`, BW250 | 0.85 | 26.6 MB | 0 of 504 | 0 | [M] |

Frame counts differ by one epoch between runs because the 120 s window can
catch an extra burst. With the planned `msm4-4c` stream the loop kept up, with
no stale frame or fragment, down to a thirty-second of one i7 core. With
today's 14-type live stream at a sixteenth of a core, 16 of 1,666 frames
(1 %) passed their 1 s lifetime before transmission. The quota throttles all
threads for up to 94 ms of every 100 ms period, which delays the burst of
fragments behind it; a real Pi Zero 2 W has four unthrottled cores. This is
the first thing to re-measure on a Zero 2 W, and a reason to prefer the Pi 4
if the base keeps sending the full live mix. None of this proves timing on a
real A53: cache sizes, memory latency and USB interrupts differ.

### Estimates per board

CPU: sum of `mowgli-lora-base` (msm4-4c), the real base-station app at 1 browser
(see [Phase 2 re-measurement](#phase-2-re-measurement)),
the agent at 1 browser, Docker idle, plus 0.1 % assumed for a connected
cloudflared, ≈ 1.5 % of one i7 core **[E]**. With today's live mix at BW500
the sum is ≈ 2.5 %.

| Board | Factor | CPU, % of one core (msm4-4c) | Same, live mix | Label |
| --- | ---: | ---: | ---: | --- |
| Pi 5 | 2.2 | ≈ 3 % | ≈ 5 % | [E] |
| Pi 4 | 5.8 | ≈ 9 % | ≈ 14 % | [E] |
| Pi 3B+/3A+ | 12 | ≈ 18 % | ≈ 29 % | [E] |
| RK3566 / H618 boards | 11 | ≈ 17 % | ≈ 27 % | [E] |
| Pi Zero 2 W | 17 | ≈ 26 % | ≈ 42 % | [E] |

Every candidate has at least three idle cores beyond that.

Memory, resident set of the full stack (MB):

| Item | Source | Low | High |
| --- | --- | ---: | ---: |
| Raspberry Pi OS Lite after boot | Geerling, Pi Zero 2 W, Bookworm | 86 [A] | 100 [A] |
| `mowgli-lora-base` | above | 27 [M] | 30 [E] |
| Base-station app | real app, Phase 2 re-measurement | 32 [M] | 40 [E] |
| `dockerd` + `containerd` | this host; a fresh daemon on a Pi is smaller | 60 [A] | 119 [M] |
| shim + agent | above | 17 [M] | 26 [M] |
| cloudflared | above | 20 [M] | 50 [A] |
| **Total** | | **≈ 242** | **≈ 365** |

The Pi Zero 2 W leaves 417 MB to Linux, so between about 50 and 175 MB stay
free **[E]**. That is enough for steady state, but `docker compose pull`
(Mowgli Connect updates itself nightly by default) and package upgrades need
extra memory; enable zram swap and keep the base app small. A 1 GB board has
no such constraint.

### ESP32-S3, from first principles

The modem image today uses 22,520 B RAM (6.9 %) and 295,445 B flash (8.8 %)
**[M, docs/TEST_RESULTS.md]**.

| Requirement | ESP32-S3 alone | Basis |
| --- | --- | --- |
| RTCM ingest + CRC24Q at ≤ 2.2 kB/s | Yes, < 1 % of a 240 MHz core | ≈ 20 cycles per byte for a table CRC **[E]** |
| Split RTCM3/NMEA, filter types | Yes | small state machine |
| GNSS link | UART at 115,200–460,800 Bd; needs two free pins beside the SX1262 wiring | not checked on the B2B assembly **[A]** |
| LoRa scheduling | Yes, but it moves application logic into the firmware, which is today an opaque modem by design (docs/ROADMAP.md) | design boundary |
| Wi-Fi + HTTP + small web UI | Yes with ESP-IDF httpd; ≈ 60–120 KB internal RAM and ≈ 0.8–1 MB flash more **[A]** | ESP-IDF typical footprints |
| NTRIP caster or server | Small caster yes; TLS to an outside caster is possible with mbedTLS | — |
| OSCORE (AES-CCM) | Yes; hardware AES | — |
| **Mowgli Connect** | **No.** The agent is a Go binary with cloudflared in a linux/amd64/arm64 container and refuses to start outside Docker Compose. There is no Mowgli Connect client for microcontrollers. | MC README, agent `entrypoint.sh` |
| Reuse of `mowgli-lora-base`, metrics, tests | No: all host services would be rewritten in C++ | — |
| 24/7 | Strong: no SD card, hardware watchdog, boots in < 1 s | — |

A second, dedicated ESP32-S3 changes only the radio-timing coupling; the
Mowgli Connect and rewrite problems stay. An ESP32-only base is still a
sensible fallback for a "radio-only" base (receiver UART → ESP32 → LoRa, no
UI, no internet) if a Linux board is not wanted; that needs RTCM scheduling in
firmware, which another workstream would have to own.

### Running the base on the robot's Pi

Not viable. An RTK base sends its observations relative to a fixed, known
antenna position (RTCM 1005/1006). Mounted on the robot, the antenna moves, so
every 1005 position would be wrong and the rover would compute a position
relative to a moving point (that is moving-baseline RTK, which gives heading,
not absolute position). The robot's receiver is also the rover; it cannot be
both. The robot Pi could host a web UI for the base, but the base box still
needs a computer that owns the receiver, the modem and the internet uplink. A
radio-only ESP32 base plus UI on the robot is the only way to drop the base
computer, with the trade-offs in the previous section.

## Mowgli Connect: what the generic profile allows

Read from the agent source at `agent/internal/gateway/` and
`agent/cmd/connect-agent/main.go`, and checked with the real image in the
local benchmark above **[M]**:

- **Paths and methods:** owner sessions may use any method on any path except
  the reserved `/_connect/` prefix. Viewers get `GET`/`HEAD` only and no
  WebSockets (`GenericPolicy`). There is no container guard or topic throttle
  in this profile.
- **Every request needs the agent's session** (`__Host-mc_session`, HttpOnly,
  Secure, SameSite=Lax, 12 h), which the agent strips before proxying.
  Unauthenticated HTML navigations get a 302 to the relay; other requests
  401 `{"error":"unauthenticated"}` **[M: 401]**.
- **Unsafe methods and WebSocket upgrades need `Origin: https://<robot
  hostname>`** (or a null/absent Origin with `Sec-Fetch-Site: same-origin`
  for plain HTTP). A same-origin `fetch()` POST satisfies this.
- **Host and Origin are preserved** to the upstream, with fresh
  `X-Forwarded-For/Proto/Host`. The app therefore sees the tunnel hostname,
  not `localhost`.
- **Paths must be canonical** (no `//`, `..`, `%2F`); otherwise 400.
- **Bodies:** `MC_MAX_BODY_MB`, default 64 MB.
- **Cookies:** app cookies are rewritten host-only; the app cannot set the
  agent's cookie name.
- **Responses:** the agent adds `private` to `Cache-Control`, HSTS,
  `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: same-origin` when
  absent **[M]**, and gzips text responses ≥ 1 KB.
- **HTML:** with `MC_WS_COMPRESSION=true` (default) the agent injects
  `<script src="/_connect/ws.js">` right after `<head>`; an app
  Content-Security-Policy must allow same-origin scripts.
- **Streaming:** SSE is flushed every 50 ms and never gzipped, and WebSockets
  are proxied. But Cloudflare Quick Tunnels (the free mode) do not support
  SSE. A UI that must work in both tunnel modes should poll.
- **Upstream reachability:** in the container the agent's egress lock lets it
  reach exactly the IPv4 address and port of `MC_UPSTREAM`, nothing else on
  private networks. The default upstream is `host.docker.internal`, the Docker
  host gateway, so an app on the host must listen on that gateway address
  (not only 127.0.0.1) for the agent to reach it. (The base station's
  `host/connect` file gives the agent its own network and fixed address
  instead, so the app can trust exactly one peer; see BASE_STATION.md.)

## Recommendation

1. **Buy a Raspberry Pi 4 Model B (1 GB, or 2 GB for headroom)**, a
   high-endurance microSD card (or a USB SSD), and the official 15 W supply.
   Plug the GNSS receiver and the XIAO modem straight into two USB ports;
   use Ethernet if it reaches the base, otherwise 5 GHz Wi-Fi.
2. **A Pi Zero 2 W works** if size or power matters more than headroom: GNSS
   on the UART (`dtoverlay=disable-bt`), modem on the OTG port, 2.4 GHz Wi-Fi,
   zram swap, and no other services.
3. **Skip** the Pi 5 (power and price buy nothing here), the Pi 3A+ (same RAM
   problem as the Zero 2 W with higher idle power), and boards without
   mainline-quality OS support unless already owned. Radxa Zero 3E and Orange
   Pi Zero 3 are technically fine with ≥ 1 GB, but their OS images and
   read-only-root tooling are less mature than Raspberry Pi OS.
4. Run the base app and `mowgli-lora-base` under systemd, and only the
   Mowgli Connect agent in Docker.

## Risks

- **SD-card wear and power loss.** 24/7 journald, Docker layers and swap wear
  microSD cards. Use a read-only root with overlayfs (raspi-config → Overlay
  File System), volatile journald, no swap file (zram instead) and a
  high-endurance card or USB SSD. Docker's data directory must stay writable;
  put it on a separate small partition or accept that overlay mode is off.
- **Memory on 512 MB boards** during image pulls and upgrades (above).
- **Wi-Fi at the antenna site.** The base sits where the sky is open, often
  far from the router; 2.4 GHz-only boards have fewer options.
- **USB power.** Receiver plus modem draw from the board's USB budget (Pi 4:
  1.2 A shared). Expected total well under that **[A]**.
- **Prices and availability.** Memory prices rose sharply in 2026; the Pi Zero
  2 W has had long lead times.
- **Python on A53.** The calibration treats the interpreter like GB6. If it
  is worse, the Zero 2 W still has three idle cores.

## Re-measure on real hardware

1. `lora_base_load.py` and the real app on the chosen board, with the real
   modem instead of the emulator, for at least an hour; record CPU, RSS and
   stale drops.
2. Memory of the whole stack after a day (`free -m`, `systemd-cgtop`), and
   during `docker compose pull`.
3. A connected cloudflared and the agent through a real tunnel (RSS, CPU).
4. Power at the wall with receiver and modem attached, idle and transmitting.
5. Boot to first RTCM on 2101 and to first LoRa transmission.
6. Power-cut tests with the read-only root.

## Phase 2 re-measurement

`mowgli-base-station` (host/mowgli_base) under the same load as the
stand-in: live RTCM mix with NMEA from `rtcm_source.py` over TCP, the fake LoRa
API polled every 2 s, 60 s windows, Python 3.14 on the x86 host **[M]**:

| Load | CPU, % of one i7 core | RSS | HTTP | RTCM per reader |
| --- | ---: | --- | --- | --- |
| 1 reader on 2101, 1 browser polling status + page every 2 s | 0.40 | 32.1 MB | 60 requests, 0 errors | 2,168 B/s |
| 3 readers, 5 browsers at 2 req/s each | 0.81 | 32.4 MB | 1,218 requests, 0 errors | 2,168 B/s |

The real app costs about a third more CPU and 8 MB more memory than the
stand-in: it parses NMEA and keeps per-type statistics, and the page and
script are larger. The estimates above use these numbers. The Mowgli Connect
bench was not repeated with the real app; the agent's cost depends on request
rate and size, which are similar.

```bash
python3 -m tools.base_bench.fake_lora_api --port 19608 &
python3 -m tools.base_bench.rtcm_source --scenario live --nmea --tcp-listen 127.0.0.1:12102 &
mowgli-base-station run --config measure.yaml &   # tcp source 12102, output 12101, http 18581
python3 -m tools.base_bench.load_driver --pid $! --tcp-port 12101 --http-port 18581 \
  --path /api/v1/status --path / --tcp-readers 1 --http-pollers 1 --poll-interval 2 --duration 60
```

## Re-run

```bash
python3 -m tools.base_bench.lora_base_load --scenario msm4-4c --bandwidth-hz 250000 --duration 120
python3 -m tools.base_bench.lora_base_load --scenario live --bandwidth-hz 500000 --duration 120
docker run --rm --cpus=0.06 --memory=128m -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD":/src:ro -w /src python:3.11-slim \
  python -m tools.base_bench.lora_base_load --scenario msm4-4c --duration 120
```

The app, Docker and Mowgli Connect runs are listed in
[`tools/base_bench/README.md`](../../tools/base_bench/README.md).

## Sources

- Geekbench Browser, Intel Core i7-10700K (GB6 single-core 1,684):
  <https://browser.geekbench.com/processors/intel-core-i7-10700k>
- Raspberry Pi, "Benchmarking Raspberry Pi 5" (GB6 764/774 Pi 5, 340 Pi 4):
  <https://www.raspberrypi.com/news/benchmarking-raspberry-pi-5/>
- Jeff Geerling, SBC review database (GB6, PHPBench, idle/stress power):
  <https://sbc-reviews.jeffgeerling.com/>; Pi 4
  <https://github.com/geerlingguy/sbc-reviews/issues/4>; Pi Zero 2 W
  <https://github.com/geerlingguy/sbc-reviews/issues/43>
- Radxa Zero 3W GB6 and power: <https://sbc.compare/radxa-zero-3w>
- Raspberry Pi, "Price increases for 2GB Raspberry Pi 4 and Raspberry Pi 5"
  (October 2026): <https://www.raspberrypi.com/news/price-increases-for-2gb-raspberry-pi-4-and-raspberry-pi-5/>
- Mowgli Connect: README, docs/architecture.md, docs/protocol.md,
  docs/install.md, docs/test-report.md and agent source in the Mowgli Connect
  repository (liltaket/mowgli-connect)
