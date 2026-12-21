"""Deterministic half-duplex simulation of robot uplink against RTCM bursts.

Counts how many base RTCM fragments the robot misses because it is
transmitting, with and without the quiet-window rule in
``robot_control.UplinkWindow``. It is a model, not a radio measurement:
airtime uses the LoRa formula for the chosen modem profile, the base sends one packet at a time with a
host turnaround gap, and an overlap in time always loses both packets.

Run ``python -m host.mowgli_lora.uplink_sim`` for a one-hour JSON report.
"""

from __future__ import annotations

import argparse
import bisect
import json
import random
from collections import deque
from dataclasses import dataclass

from tools.lora_usb import application
from tools.lora_usb.airtime import RADIO_OVERHEAD_BYTES, LoRaPhy, rtcm_fragment_sizes
from tools.lora_usb.profiles import (
    BAND_P_PROFILE_ID,
    PROFILE_PHY,
    describe,
    link_timing_for,
)
from tools.lora_usb.rf_budget import RTCM_SCENARIOS

from .robot_control import UplinkWindow

EPOCH_S = 1.0
BASE_GAP_S = (0.002, 0.020)
ROBOT_GAP_S = 0.006
SOURCE_JITTER_S = 0.030
TIMER_JITTER_S = 0.050
TELEMETRY_PERIOD_S = 2.0
CHALLENGE_PERIOD_S = 3.0
POLL_S = 0.005
COMMAND_PERIOD_S = 20.0


def _with_multiple_message_bit(raw: bytes, bit: int) -> bytes:
    frame = bytearray(raw)
    frame[9] = (frame[9] & ~0x02) | (bit << 1)
    body = bytes(frame[:-3])
    return body + application.crc24q(body).to_bytes(3, "big")


def profile_messages(
    profile: str,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Return ``(msm, static)`` ``(type, frame bytes)`` lists for a profile.

    ``msm4-4c`` is the RF assessment's recommended content (about 36 % of
    SF5/BW250 airtime); ``msm7-4c`` is the repository's synthetic MSM7 load.
    """
    if profile == "msm7-4c":
        return (
            list(application.RTCM_OBSERVATION_SIZES.items()),
            list(application.RTCM_STATIC_SIZES.items()),
        )
    scenario = next(item for item in RTCM_SCENARIOS if item.key == profile)
    msm = [
        (m.message_type, m.frame_bytes) for m in scenario.messages if m.interval_s == 1
    ]
    static = [
        (m.message_type, m.frame_bytes) for m in scenario.messages if m.interval_s > 1
    ]
    return msm, static


def msm_epoch(
    epoch: int, *, profile: str = "msm4-4c", static_first: bool = True
) -> list[bytes]:
    """Synthetic epoch with DF393 cleared only on the last MSM frame."""
    msm_sizes, static_sizes = profile_messages(profile)
    msm = [
        _with_multiple_message_bit(
            application.synthetic_rtcm(message_type, length, epoch),
            int(index < len(msm_sizes) - 1),
        )
        for index, (message_type, length) in enumerate(msm_sizes)
    ]
    static = []
    if epoch % 10 == 0:
        static = [
            application.synthetic_rtcm(message_type, length, epoch)
            for message_type, length in static_sizes
        ]
    return static + msm if static_first else msm + static


@dataclass(frozen=True)
class _BasePacket:
    start: float
    end: float
    frame: int
    count: int
    raw: bytes
    size: int


def _airtime(phy: LoRaPhy, application_bytes: int) -> float:
    return phy.time_on_air_s(application_bytes + RADIO_OVERHEAD_BYTES)


def _base_schedule(
    phy: LoRaPhy, epochs: int, rng: random.Random, profile: str, static_first: bool
):
    # Frame content is irrelevant to timing; reuse two epoch templates.
    templates = {
        with_static: [
            (
                raw,
                [
                    (size - RADIO_OVERHEAD_BYTES, phy.time_on_air_s(size))
                    for size in rtcm_fragment_sizes(len(raw))
                ],
            )
            for raw in msm_epoch(
                0 if with_static else 1, profile=profile, static_first=static_first
            )
        ]
        for with_static in (True, False)
    }
    packets: list[_BasePacket] = []
    frame_number = 0
    now = 0.0
    for epoch in range(epochs):
        now = max(now, epoch * EPOCH_S + rng.uniform(0, SOURCE_JITTER_S))
        for raw, fragments in templates[epoch % 10 == 0]:
            frame_number += 1
            for size, duration in fragments:
                end = now + duration
                packets.append(
                    _BasePacket(now, end, frame_number, len(fragments), raw, size)
                )
                now += duration + rng.uniform(*BASE_GAP_S)
    return packets


def _robot_offers(duration_s: float, rng: random.Random):
    telemetry = application.encode_telemetry_v2(
        application.TelemetryV2(
            25000, 80, 593000000, 180000000, 300, 3, 24, 900, 2, 0, "MOWING"
        )
    )
    challenge = bytes(application.CHALLENGE_BODY_SIZE)
    ack_bytes = 36  # measured protected ACK, see docs/lora/APPLICATION_PROTOCOL.md
    sizes = {
        "telemetry": application.HEADER_SIZE + len(telemetry) + application.CRC_SIZE,
        "challenge": application.HEADER_SIZE + len(challenge) + application.CRC_SIZE,
        "ack": application.HEADER_SIZE + ack_bytes + application.CRC_SIZE,
    }
    offers = []
    for kind, period, phase in (
        ("telemetry", TELEMETRY_PERIOD_S, 0.37),
        ("challenge", CHALLENGE_PERIOD_S, 1.13),
        ("ack", COMMAND_PERIOD_S, 5.71),
    ):
        ready = phase
        while ready < duration_s:
            offers.append((ready, kind, sizes[kind]))
            ready += period + rng.uniform(-TIMER_JITTER_S, TIMER_JITTER_S)
    offers.sort()
    return offers


def _overlaps(intervals: list[tuple[float, float]], starts: list[float], a, b) -> bool:
    index = bisect.bisect_left(starts, b)
    for start, end in reversed(intervals[max(0, index - 4) : index]):
        if end > a and start < b:
            return True
    return False


def simulate(
    *,
    epochs: int = 3600,
    seed: int = 1,
    window: bool = True,
    profile: str = "msm4-4c",
    static_first: bool = True,
    modem_profile: int = BAND_P_PROFILE_ID,
    loss: float = 0.0,
) -> dict[str, object]:
    """``loss`` is the share of base packets a weak link loses at the robot."""
    timing = link_timing_for(modem_profile)
    phy = timing.phy
    rng = random.Random(seed)
    loss_rng = random.Random(seed + 2)
    base = _base_schedule(phy, epochs, rng, profile, static_first)
    base_starts = [packet.start for packet in base]
    base_intervals = [(packet.start, packet.end) for packet in base]
    offers = deque(_robot_offers(epochs * EPOCH_S, random.Random(seed + 1)))
    gate = UplinkWindow(timing)
    robot: list[tuple[float, float]] = []
    robot_starts: list[float] = []
    pending: deque[tuple[float, str, int]] = deque()
    missed = set()
    received: dict[int, int] = {}
    stats = {"fragments_missed": 0, "robot_lost": 0, "robot_sent": 0}
    waits: list[float] = []
    next_rx = 0

    def deliver_until(limit: float) -> None:
        nonlocal next_rx
        while next_rx < len(base) and base[next_rx].end <= limit:
            packet = base[next_rx]
            next_rx += 1
            if _overlaps(robot, robot_starts, packet.start, packet.end):
                stats["fragments_missed"] += 1
                missed.add(packet.frame)
                continue
            if loss_rng.random() < loss:
                missed.add(packet.frame)
                continue
            gate.on_base_packet(packet.end, packet.size)
            received[packet.frame] = received.get(packet.frame, 0) + 1
            if received[packet.frame] == packet.count and packet.frame not in missed:
                gate.on_rtcm_frame(packet.raw, packet.end)

    free_at = 0.0
    while offers or pending:
        now = free_at
        if not pending:
            now = max(now, offers[0][0])
        while offers and offers[0][0] <= now:
            pending.append(offers.popleft())
        # ACKs jump ahead of telemetry and challenges that are already waiting.
        choice = next((i for i, item in enumerate(pending) if item[1] == "ack"), 0)
        ready, _kind, size = pending[choice]
        del pending[choice]
        if window:
            deliver_until(now)
            while not gate.is_open(now, size):
                now += POLL_S
                deliver_until(now)
        duration = _airtime(phy, size)
        robot.append((now, now + duration))
        robot_starts.append(now)
        waits.append(now - ready)
        stats["robot_sent"] += 1
        if _overlaps(base_intervals, base_starts, now, now + duration):
            stats["robot_lost"] += 1
        free_at = now + duration + ROBOT_GAP_S
    deliver_until(float("inf"))
    frames = base[-1].frame if base else 0
    busy = sum(packet.end - packet.start for packet in base)
    return {
        "window": window,
        "profile": profile,
        "static_first": static_first,
        "epochs": epochs,
        "seed": seed,
        "modem_profile": describe(modem_profile),
        "phy": phy.describe(),
        "full_packet_ms": round(_airtime(phy, application.MAX_FRAME_SIZE) * 1000, 2),
        "base_airtime_fraction": round(busy / (epochs * EPOCH_S), 4),
        "base_fragments": len(base),
        "base_fragments_missed": stats["fragments_missed"],
        "link_loss": loss,
        "rtcm_frames": frames,
        "rtcm_frames_lost": len(missed),
        "robot_packets": stats["robot_sent"],
        "robot_packets_collided": stats["robot_lost"],
        "robot_wait_ms_mean": round(1000 * sum(waits) / max(1, len(waits)), 1),
        "robot_wait_ms_max": round(1000 * max(waits, default=0.0), 1),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--epochs", type=int, default=3600)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument(
        "--profile", choices=("msm4-4c", "msm4-2c-2f", "msm7-4c"), default="msm4-4c"
    )
    parser.add_argument(
        "--modem-profile",
        type=int,
        choices=sorted(PROFILE_PHY),
        default=BAND_P_PROFILE_ID,
        help="radio profile the modems report",
    )
    parser.add_argument(
        "--loss", type=float, default=0.0, help="share of base packets lost (0..1)"
    )
    args = parser.parse_args(argv)
    report = [
        simulate(
            epochs=args.epochs,
            seed=args.seed,
            window=window,
            profile=args.profile,
            static_first=order,
            modem_profile=args.modem_profile,
            loss=args.loss,
        )
        for order in (True, False)
        for window in (False, True)
    ]
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
