# RTK base station

`mowgli-base-station` turns a Linux board with a GNSS receiver into the RTK base
for the LoRa link. It reads the receiver, passes its RTCM3 frames unchanged to
`mowgli-lora-base`, and serves a status page and a small API.

**Status: software only.** It has been tested with unit tests, a fake receiver
(TCP and pseudo-terminal), a fake LoRa service API, and the Mowgli Connect
agent container against a fake relay. Nothing here has run on a Raspberry Pi,
a real GNSS receiver, a radio, or the real Mowgli Connect relay. The receiver
configuration commands come from vendor documentation and have not been sent
to a receiver.

For why a Raspberry Pi 4 is recommended and a Pi Zero 2 W is the minimum, see
[Base-station computer sizing](research/BASE_STATION_COMPUTE.md).

## How the pieces fit

```text
GNSS antenna (fixed, surveyed)
  └─ GNSS receiver (UM98x or ZED-F9P)  ── USB or UART ──┐
                                                        │ reads only
                                               mowgli-base-station
                                                │   │        │
                    RTCM3 on TCP 127.0.0.1:2101 ┘   │        └ HTTP: status page and API
                                                │   │            127.0.0.1:8086 (local)
                                   mowgli-lora-base │            LAN :8087 (opt-in, password)
                                    │   HTTP 127.0.0.1:9608      172.31.254.1:4006 (Mowgli Connect)
                    USB             │   (status, robot commands)
                         XIAO ESP32-S3 LoRa modem  ))) 869 MHz )))  robot
```

- The receiver port belongs to `mowgli-base-station`. It opens a serial port
  exclusively and never writes to it, so it never changes the receiver's
  configuration on its own.
- `mowgli-lora-base` reads `127.0.0.1:2101` as before (`rtcm.input` in
  `host/config/base.example.yaml` already points there). Nothing changes in
  the RTCM fragment and scheduling path.
- The status page asks the LoRa service on port 9608 for modem, link and robot
  data, and forwards robot commands to it. Endpoints the LoRa service does not
  offer yet show as "not available".

## Hardware

| Part | Recommended | Notes |
| --- | --- | --- |
| Computer | Raspberry Pi 4 Model B, 1 or 2 GB | Pi Zero 2 W works with less headroom; see the sizing note. |
| Storage | High-endurance microSD (or a USB SSD) | Use the read-only root below. |
| Power | Official 5.1 V 3 A USB-C supply | A Pi 4 with receiver and modem stays well below 15 W; not measured. |
| GNSS receiver | Multi-band RTK receiver with base mode: Unicore UM980/UM982, or u-blox ZED-F9P | Needs RTCM3 MSM4 output and a survey-in or fixed-position mode. |
| GNSS antenna | Multi-band survey or helical antenna | Fixed mount, open sky; see below. |
| LoRa modem | XIAO ESP32-S3 with the Wio-SX1262 board | See [Hardware and pinout](HARDWARE.md). |

### Wiring

**Pi 4 or Pi 3B+:** plug the receiver and the modem into two USB ports. Find
their stable names with `ls -l /dev/serial/by-id/` and use those paths.

**Pi Zero 2 W:** it has one USB data port. Put the modem on it (USB OTG
adapter) and the receiver on the UART, both at 3.3 V logic:

| Pi Zero 2 W pin | Receiver |
| --- | --- |
| 8 (GPIO14, TXD) | RX |
| 10 (GPIO15, RXD) | TX |
| 6 (GND) | GND |

Then in `/boot/firmware/config.txt` add `dtoverlay=disable-bt` (gives the full
PL011 UART to the GPIO pins), disable the serial login console with
`raspi-config` (Interface options, Serial port: login shell no, hardware yes),
reboot, and use `/dev/serial0` as the device. Power the receiver from the Pi's
3.3 V or 5 V pin only if its datasheet allows; otherwise give it its own
supply with a shared ground.

### Antenna

The base antenna must not move: rovers compute their position relative to
the coordinate the base broadcasts (RTCM 1005). Mount it rigidly with a clear
view of the sky above about 10–15° elevation, away from walls, metal roofs
and trees that reflect signals, and use a ground plane if the antenna needs
one. A survey-in only averages the receiver's own standalone position (metre
level); for repeatable absolute coordinates, enter a known position instead
(see below). Antenna placement and LoRa range are covered in
[Antenna and range](ANTENNA_AND_RANGE.md).

## Install

The target is a **Raspberry Pi 4** with Raspberry Pi OS Lite 64-bit
(Bookworm, Python 3.11, or Trixie, Python 3.13). From a checkout of this
repository, as your normal user:

```bash
sudo apt-get install --yes git
git clone https://github.com/liltaket/mowgli-lora-link.git && cd mowgli-lora-link
sudo python3 host/pi/install_base_station.py --no-start --journald-volatile --hardware-watchdog
/opt/mowgli-lora-link/.venv/bin/mowgli-base-station detect
```

`detect` lists the serial ports with their stable `/dev/serial/by-id/` names,
listens on each likely receiver port for RTCM3, NMEA and UBX, and prints the
configuration lines to use. It never writes to a port and never opens the
modem (opening an ESP32 port can reset it). A port held by the running
service shows as busy. Then install again with the devices, which creates
the configuration and starts both services:

```bash
sudo python3 host/pi/install_base_station.py \
  --receiver um98x --gnss-device /dev/serial/by-id/usb-...-if00 \
  --modem-device /dev/serial/by-id/usb-Espressif_...-if00
```

What the installer does:

- installs `python3-venv` and creates the `mowgli` system user;
- builds the package as your user (not root) into
  `/opt/mowgli-lora-link/releases/<time>`, makes it root-owned, and switches
  `/opt/mowgli-lora-link/.venv` to it with an atomic symlink swap. A running
  service keeps working during the build, and the previous release stays for
  rollback. The `secure` extras (OSCORE robot commands) are included unless
  `--no-secure` is given; every dependency has a prebuilt arm64 wheel for
  Python 3.11 and 3.13, so nothing is compiled on the Pi;
- writes `/etc/mowgli-lora/base-station.yaml` and `base.yaml` from the
  examples only if they do not exist. An existing configuration is never
  changed: edit it yourself;
- installs the two systemd units and, with the flags, a RAM-only journal
  (`--journald-volatile`) and the hardware watchdog (`--hardware-watchdog`);
- with `--pi-uart`, frees the GPIO UART for a receiver on pins 8/10:
  `enable_uart=1` and `dtoverlay=disable-bt` in `config.txt`, the serial login
  console removed from `cmdline.txt` (both backed up as `*.mowgli-bak`), and
  `hciuart` disabled. Reboot afterwards;
- validates both configuration files and starts the services only when no
  placeholder device is left.

`--dry-run` prints the actions without changing anything. `--uninstall`
removes the program, units and drop-ins and keeps `/etc/mowgli-lora`
(configuration and pairing secrets). The manual steps are in
[host/README.md](../host/README.md).

The installer has been run in Debian Bookworm and Trixie containers (amd64):
build, configuration, unit verification, both services starting as `mowgli`
without hardware, reinstall and uninstall. It has not been run on a
Raspberry Pi.

Open the page from another computer through SSH:

```bash
ssh -L 8086:127.0.0.1:8086 pi@base-station.local
# then browse to http://localhost:8086/
```

## Configuration

`host/config/base-station.example.yaml` documents every key. The defaults are
the safe ones:

| Setting | Default | Why |
| --- | --- | --- |
| `rtcm_output` | `127.0.0.1:2101` | Only local programs (`mowgli-lora-base`) read the raw stream. |
| `http.local` | `127.0.0.1:8086`, no password | Loopback only; must be a loopback address. Requests whose `Host` header is not a loopback name are refused, so a web page cannot reach it through DNS rebinding. |
| `http.lan` | off | When on, every request needs HTTP Basic credentials (`username` + `password_hash`). It is plain HTTP: anyone on the network can read the traffic and the password. Prefer SSH forwarding or Mowgli Connect. |
| `http.connect` | off | For the Mowgli Connect agent; see below. Serves only the agent container's fixed address; ranges are refused. |
| `lora.url` | `http://127.0.0.1:9608` | Must be a loopback address: the robot-command token is sent there, never through a proxy or a redirect. |
| `ntrip` | off | Optional NTRIP caster for other rovers, with its own credentials. Plain TCP. |
| `robot_commands.enabled` | `false` | The page shows the buttons disabled until this is `true`. |

Create password hashes with:

```bash
mowgli-base-station hash-password
```

The service runs as `Type=notify` with a 30 s systemd watchdog. It withholds
the watchdog ping only when one of its own threads stops (receiver, HTTP,
NTRIP handshakes); a missing receiver or a LoRa service that stopped
transmitting is reported on the page and in `/healthz` (HTTP 503), not
"fixed" by restarting this service.

Each HTTP listener serves at most 16 connections at a time (more get 503)
and gives every request 20 s from its first byte to the response. Slow or
hostile clients on one listener therefore cannot use up the board or delay
the RTCM stream. The NTRIP caster accepts clients and checks passwords on its
own thread, for the same reason.

### API

All responses are JSON and uncached.

| Method and path | Returns |
| --- | --- |
| `GET /healthz` | `{"ok", "gnss_ok", "gnss_connected", "rtcm_fresh", "last_rtcm_age_s", "lora_on_air", "lora_state", "lora_last_sent_age_s"}`; 200 only when RTCM arrived from the receiver in the last 5 s **and** the LoRa service reports a frame sent over the air in the last 10 s, else 503. `lora_state` says why not: `unreachable`, `poll_stalled`, `not_transmitting`, `nothing_sent_yet`, `not_implemented` |
| `GET /api/v1/status` | Everything below in one object, as the page uses it |
| `GET /api/v1/gnss` | Receiver connection, fix (GGA), RMC validity, DOP (GSA), satellites in view (GSV), survey-in (UBX-NAV-SVIN), broadcast position (RTCM 1005/1006) |
| `GET /api/v1/rtcm` | Frame and byte counts, rate over 10 s, per-type count, interval and age, output clients |
| `GET /api/v1/lora` | LoRa service health and `/v1/status`, or `{"available": false, "reason": ...}` |
| `GET /api/v1/robot/telemetry` | The LoRa service's robot telemetry, or not available |
| `POST /api/v1/robot/commands` | `{"command": "stop" | "home" | "start"}`, forwarded to the LoRa service |
| `GET /api/v1/robot/commands/<id>` | Command state from the LoRa service |

`POST` requests need `Content-Type: application/json`, and a browser's
`Origin` must match the `Host` it sent. At most one command per second is
forwarded.

## Configure the receiver

The service never sends anything to the receiver. To put a receiver into
base mode, generate the configuration, read it, stop the service (it holds the
port exclusively), apply it, and start the service again.

```bash
# Survey-in for 10 minutes (u-blox: until accuracy is under 2 m and at least 600 s):
mowgli-base-station receiver generate --receiver um98x --survey-in 600 --receiver-port COM2
mowgli-base-station receiver generate --receiver zed-f9p --survey-in 600 --survey-accuracy 2.0 --receiver-port USB

# Known position, WGS84 ECEF metres or latitude/longitude/ellipsoidal height:
mowgli-base-station receiver generate --receiver zed-f9p --ecef 3100773.2734 1011608.3960 5462777.7685
mowgli-base-station receiver generate --receiver um98x --lla 59.3293000 18.0686000 45.000 --save

sudo systemctl stop mowgli-base-station
mowgli-base-station receiver apply --receiver um98x --survey-in 600 --save \
  --device /dev/serial/by-id/usb-...-if00 --baudrate 115200 --yes
sudo systemctl start mowgli-base-station
```

`apply` refuses to run without `--yes`, opens the port exclusively, sends each
command and reports the receiver's replies (Unicore `response: OK`, u-blox
UBX-ACK-ACK/NAK). It never saves a partial configuration: the u-blox plan is a
single VALSET that the receiver applies whole or not at all, and Unicore
`SAVECONFIG` is sent only when every earlier command was acknowledged.
Without `--save` the receiver forgets the configuration at power-off. Prefer a fixed position (`--ecef` or `--lla`) once you know the
antenna's coordinate: a survey-in is repeated after every restart and can
shift the base by decimetres to metres each time.

The plan both receivers get:

| RTCM message | Interval | Purpose |
| --- | --- | --- |
| 1005 | 1 s | Base antenna reference point |
| 1033 | 10 s, optional (`--with-1033`, UM98x only) | Receiver and antenna descriptors |
| 1074, 1084, 1094, 1124 | 1 s | MSM4 observations: GPS, GLONASS, Galileo, BeiDou |
| 1230 | 1 s (`--no-1230` to drop) | GLONASS code-phase biases |
| 1006, 1077/1087/1097/1127 | off | Replaced by 1005 and MSM4 |
| 1019, 1020, 1042, 1044, 1045, 1046 | off | Ephemerides: the rover receives them from the satellites |
| 1104, 1107, 1114, 1117 | off | SBAS and QZSS MSM; not used |

This is the `msm4-4c` plan from the [RF assessment](RF_COMPLIANCE_ASSESSMENT.md),
about 1 kB/s. The base filter forwards 1005 and 1230 every 2 s on band P and
every 10 s on a thinned band O link (see the
[host README](../host/README.md#base-rtcm-filter)); the NTRIP output carries
them every second.

Vendor sources and what is not verified:

- Unicore "N4 Products Commands and Logs Reference Book" R1.1 (2023-05):
  `MODE BASE TIME <s>` (at most 3600 s, table 3-5), `MODE BASE <x> <y> <z>`, `RTCMxxxx [port] <period>`,
  `UNLOG [port] <message>`, `SAVECONFIG`. RTCM1230 is not in R1.1's list of
  supported messages, although deployed UM98x bases send it; if the receiver
  rejects the command, use `--no-1230`. The reply format used to check
  success is taken from the manual's examples.
- u-blox "F9 HPG 1.32 Interface Description" (UBX-22008968 R01):
  UBX-CFG-VALSET with CFG-TMODE-* (mode, ECEF position in cm plus 0.1 mm,
  survey-in duration and accuracy limit) and CFG-MSGOUT-RTCM_3X_* rates for the
  chosen port. Output rates are per navigation epoch, so the intervals assume
  the default 1 Hz rate. The ZED-F9P does not output ephemerides or 1033.
  NAV-SVIN output is enabled so the page can show survey-in progress, and the
  port's UBX and RTCM3 output protocols are switched on
  (CFG-<port>OUTPROT-UBX/RTCM3X): UART2 ships with UBX output off. NMEA
  output is left alone; it is off by default on UART2.
- The height datum of `MODE BASE <lat> <lon> <height>` is not stated in the
  Unicore manual. The tool therefore converts `--lla` to ECEF (ellipsoidal
  height) for both receivers.

## What the page shows

- **The top band** says in one sentence whether the base is sending
  corrections, waiting for a receiver, or receiving no RTCM, and whether
  `mowgli-lora-base` is reading port 2101.
- **Robot**: telemetry relayed over LoRa (state, battery, GNSS fix, correction
  age), and the command buttons. Stop goes out on the first tap; Return to dock
  and Start mowing need a second tap within 5 seconds. Each command lists its
  states as they change: waiting for the radio, sent over LoRa, confirmed by
  the robot, refused, expired, or could not be sent.
- **Radio link**: whether the LoRa service runs, modem and radio state,
  profile, corrections sent, when the robot was last heard, RSSI and SNR.
- **Base receiver**: fix, satellites, DOP, survey-in progress (u-blox), the
  broadcast position decoded from RTCM 1005, and the receiver's own position.
- **Corrections**: rate, last message, readers, and each RTCM type with its
  interval. Types the plan above turns off are marked "not recommended".

The page updates every 2 seconds by polling. It does not use server-sent
events because Cloudflare quick tunnels do not carry them.

### Robot commands

**Stop is not an emergency stop.** It asks the mower to halt in place. Use the
mower's own stop button in an emergency. Every command goes over the LoRa link
and arrives only while the link works; the LoRa service and the robot can each
refuse it.

The only commands are `stop` (halt in place), `home` (return to the dock) and
`start` (start mowing). There are no blade, motor, joystick, emergency-reset
or map commands, and the API rejects anything else before it reaches the LoRa
service.

The LoRa service contract the page is written against, on `127.0.0.1:9608`:

| Endpoint | Response |
| --- | --- |
| `GET /healthz` | Existing health JSON |
| `GET /v1/status` | `{modem{connected, radio_ready, profile_id, profile_name, airtime_budget_ms, airtime_used_ms, airtime_remaining_ms, airtime_warmup_remaining_ms}, rtcm{source_connected, frames_sent, bytes_per_s, last_frame_age_s}, robot_link{last_rx_age_s, rssi_dbm, snr_db}}`, unknown values `null` (the airtime fields stay `null` unless the modem runs the band O image; the web page shows them under the radio) |
| `GET /v1/robot/telemetry` | `{"available", "age_s", "telemetry"}` with `battery_mv, battery_percent, latitude, longitude, speed_m_s, fix_type, satellites, rtcm_age_ms, state, emergency` (all nullable) |
| `POST /v1/robot/commands` | `{"command": "stop" \| "home" \| "start"}` with `Authorization: Bearer <token>` → 202 `{"id", "command", "state": "pending"}`, 401 `{"error": "unauthorized"}`, 403 `{"error": "commands_disabled"}`, 400 `{"error": "command_not_allowed"}` |
| `GET /v1/robot/commands/<id>` | `{"id", "command", "state", "result", "created_at", "updated_at"}`, state one of `pending, sent, acked, rejected, expired, failed` |

`mowgli-lora-base` serves this contract when it runs with the base-station
configuration. The command token is read from `lora.token_file` (default
`/var/lib/mowgli-lora/api-token`), which `mowgli-lora-base` creates with mode
`0600` on first start when its commands are enabled; both services run as the
`mowgli` user. An older radio service without the `/v1` endpoints makes the
page show its health checks, "not available" for telemetry, and commands fail
with "this radio service version cannot send commands".
`tools/base_bench/fake_lora_api.py` implements the whole contract
for tests.

## Remote access with Mowgli Connect

[Mowgli Connect](https://github.com/liltaket/mowgli-connect) gives the page a
private HTTPS address through a Cloudflare tunnel, behind GitHub sign-in on the
relay. Its agent runs in Docker; the base-station app does not.

**Why systemd for the app and Docker only for the agent.** The app needs the
receiver's serial port, starts before the network, and must stay small on a
Pi Zero 2 W; a hardened systemd unit gives it that with no container runtime
in the RTCM path. The Mowgli Connect agent is shipped only as a container
image, and its egress lock (which keeps cloudflared from reaching anything but
the agent) needs a Docker Compose network. So Docker is only needed if you
want Mowgli Connect.

Setup:

1. Install Docker Engine with the Compose plugin (`docker compose`).
2. In `/etc/mowgli-lora/base-station.yaml` set `http.connect.enabled: true`
   and restart the service. It then also listens on `172.31.254.1:4006`, the
   gateway of the agent's own Compose network, and serves only
   `172.31.254.2`, the agent's fixed address on it; everything else gets 403.
   If that subnet collides with a local network, change it in the Compose
   file and `http.connect.bind` / `allowed_peers` together. `allowed_peers`
   accepts single addresses only, never a range.
3. Copy `host/connect/docker-compose.yaml` and `host/connect/env.example`
   (renamed `.env`) to a directory such as `~/mowgli-base-connect`, set
   `MC_RELAY_URL` and `MC_ROBOT_NAME`, and run `docker compose up -d`.
4. Read the pairing code with `docker logs mowgli-base-connect`, sign in on
   the relay with GitHub, and enter the code.
5. Press Open on the relay. The browser opens the base-station page at the
   device's own address. Owners can use the commands; members with the viewer
   role can only read (the agent's `generic` profile allows viewers `GET` and
   `HEAD` only).

The agent signs users in, checks their role and the request `Origin` before it
forwards anything, so the `connect` listener has no password of its own. It
relies on only the agent being able to reach it. That is why the agent gets a
network of its own with a fixed address, rather than the listener trusting a
Docker address range: any other container in such a range could otherwise
call the API, robot commands included, without signing in. A host on the LAN
that forges the agent's source address gets no reply, because replies to
`172.31.254.2` are routed to the agent's bridge; a TCP connection cannot be
completed that way.

What was checked locally: the agent image in the generic profile in front of
the page, with a fake relay, sign-in by grant, 401 without a session, owner
`GET`s through the agent, and the agent's added headers. The page has a
`<head>`, so the agent can inject its WebSocket helper, and the page's
Content-Security-Policy allows same-origin scripts. The network in
`host/connect/docker-compose.yaml` was also checked on a development host
with Docker 29: the service bound `172.31.254.1:4006` before the network
existed; a container at `172.31.254.2` got 200, while one at `172.31.254.3` on
the same network and one on Docker's default bridge got 403. The real agent
image started with that file, installed its egress lock for
`172.31.254.1:4006`, and reached the page as the agent user, while the
cloudflared user could not. Pairing with the real relay and a real tunnel
has not been tried.

Suggestions for the Mowgli Connect project (not changed here):

- The installer always writes `MC_PROFILE: mowgli`; an option such as
  `--profile generic --upstream URL` would let it install the agent for a base
  station.
- The relay treats every device as a robot; a device type or label would tell
  a base station from a mower.
- Document that the generic profile has no WebSocket throttle and that quick
  tunnels cannot carry server-sent events.

## Optional: the 2.4 GHz lane

2482.3 MHz at up to 25 mW e.i.r.p., with no airtime limit. In simulation it
reaches about twice as far as band P across open ground and past a house, but
less far through trees; see [the study](research/LANE_2G4.md). Nothing on this
lane has been flashed or measured yet. Before switching:

1. **Both modems are SX1280PA boards with the `modem_2g4` image**, built with
   the real antenna and cable declared
   ([HARDWARE.md](HARDWARE.md#the-24-ghz-board-and-its-build-flags)). Never
   transmit without an antenna.
2. **Both hosts allow profile 5**, in `base.yaml` and in the robot's
   `robot.yaml`:

   ```yaml
   radio:
     allowed_profiles: [5]
   ```
3. **The base sends GPS + Galileo only.** The full four-constellation set needs
   more airtime than there is. This diet needs about 35 % in the planning
   model:

   ```yaml
   rtcm:
     filter:
       preset: msm4
       constellations: [GPS, Galileo]
       signals:
         GPS: [1C, 2W]
         Galileo: [1C, 7Q]
       max_satellites: 10
   ```

   Pick two signals per constellation that the base receiver sends and the
   robot's receiver uses. Record the real receiver and check the result:

   ```bash
   timeout 1800 nc 127.0.0.1 2101 | mowgli-lora-rtcm-record base.mlr
   python3 -m tools.lora_usb.rf_budget --rtcm-recording base.mlr \
     --filter-config /etc/mowgli-lora/base.yaml --plan g-sf9-bw812 --telemetry-hz 0.5
   ```
4. **The robot's Wi-Fi stays out of the way.** Use 5 GHz, or channel 1 on
   2.4 GHz, and mount the two antennas as far apart as the robot allows.

## Optional: the band O lane

The default link uses band P (869.85 MHz, 5 mW e.r.p., no airtime limit). The
band O lane (869.525 MHz, up to 500 mW e.r.p., at most 10 % airtime per hour
and transmitter) trades correction rate for range. Why and how far are in
[the range options study](research/RANGE_OPTIONS.md),
[the legal foundation](research/LEGAL_FOUNDATION.md) and
[the link simulation](research/RF_SIMULATION.md). Nothing on this lane has
been flashed or measured yet. Before switching:

1. **Both modems run the band O image.** Build `modem_band_o` with the
   antenna and cable you will use declared, so its e.r.p. guard checks the
   real setup ([firmware README](../firmware/lora_radio/README.md#band-o-build)).
   Both ends of a link must run the same profile.
2. **Both hosts allow profile 4**, in `base.yaml` and in the robot's
   `robot.yaml`:

   ```yaml
   radio:
     allowed_profiles: [4]
   ```

   A modem that reports profile 4 without the airtime governor is never used.
3. **The corrections are thinned to fit the budget.** Full MSM4 from four
   constellations every second needs about 43 % airtime at SF5/BW125, five
   times the modem's 9 % budget. Three constellations with at most 10
   satellites each every 5 s needs about 7.6 % in the planning model, for
   example in `base.yaml`:

   ```yaml
   rtcm:
     filter:
       preset: msm4
       epoch_interval_s: 5
       constellations: [GPS, Galileo, BeiDou]
       max_satellites: 10
   ```

   GPS + Galileo every 3 s also fits, but at 8.4–8.9 % it leaves little
   margin under the budget.

   Record the real receiver and check the result against the band O plan
   before using it. The robot's telemetry at its default `interval_s: 2.0` is
   0.5 Hz:

   ```bash
   timeout 1800 nc 127.0.0.1 2101 | mowgli-lora-rtcm-record base.mlr
   python3 -m tools.lora_usb.rf_budget --rtcm-recording base.mlr \
     --filter-config /etc/mowgli-lora/base.yaml --plan o-bw125 --telemetry-hz 0.5
   ```

   The base airtime should stay well under the modem's 9 % budget. The
   offline sizing counts an extra empty MSM per epoch where the live base
   usually clears a bit instead, so it is an upper bound.
4. **The robot accepts sparser corrections.** Raise the robot's RTCM
   activity timeout above the epoch interval, as described in
   [what the robot tolerates](MOWGLI_INTEGRATION.md#sparser-corrections-what-the-robot-tolerates).

The web page then shows the airtime used in the last hour against the budget.
The modem keeps its airtime ledger in flash, so after a reset it carries on
from the last record. Only without a usable record (the first boot of the
image, erased flash, or a build with another budget) does it wait an hour
before it transmits; the page shows how long is left.

## Running 24/7

- **Read-only root.** Enable `raspi-config` → Performance options → Overlay
  file system once installed and configured. Writes then go to RAM and are lost
  at reboot, so power cuts cannot corrupt the card. Turn it off to update.
  Docker needs a writable `/var/lib/docker`: with Mowgli Connect, either leave
  the overlay off and use a USB SSD, or put Docker's data on a separate
  writable partition.
- **Logs.** The installer's `--journald-volatile` keeps the journal in RAM
  (`Storage=volatile`, `RuntimeMaxUse=16M`).
- **Swap.** Use zram (`sudo apt install zram-tools`) instead of a swap file;
  on a 512 MB board it covers image pulls during Mowgli Connect updates.
- **Watchdogs.** The unit's `WatchdogSec=30` restarts a hung service. The
  installer's `--hardware-watchdog` sets `RuntimeWatchdogSec=15` so the Pi's
  hardware watchdog reboots a hung kernel.
- **Restarts.** Both services restart on failure and reconnect to the receiver,
  the modem and each other on their own, in any start order.
- **Time.** The service uses monotonic clocks for ages; set NTP anyway so logs
  are useful.
- **Power.** Use the official supply. Brown-outs are the commonest cause of
  SD-card corruption; a small UPS HAT adds ride-through.
- **Memory.** The unit caps the app at 192 MB (`MemoryMax`). Measured use on
  the development host was 32 MB.

## Local test without hardware

```bash
python3 -m tools.base_bench.fake_lora_api --port 9608 &
python3 -m tools.base_bench.rtcm_source --scenario live --nmea --epochs 30 \
  --pty-link /tmp/gnss --start-delay 3 --record sent.rtcm3 &
# config: gnss.source serial /tmp/gnss, robot_commands.enabled true
mowgli-base-station run --config base-station.yaml &
nc 127.0.0.1 2101 > received.rtcm3 &
mowgli-lora-rtcm-compare sent.rtcm3 received.rtcm3
curl -s http://127.0.0.1:8086/api/v1/status
```

Start `nc` before the source begins sending (the 3 s start delay), or the
comparison will report frames the reader missed.
