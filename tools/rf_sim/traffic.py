"""Correction traffic: diets, epoch fragmentation and the band O airtime governor.

Frame sizes come from ``rf_budget.msm_frame_bytes`` (every satellite tracks
every signal, the repository's conservative model) and the ``msm4-4c``
scenario; fragmentation and airtime from ``airtime.rtcm_fragment_sizes`` and
the SX126x time-on-air formula, exactly as the application fragments frames.
"""

from __future__ import annotations

import bisect
import math
from collections import deque
from dataclasses import dataclass

from tools.lora_usb.airtime import TELEMETRY_AIR_BYTES, LoRaPhy, rtcm_fragment_sizes
from tools.lora_usb.rf_budget import (
    HOST_OVERHEAD_S,
    RTCM_SCENARIOS,
    STATIC_FRAME_BYTES,
    msm,
)

HOUR_S = 3600.0
#: Robot transmits this long after the burst's last MSM frame
#: (``host/mowgli_lora/uplink_sim.py`` ROBOT_GAP_S).
ROBOT_GAP_S = 0.006
#: Robot quiet window when the burst end was not heard
#: (``host/mowgli_lora/robot_control.py`` UplinkWindow.QUIET_S).
QUIET_S = 0.120


@dataclass(frozen=True)
class Frame:
    message_type: int
    size: int


def _diet_from_counts(spec) -> tuple[Frame, ...]:
    frames = []
    for constellation, sats, signals in spec:
        message = msm(constellation, 4, sats, signals)
        frames.append(Frame(message.message_type, message.frame_bytes))
    return tuple(frames)


def _msm4_4c() -> tuple[tuple[Frame, ...], tuple[Frame, ...]]:
    scenario = next(s for s in RTCM_SCENARIOS if s.key == "msm4-4c")
    msms = tuple(
        Frame(m.message_type, m.frame_bytes)
        for m in scenario.messages
        if m.interval_s == 1.0
    )
    statics = tuple(
        Frame(m.message_type, m.frame_bytes)
        for m in scenario.messages
        if m.interval_s != 1.0
    )
    return msms, statics


_FULL_MSM, _FULL_STATIC = _msm4_4c()
_STATION = (Frame(1005, STATIC_FRAME_BYTES[1005]),)

#: name -> (MSM frames per epoch, static frames sent every static interval).
#: D0-D4 as in docs/research/RANGE_OPTIONS.md, "What the corrections weigh".
DIETS: dict[str, tuple[tuple[Frame, ...], tuple[Frame, ...], str]] = {
    "full": (_FULL_MSM, _FULL_STATIC, "MSM4 GPS/GLO/GAL/BDS, live-sky signals"),
    "D0": (
        _diet_from_counts((("GPS", 11, 2), ("Galileo", 10, 2), ("BeiDou", 15, 2))),
        _STATION,
        "GPS+GAL+BDS, 2 signals, full sky",
    ),
    "D1": (
        _diet_from_counts((("GPS", 10, 2), ("Galileo", 10, 2), ("BeiDou", 10, 2))),
        _STATION,
        "GPS+GAL+BDS, 2 signals, cap 10",
    ),
    "D2": (
        _diet_from_counts((("GPS", 8, 2), ("Galileo", 8, 2), ("BeiDou", 8, 2))),
        _STATION,
        "GPS+GAL+BDS, 2 signals, cap 8",
    ),
    "D3": (
        _diet_from_counts((("GPS", 10, 2), ("Galileo", 10, 2))),
        _STATION,
        "GPS+GAL, 2 signals, cap 10",
    ),
    "D4": (
        _diet_from_counts((("GPS", 8, 2), ("Galileo", 8, 2))),
        _STATION,
        "GPS+GAL, 2 signals, cap 8",
    ),
}


@dataclass(frozen=True)
class Packet:
    """One base transmission: a fragment of ``frame_index`` (-1 = static)."""

    start: float
    duration: float
    size: int
    frame_index: int

    @property
    def end(self) -> float:
        return self.start + self.duration


@dataclass(frozen=True)
class Epoch:
    time: float
    packets: tuple[Packet, ...]
    msm_frames: int
    sent: bool

    @property
    def end(self) -> float:
        return self.packets[-1].end if self.packets else self.time

    @property
    def airtime(self) -> float:
        return sum(p.duration for p in self.packets)


def epoch_packets(
    t: float,
    phy: LoRaPhy,
    msm_frames,
    static_frames,
    gap_s: float = HOST_OVERHEAD_S,
) -> tuple[Packet, ...]:
    """Fragments of one epoch, back to back with ``gap_s`` between packets.

    Static frames go first so the burst ends with the last MSM frame, whose
    multiple-message bit opens the robot's uplink window.
    """
    packets = []
    cursor = t
    ordered = [(-1, f) for f in static_frames] + list(enumerate(msm_frames))
    for index, frame in ordered:
        for size in rtcm_fragment_sizes(frame.size):
            duration = phy.time_on_air_s(size)
            packets.append(Packet(cursor, duration, size, index))
            cursor += duration + gap_s
    return tuple(packets)


def epoch_airtime_s(phy: LoRaPhy, frames) -> float:
    return sum(
        phy.time_on_air_s(size) for f in frames for size in rtcm_fragment_sizes(f.size)
    )


def mean_airtime_fraction(
    phy: LoRaPhy, diet: str, interval_s: float, static_interval_s: float
) -> float:
    msms, statics, _ = DIETS[diet]
    return (
        epoch_airtime_s(phy, msms) / interval_s
        + epoch_airtime_s(phy, statics) / static_interval_s
    )


def telemetry_airtime_s(phy: LoRaPhy) -> float:
    return phy.time_on_air_s(TELEMETRY_AIR_BYTES)


class DutyCycleGovernor:
    """Exact rolling-window airtime governor for one transmitter.

    Before a group of packets (one epoch) is sent, every packet's end ``e`` is
    checked: airtime already inside ``[e - window, e]`` plus the group's
    packets up to it must stay within ``target * window``.  If any check
    fails the whole group is refused (the epoch is skipped).  The worst window
    of a sequence of non-overlapping transmissions always ends at a
    transmission end (or starts at a start, which a shift to the next end
    never makes smaller), so these checks bound every window.
    """

    def __init__(self, target_fraction: float = 0.09, window_s: float = HOUR_S) -> None:
        if not 0 < target_fraction <= 1:
            raise ValueError("duty-cycle target must be in (0, 1]")
        self.budget_s = target_fraction * window_s
        self.window_s = window_s
        self.history: deque[tuple[float, float]] = deque()
        self.total = 0.0
        self.refused = 0
        self.accepted = 0

    def _inside_from(self, left: float) -> float:
        while self.history and self.history[0][1] <= left:
            start, end = self.history.popleft()
            self.total -= end - start
        cut = 0.0
        for start, end in self.history:
            if start >= left:
                break
            cut += min(end, left) - start
        return self.total - cut

    def offer(self, packets) -> bool:
        """Commit ``packets`` [(start, duration), ...] if they fit, else refuse."""
        packets = list(packets)
        if not packets:
            return True
        running = 0.0
        for start, duration in packets:
            running += duration
            end = start + duration
            if self._inside_from(end - self.window_s) + running > self.budget_s + 1e-9:
                self.refused += 1
                return False
        for start, duration in packets:
            self.history.append((start, start + duration))
            self.total += duration
        self.accepted += 1
        return True


def max_window_airtime(transmissions, window_s: float = HOUR_S) -> float:
    """Exact worst airtime in any window for non-overlapping transmissions.

    Equivalent to ``tools.lora_usb.duty_cycle.max_window_usage`` but
    O(n log n), so it can check hours of traffic.
    """
    items = sorted(transmissions)
    if not items:
        return 0.0
    starts = [s for s, _ in items]
    ends = [s + d for s, d in items]
    prefix = [0.0]
    for _, d in items:
        prefix.append(prefix[-1] + d)
    best = 0.0
    for j, end in enumerate(ends):
        left = end - window_s
        k = bisect.bisect_right(ends, left)
        total = prefix[j + 1] - prefix[k]
        if k <= j and starts[k] < left:
            total -= left - starts[k]
        best = max(best, total)
    for i, start in enumerate(starts):
        right = start + window_s
        m = bisect.bisect_left(starts, right) - 1
        total = prefix[m + 1] - prefix[i] - max(0.0, ends[m] - right)
        best = max(best, total)
    return best


def build_schedule(
    phy: LoRaPhy,
    diet: str,
    interval_s: float,
    static_interval_s: float,
    start_s: float,
    end_s: float,
    governor: DutyCycleGovernor | None = None,
    prefill_s: float = 0.0,
) -> list[Epoch]:
    """Base epochs in ``[start_s, end_s)``.

    With a governor the same schedule is first run for ``prefill_s`` before
    ``start_s`` (bookkeeping only), so the window is in steady state when the
    measured period begins.
    """
    msms, statics, _ = DIETS[diet]
    epochs: list[Epoch] = []
    first = math.floor((start_s - prefill_s) / interval_s)
    k = first
    while True:
        t = k * interval_s
        if t >= end_s:
            break
        due = math.floor(t / static_interval_s) != math.floor(
            (t - interval_s) / static_interval_s
        )
        packets = epoch_packets(t, phy, msms, statics if due else ())
        sent = True
        if governor is not None:
            sent = governor.offer((p.start, p.duration) for p in packets)
        if t >= start_s:
            epochs.append(Epoch(t, packets, len(msms), sent))
        k += 1
    return epochs
