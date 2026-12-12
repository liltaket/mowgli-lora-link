"""Base-side RTCM3 content filter ("diet") applied before fragments are queued.

The filter decides per complete, CRC-validated frame whether to forward it.
Forwarded frames are the original objects: no byte is ever rewritten.  Rate
limiting uses the source receive timestamp (``RtcmFrame.received_at``), so the
decisions are deterministic for a given input and timestamp sequence.

Preset ``msm4`` keeps MSM4 for GPS, GLONASS, Galileo and BeiDou every epoch,
the station/antenna/GLONASS-bias messages at most every 10 s, and drops
ephemerides, SBAS/QZSS/NavIC MSMs and every unknown type.  Optionally, per
constellation, the MSM7 message is forwarded instead while no MSM4 of that
constellation has been seen for ``msm7_fallback_after_s``.
See docs/RF_COMPLIANCE_ASSESSMENT.md for the airtime this saves.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from .metrics import Metrics
from .rtcm import EpochBurst, EpochTracker, RtcmFrame, msm_constellation_level

PRESETS = ("none", "msm4")
ACTIONS = ("forward", "drop")

#: Preset ``msm4`` rules: type -> minimum interval in seconds.
_MSM4_EVERY_EPOCH = (1074, 1084, 1094, 1124)
_MSM4_STATIC = {1005: 10.0, 1006: 10.0, 1033: 10.0, 1230: 10.0}
#: MSM7 type -> (constellation, matching MSM4 type) used by the fallback.
_MSM7_FALLBACK = {
    1077: ("GPS", 1074),
    1087: ("GLONASS", 1084),
    1097: ("Galileo", 1094),
    1127: ("BeiDou", 1124),
}


@dataclass(frozen=True)
class TypeOverride:
    """Per-type override of the preset.  ``None`` keeps the preset's value."""

    action: str | None = None
    min_interval_s: float | None = None


@dataclass(frozen=True)
class FilterConfig:
    preset: str = "none"
    msm7_fallback: bool = True
    msm7_fallback_after_s: float = 5.0
    types: Mapping[int, TypeOverride] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.preset != "none" or any(
            o.action == "forward" for o in self.types.values()
        )


@dataclass(frozen=True)
class _Rule:
    #: ``forward``, ``drop`` or ``fallback`` (MSM7 forwarded only while its
    #: constellation has no live MSM4).
    action: str
    min_interval_s: float = 0.0


def build_rules(config: FilterConfig) -> dict[int, _Rule]:
    rules: dict[int, _Rule] = {}
    if config.preset == "msm4":
        for message_type in _MSM4_EVERY_EPOCH:
            rules[message_type] = _Rule("forward")
        for message_type, interval in _MSM4_STATIC.items():
            rules[message_type] = _Rule("forward", interval)
        if config.msm7_fallback:
            for message_type in _MSM7_FALLBACK:
                rules[message_type] = _Rule("fallback")
    for message_type, override in config.types.items():
        base = rules.get(message_type, _Rule("drop"))
        action = override.action or base.action
        interval = (
            base.min_interval_s
            if override.min_interval_s is None
            else override.min_interval_s
        )
        rules[message_type] = _Rule(action, interval)
    return rules


@dataclass(frozen=True)
class Decision:
    forward: bool
    #: ``forwarded``, ``unwanted`` (no rule or ``drop``), ``interval`` (rate
    #: limited) or ``standby`` (MSM7 while its MSM4 is live).
    reason: str


class RtcmFilter:
    """Stateful, pure (no clock, no I/O) forward/drop decisions."""

    def __init__(self, config: FilterConfig | None = None) -> None:
        self.config = config or FilterConfig()
        self.rules = build_rules(self.config)
        self._last_forwarded: dict[int, float] = {}
        self._last_msm4: dict[str, float] = {}
        self._first_seen: dict[str, float] = {}
        self._last_msm7_forwarded: dict[str, float] = {}
        self._fallback_active: dict[str, bool] = {}
        self.switches = 0

    def _interval_ok(self, message_type: int, now: float, interval: float) -> bool:
        last = self._last_forwarded.get(message_type)
        # A clock that went backwards must not silence a type forever.
        return last is None or now < last or now - last >= interval - 1e-9

    def _msm4_live(self, constellation: str, now: float) -> bool:
        seen = self._last_msm4.get(constellation)
        if seen is None:
            # Never seen: wait the grace period from the first frame of this
            # constellation before concluding the receiver has no MSM4.
            seen = self._first_seen.get(constellation, now)
        return now - seen < self.config.msm7_fallback_after_s - 1e-9

    def decide(self, frame: RtcmFrame) -> Decision:
        message_type, now = frame.message_type, frame.received_at
        kind = msm_constellation_level(message_type)
        if kind is not None:
            constellation, level = kind
            self._first_seen.setdefault(constellation, now)
            if level == 4:
                if self._fallback_active.get(constellation):
                    self._fallback_active[constellation] = False
                    self.switches += 1
                self._last_msm4[constellation] = now
        rule = self.rules.get(message_type)
        if rule is None or rule.action == "drop":
            return Decision(False, "unwanted")
        if rule.action == "fallback":
            constellation = _MSM7_FALLBACK[message_type][0]
            if self._msm4_live(constellation, now):
                return Decision(False, "standby")
            if not self._fallback_active.get(constellation):
                self._fallback_active[constellation] = True
                self.switches += 1
            if not self._interval_ok(message_type, now, rule.min_interval_s):
                return Decision(False, "interval")
            self._last_forwarded[message_type] = now
            self._last_msm7_forwarded[constellation] = now
            return Decision(True, "forwarded")
        if not self._interval_ok(message_type, now, rule.min_interval_s):
            return Decision(False, "interval")
        self._last_forwarded[message_type] = now
        return Decision(True, "forwarded")

    def fallback_constellations(self, now: float) -> list[str]:
        """Constellations currently served by MSM7 instead of MSM4."""
        horizon = max(self.config.msm7_fallback_after_s, 1.0)
        return sorted(
            c
            for c, active in self._fallback_active.items()
            if active and now - self._last_msm7_forwarded.get(c, -math.inf) <= horizon
        )

    def apply(self, frames: list[RtcmFrame]) -> list[RtcmFrame]:
        """Filter a whole stream (used by offline tools)."""
        return [frame for frame in frames if self.decide(frame).forward]


class IngressProcessor:
    """Filter, epoch tracking and metrics for ``BaseService.ingest``."""

    #: A source that keeps sending while the filter forwards nothing for this
    #: long is reported as starved: health degrades instead of staying ``ok``.
    STARVED_AFTER_S = 10.0

    def __init__(
        self,
        config: FilterConfig,
        metrics: Metrics,
        on_burst: Callable[[EpochBurst], None] | None = None,
    ) -> None:
        self.config, self.metrics, self.on_burst = config, metrics, on_burst
        self.filter = RtcmFilter(config)
        self.epochs = EpochTracker()
        self.last_burst: EpochBurst | None = None
        self.forwarded_frames = 0
        self._first_admit_at: float | None = None
        self._last_admit_at: float | None = None
        self._last_forward_at: float | None = None
        self._rate: deque[tuple[float, int]] = deque()
        metrics.set("rtcm_filter_enabled", int(config.enabled))
        metrics.set("rtcm_filter_fallback_active", 0)
        self._publish_state(0.0)

    def admit(self, frame: RtcmFrame) -> bool:
        """Observe one source frame; return whether it should be forwarded."""
        for burst in self.epochs.observe(frame):
            self._record_burst(burst)
        if self._first_admit_at is None:
            self._first_admit_at = frame.received_at
        self._last_admit_at = frame.received_at
        if not self.config.enabled:
            self.forwarded_frames += 1
            self._last_forward_at = frame.received_at
            return True
        decision = self.filter.decide(frame)
        kind = "forwarded" if decision.forward else "dropped"
        self.metrics.add(f"rtcm_filter_{kind}_type_{frame.message_type}")
        self.metrics.add(f"rtcm_filter_{kind}_frames")
        if decision.forward:
            self.forwarded_frames += 1
            self._last_forward_at = frame.received_at
            self.metrics.add("rtcm_filter_forwarded_bytes", len(frame.raw))
            self._rate.append((frame.received_at, len(frame.raw)))
        else:
            self.metrics.add(f"rtcm_filter_dropped_{decision.reason}")
            self.metrics.add("rtcm_filter_dropped_bytes", len(frame.raw))
        self._publish_state(frame.received_at)
        return decision.forward

    def reset(self) -> None:
        """Forget per-source state after the RTCM source reconnects."""
        self.filter = RtcmFilter(self.config)
        self.epochs = EpochTracker()
        self._first_admit_at = self._last_admit_at = self._last_forward_at = None
        self._rate.clear()

    def starved(self, now: float) -> bool:
        """True while the source is active but nothing has been forwarded."""
        if self._last_admit_at is None or self._first_admit_at is None:
            return False
        if now - self._last_admit_at >= self.STARVED_AFTER_S:
            return False  # the source is idle, not filtered away
        since = (
            self._first_admit_at
            if self._last_forward_at is None
            else (self._last_forward_at)
        )
        return now - since >= self.STARVED_AFTER_S

    def tick(self, now: float) -> None:
        burst = self.epochs.poll(now)
        if burst is not None:
            self._record_burst(burst)
        self._publish_state(now)

    def _record_burst(self, burst: EpochBurst) -> None:
        self.last_burst = burst
        duration_ms = round(burst.duration_s * 1000)
        self.metrics.add("rtcm_epoch_bursts")
        self.metrics.add(f"rtcm_epoch_bursts_closed_{burst.closed_by}")
        self.metrics.add("rtcm_epoch_burst_duration_ms_total", duration_ms)
        self.metrics.set("rtcm_epoch_burst_last_duration_ms", duration_ms)
        self.metrics.set("rtcm_epoch_burst_last_messages", len(burst.message_types))
        snapshot = self.metrics.snapshot()
        if duration_ms > snapshot.get("rtcm_epoch_burst_max_duration_ms", 0):
            self.metrics.set("rtcm_epoch_burst_max_duration_ms", duration_ms)
        if self.on_burst is not None:
            self.on_burst(burst)

    def _publish_state(self, now: float) -> None:
        while self._rate and now - self._rate[0][0] >= 1.0:
            self._rate.popleft()
        self.metrics.set(
            "rtcm_filter_forwarded_bytes_per_second",
            sum(size for _, size in self._rate),
        )
        fallback = self.filter.fallback_constellations(now)
        self.metrics.set("rtcm_filter_fallback_active", len(fallback))
        self.metrics.set("rtcm_filter_fallback_switches", self.filter.switches)
        self.metrics.set_detail(
            "rtcm_filter",
            {
                "preset": self.config.preset,
                "enabled": self.config.enabled,
                "msm7_fallback": self.config.msm7_fallback,
                "msm7_fallback_after_s": self.config.msm7_fallback_after_s,
                "overrides": sorted(self.config.types),
                "fallback_constellations": fallback,
            },
        )
        if fallback:
            self.metrics.set_warning(
                "rtcm_filter_msm7_fallback",
                "no MSM4 from "
                + ", ".join(fallback)
                + "; forwarding MSM7 instead (with four constellations at "
                "SF5/BW250 about 63 % shared occupancy and 75 % host "
                "transactions, above the 60 %/70 % planning ceilings)",
            )
        else:
            self.metrics.set_warning("rtcm_filter_msm7_fallback", None)
        starved = self.starved(now)
        self.metrics.set("rtcm_filter_starved", int(starved))
        self.metrics.set_warning(
            "rtcm_filter_starved",
            (
                f"the RTCM source is active but nothing was forwarded for "
                f"{self.STARVED_AFTER_S:g} s; check the receiver's message types "
                "(preset msm4 forwards MSM4, or MSM7 as fallback, and drops "
                "MSM5/MSM6 and ephemerides)"
            )
            if starved
            else None,
        )
