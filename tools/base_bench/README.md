# Base-station compute benchmarks

Scripts behind [docs/research/BASE_STATION_COMPUTE.md](../../docs/research/BASE_STATION_COMPUTE.md).
Standard library only (plus Docker for the container runs). Run them from the
repository root. Every number they print is from the machine they run on;
scale to another CPU only with a stated calibration.

The RTCM3 frames are synthetic transport fixtures: valid framing, message
numbers, scenario sizes and CRC24Q, not real observations.

| Script | What it measures |
| --- | --- |
| `rtcm_source.py` | Synthetic receiver output per `rf_budget` scenario, optionally with NMEA interleaved. TCP server, pty, stdout or file. Also the fake GNSS for local smoke tests. |
| `emulated_modem.py` | Stand-in serial port for the real `ModemTransport`: answers HELLO, diagnostics and RADIO_SEND (after LoRa time on air). |
| `lora_base_load.py` | CPU and peak RSS of the unmodified `mowgli-lora-base` loop (`_run_base`) with TCP ingress, the emulated modem and periodic `/healthz` + `/metrics` scrapes. |
| `app_proto.py` | Phase 1 stand-in for the base-station app (parser + `TcpRtcmOutput` fan-out + stdlib HTTP). |
| `fake_lora_api.py` | Fake LoRa service API on port 9608 for tests and smoke runs. |
| `load_driver.py` | RTCM readers and HTTP pollers against a running app; samples its pid or container. |
| `procstat.py` | `/proc` and cgroup v2 sampler (CPU seconds, RSS, cgroup memory). |
| `mc_agent/` | The real Mowgli Connect agent image in front of an app, with a fake relay and a scripted browser on an internal Docker network. No pairing with the real relay, no Cloudflare. |

## Commands

```bash
# mowgli-lora-base, unconstrained, 120 s (band P plan and today's profile)
python3 -m tools.base_bench.lora_base_load --scenario msm4-4c --bandwidth-hz 250000 --duration 120
python3 -m tools.base_bench.lora_base_load --scenario live --bandwidth-hz 500000 --duration 120

# Same under a CPU quota in Python 3.11 (Debian 12 / Pi OS Bookworm version)
docker run --rm --cpus=0.06 --memory=128m -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD":/src:ro -w /src python:3.11-slim \
  python -m tools.base_bench.lora_base_load --scenario msm4-4c --duration 120

# Base-app stand-in under light and heavier load
python3 -m tools.base_bench.rtcm_source --scenario live --tcp-listen 127.0.0.1:12102 &
python3 -m tools.base_bench.app_proto --source 127.0.0.1:12102 --fanout-port 12101 --http-port 18581 &
python3 -m tools.base_bench.load_driver --pid $! --tcp-port 12101 --http-port 18581 \
  --path /api/status --path / --tcp-readers 1 --http-pollers 1 --poll-interval 2 --duration 30

# Docker daemon idle cost
python3 -m tools.base_bench.procstat --pid "$(pgrep -x dockerd)" --no-tree --duration 30

# Mowgli Connect agent (generic profile) idle and under load
cd tools/base_bench/mc_agent
docker compose -f compose.bench.yaml up -d
AG=$(docker inspect -f '{{.Id}}' mc-bench-agent-1)
(cd ../../.. && python3 -m tools.base_bench.procstat --container "$AG" --duration 60)
docker compose -f compose.bench.yaml run --rm client --pollers 5 --interval 0.5 --duration 60 \
  --poll-path /api/status --poll-path /
docker compose -f compose.bench.yaml down -v
```

`UPSTREAM_CMD` replaces the upstream service's command. The `python:3.11-slim`
image has no PyYAML or pyserial, so running `mowgli-base-station` there needs a
`pip install` first.

`fake_lora_api.py` serves the LoRa service's port 9608 contract (`/healthz`,
`/v1/status`, `/v1/robot/telemetry`, `/v1/robot/commands`) for tests and local
smoke runs; `--legacy` serves only what the current service has.

`mc_agent/ed25519_ref.py` is a slow, non-constant-time signer used only to
mint test grants for the fake relay. Never use it for real keys.
