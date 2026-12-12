"""Base-side RTCM3 content filter ("diet") applied before fragments are queued.

The filter decides per complete, CRC-validated frame whether to forward it.
Rate limiting uses the source receive timestamp (``RtcmFrame.received_at``), so
the decisions are deterministic for a given input and timestamp sequence.

Preset ``msm4`` keeps MSM4 for GPS, GLONASS, Galileo and BeiDou every epoch,
the station position and GLONASS bias messages (1005/1006/1230) at most every
2 s (every 10 s when the preset is thinned, see below), the antenna descriptor
1033 at most every 10 s, and drops ephemerides, SBAS/QZSS/NavIC MSMs and every
unknown type.  Optionally, per constellation, the MSM7 message is forwarded
instead while no MSM4 of that constellation has been seen for
``msm7_fallback_after_s``.

A preset can be thinned further, for radio profiles with less capacity:

- ``epoch_interval_s`` keeps only the MSM epochs whose GNSS time is a multiple
  of it (within ``EPOCH_GRID_TOLERANCE_MS``).  Only the epoch time in the
  header decides, so all constellations of one epoch are kept or dropped
  together and the grid cannot drift.
- ``constellations`` drops the MSMs of every other constellation.
- ``signals`` and ``max_satellites`` re-encode MSM4 and MSM7 (:mod:`.msm`).

Any of these marks a profile with less capacity, so the station position and
GLONASS bias messages then keep the 10 s interval.

A forwarded frame is the original object, byte for byte, with three
exceptions: ``signals`` or ``max_satellites`` removed something from it; it is
the empty MSM that replaces a dropped one which ended its epoch; or, while it
still waits in the base queue, its multiple-message bit was cleared so that it
ends the epoch instead of that empty MSM.

See docs/RF_COMPLIANCE_ASSESSMENT.md for the airtime the preset saves.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Mapping, MutableSequence
from dataclasses import dataclass, field, replace

from .metrics import Metrics
from .msm import (
    empty_msm,
    encode_msm,
    parse_msm,
    reduce_msm,
    with_multiple_message,
)
from .rtcm import (
    EpochBurst,
    EpochTracker,
    MsmHeader,
    RtcmFrame,
    gps_time_of_day_ms,
    msm_constellation_level,
    parse_msm_header,
)

PRESETS = ("none", "msm4")
ACTIONS = ("forward", "drop")
#: How far an epoch time may be from the ``epoch_interval_s`` grid.  Receivers
#: do report epochs a millisecond after the whole second; 10 ms stays well
#: inside the 50 ms epoch spacing of a 20 Hz source.
EPOCH_GRID_TOLERANCE_MS = 10

#: Preset ``msm4`` rules.
_MSM4_EVERY_EPOCH = (1074, 1084, 1094, 1124)
#: A rover attempts no ambiguity fix before it has a station position
#: (1005/1006), and fixes GLONASS ambiguities only with 1230 or 1033 (u-blox
#: ZED-F9P integration manual, section 3.1.5.5).  Every 2 s a cold start waits
#: about 1 s for them on average instead of 5 s.
_MSM4_STATION = (1005, 1006, 1230)
_MSM4_STATION_INTERVAL_S = 2.0
#: With any thinning option the profile has less capacity (band O, where 2 s
#: would cost about 2 points of a 9 % airtime budget).
_MSM4_STATION_INTERVAL_THINNED_S = 10.0
_MSM4_DESCRIPTOR = {1033: 10.0}
#: A frame this share of its minimum interval early, at most
#: ``RATE_SLACK_MAX_S``, still counts as on time, so that a source sending at
#: exactly the interval does not lose every other frame to receive jitter.
RATE_SLACK = 0.1
RATE_SLACK_MAX_S = 0.5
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
    #: Keep only MSM epochs on this GNSS time grid; ``None`` keeps every epoch.
    epoch_interval_s: float | None = None
    #: Constellations whose MSMs may be forwarded; ``None`` does not restrict.
    constellations: frozenset[str] | None = None
    #: Constellation -> signal IDs (DF395 positions) to keep; absent keeps all.
    signals: Mapping[str, frozenset[int]] = field(default_factory=dict)
    #: Constellation -> most satellites in one MSM; absent does not cap.
    max_satellites: Mapping[str, int] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.preset != "none" or any(
            o.action == "forward" for o in self.types.values()
        )

    @property
    def thins_content(self) -> bool:
        """True when part of an epoch's observations may be removed."""
        return self.constellations is not None or bool(
            self.signals or self.max_satellites
        )

    @property
    def thinned(self) -> bool:
        """True when any thinning option is set: a lower-capacity profile."""
        return self.epoch_interval_s is not None or self.thins_content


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
        station = (
            _MSM4_STATION_INTERVAL_THINNED_S
            if config.thinned
            else _MSM4_STATION_INTERVAL_S
        )
        for message_type in _MSM4_STATION:
            rules[message_type] = _Rule("forward", station)
        for message_type, interval in _MSM4_DESCRIPTOR.items():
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
    #: limited), ``standby`` (MSM7 while its MSM4 is live), ``constellation``
    #: (not in ``constellations``), ``decimated`` (epoch off the grid),
    #: ``empty`` (no wanted signal observed) or ``epoch_end`` (an empty MSM is
    #: forwarded in place of a dropped one that ended its epoch, unless
    #: :meth:`IngressProcessor.admit` can end the epoch on ``closes``).
    reason: str
    #: The frame to send when ``forward``: the source frame or a rewritten one.
    frame: RtcmFrame | None = None
    removed_satellites: int = 0
    removed_cells: int = 0
    #: ``signals``/``max_satellites`` apply but the frame is not a well-formed
    #: MSM4 or MSM7; it is forwarded as it came.
    unshaped: bool = False
    #: True on the first frame of each epoch dropped by ``epoch_interval_s``.
    new_decimated_epoch: bool = False
    #: On ``epoch_end``: the frame forwarded earlier in the epoch with its
    #: multiple-message bit set.  If it is still queued, clearing that bit
    #: ends the epoch without another packet on air.
    closes: RtcmFrame | None = None
    #: On ``epoch_end``: why the source frame itself was dropped.
    dropped_as: str = ""


class RtcmFilter:
    """Stateful, pure (no clock, no I/O) forward/drop decisions."""

    def __init__(self, config: FilterConfig | None = None) -> None:
        self.config = config or FilterConfig()
        self.rules = build_rules(self.config)
        self._last_forwarded: dict[int, float] = {}
        self._last_msm4: dict[str, float] = {}
        self._first_seen: dict[str, float] = {}
        self._last_msm7_served: dict[str, float] = {}
        self._fallback_active: dict[str, bool] = {}
        self.switches = 0
        interval = self.config.epoch_interval_s
        self._interval_ms = None if interval is None else round(interval * 1000)
        #: (station, GPS time of day) of the last decimated epoch and of the
        #: epoch forwarded so far without its end mark.
        self._decimated_epoch: tuple[int, int] | None = None
        self._open_epoch: tuple[int, int] | None = None
        self._open_frame: RtcmFrame | None = None

    def _interval_ok(self, message_type: int, now: float, interval: float) -> bool:
        last = self._last_forwarded.get(message_type)
        slack = min(interval * RATE_SLACK, RATE_SLACK_MAX_S)
        # A clock that went backwards must not silence a type forever.
        return last is None or now < last or now - last >= interval - slack - 1e-9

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
        header = None if kind is None else parse_msm_header(frame.raw)
        decision = self._select(frame, kind, header)
        if header is not None:
            decision = self._keep_epoch_end(frame, header, decision)
        return decision

    def _select(
        self,
        frame: RtcmFrame,
        kind: tuple[str, int] | None,
        header: MsmHeader | None,
    ) -> Decision:
        message_type, now = frame.message_type, frame.received_at
        rule = self.rules.get(message_type)
        if rule is None or rule.action == "drop":
            return Decision(False, "unwanted")
        wanted = self.config.constellations
        if kind is not None and wanted is not None and kind[0] not in wanted:
            return Decision(False, "constellation")
        if rule.action == "fallback":
            constellation = _MSM7_FALLBACK[message_type][0]
            if self._msm4_live(constellation, now):
                return Decision(False, "standby")
            if not self._fallback_active.get(constellation):
                self._fallback_active[constellation] = True
                self.switches += 1
            # Recorded before decimation: the fallback stays in use between
            # the epochs of a sparse grid.
            self._last_msm7_served[constellation] = now
        if header is not None and self._interval_ms is not None:
            time_ms = gps_time_of_day_ms(header)
            phase = time_ms % self._interval_ms
            if min(phase, self._interval_ms - phase) > EPOCH_GRID_TOLERANCE_MS:
                epoch = (header.station_id, time_ms)
                new = epoch != self._decimated_epoch
                self._decimated_epoch = epoch
                return Decision(False, "decimated", new_decimated_epoch=new)
        if not self._interval_ok(message_type, now, rule.min_interval_s):
            return Decision(False, "interval")
        self._last_forwarded[message_type] = now
        if header is None:
            return Decision(True, "forwarded", frame)
        return self._shape(frame, header)

    def _shape(self, frame: RtcmFrame, header: MsmHeader) -> Decision:
        """Apply ``signals`` and ``max_satellites`` to a forwarded MSM."""
        keep = self.config.signals.get(header.constellation)
        cap = self.config.max_satellites.get(header.constellation)
        if keep is None and cap is None:
            return Decision(True, "forwarded", frame)
        message = parse_msm(frame.raw)
        if message is None:
            return Decision(True, "forwarded", frame, unshaped=True)
        reduced = reduce_msm(message, keep, cap)
        if reduced is message:
            return Decision(True, "forwarded", frame)
        satellites = len(message.satellites) - len(reduced.satellites)
        cells = len(message.cell_data) - len(reduced.cell_data)
        if not reduced.cell_data:
            return Decision(
                False, "empty", removed_satellites=satellites, removed_cells=cells
            )
        rewritten = replace(frame, raw=encode_msm(reduced))
        return Decision(
            True,
            "forwarded",
            rewritten,
            removed_satellites=satellites,
            removed_cells=cells,
        )

    def _keep_epoch_end(
        self, frame: RtcmFrame, header: MsmHeader, decision: Decision
    ) -> Decision:
        """Never drop the mark that an epoch is complete.

        Dropping the MSM whose multiple-message bit is clear, whatever the
        reason (a thinning option, or a type the preset does not forward such
        as an MSM7 or QZSS MSM sent last), would leave the rover and the
        robot waiting for an epoch that does not end.  If an earlier MSM of
        the same epoch went out with the bit set, an MSM without satellites
        goes out instead, header unchanged.
        The decision names that earlier frame so a caller that still holds
        it can clear its bit instead.
        """
        epoch = (header.station_id, gps_time_of_day_ms(header))
        if decision.forward:
            is_open = header.multiple_message
            self._open_epoch = epoch if is_open else None
            self._open_frame = decision.frame if is_open else None
        elif not header.multiple_message and epoch == self._open_epoch:
            closes, self._open_epoch, self._open_frame = self._open_frame, None, None
            mark = replace(frame, raw=empty_msm(frame.raw))
            return replace(
                decision,
                forward=True,
                reason="epoch_end",
                frame=mark,
                closes=closes,
                dropped_as=decision.reason,
            )
        return decision

    def fallback_constellations(self, now: float) -> list[str]:
        """Constellations currently served by MSM7 instead of MSM4."""
        horizon = max(self.config.msm7_fallback_after_s, 1.0)
        return sorted(
            c
            for c, active in self._fallback_active.items()
            if active and now - self._last_msm7_served.get(c, -math.inf) <= horizon
        )

    def apply(self, frames: list[RtcmFrame]) -> list[RtcmFrame]:
        """Filter a whole stream (used by offline tools).

        Every end mark is sent as an empty MSM, the most a live base sends.
        """
        return [d.frame for d in map(self.decide, frames) if d.forward]


def _thinning_details(config: FilterConfig) -> dict[str, object]:
    """The configured thinning options, as ``/healthz`` reports them."""
    details: dict[str, object] = {}
    if config.epoch_interval_s is not None:
        details["epoch_interval_s"] = config.epoch_interval_s
    if config.constellations is not None:
        details["constellations"] = sorted(config.constellations)
    if config.signals:
        details["signals"] = {c: sorted(ids) for c, ids in config.signals.items()}
    if config.max_satellites:
        details["max_satellites"] = dict(config.max_satellites)
    return details


class IngressProcessor:
    """Filter, epoch tracking and metrics for ``BaseService.ingest``."""

    #: A source that keeps sending while the filter forwards nothing for this
    #: long (plus ``epoch_interval_s``) is reported as starved: health degrades
    #: instead of staying ``ok``.  With epoch or content thinning configured,
    #: MSMs arriving while no observation goes out count as starved too.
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
        self._thinned = config.enabled and (
            config.epoch_interval_s is not None or config.thins_content
        )
        self.starved_after_s = self.STARVED_AFTER_S + (config.epoch_interval_s or 0.0)
        self._thinning_details = _thinning_details(config)
        self._forget_activity()
        self._rate: deque[tuple[float, int]] = deque()
        metrics.set("rtcm_filter_enabled", int(config.enabled))
        metrics.set("rtcm_filter_fallback_active", 0)
        self._publish_state(0.0)

    def _forget_activity(self) -> None:
        self._first_admit_at: float | None = None
        self._last_admit_at: float | None = None
        self._last_forward_at: float | None = None
        self._first_msm_at: float | None = None
        self._last_msm_at: float | None = None
        self._last_observation_at: float | None = None

    def admit(
        self, frame: RtcmFrame, queued: MutableSequence[RtcmFrame] | None = None
    ) -> RtcmFrame | None:
        """Observe one source frame; return the frame to forward, or ``None``.

        The returned frame is ``frame`` itself unless the filter rewrote it.
        ``queued`` holds frames returned earlier and not yet sent.  When the
        frame that should carry an epoch's end mark is still among them, its
        multiple-message bit is cleared in place and nothing extra is sent.
        """
        now = frame.received_at
        for burst in self.epochs.observe(frame):
            self._record_burst(burst)
        if (
            self._thinned
            and self._last_admit_at is not None
            and now - self._last_admit_at >= self.STARVED_AFTER_S
        ):
            # The source was silent, not filtered: a first frame that falls
            # off the grid must not count the pause against the filter.
            self._forget_activity()
        if self._first_admit_at is None:
            self._first_admit_at = now
        self._last_admit_at = now
        if not self.config.enabled:
            self.forwarded_frames += 1
            self._last_forward_at = now
            return frame
        is_msm = msm_constellation_level(frame.message_type) is not None
        if is_msm:
            if self._first_msm_at is None:
                self._first_msm_at = now
            self._last_msm_at = now
        decision = self.filter.decide(frame)
        if decision.closes is not None and queued is not None:
            decision = self._close_in_queue(decision, queued)
        kind = "forwarded" if decision.forward else "dropped"
        self.metrics.add(f"rtcm_filter_{kind}_type_{frame.message_type}")
        self.metrics.add(f"rtcm_filter_{kind}_frames")
        if decision.forward:
            self.forwarded_frames += 1
            self._last_forward_at = now
            if is_msm and decision.reason == "forwarded":
                self._last_observation_at = now
            size = len(decision.frame.raw)
            self.metrics.add("rtcm_filter_forwarded_bytes", size)
            self._rate.append((now, size))
        else:
            self.metrics.add(f"rtcm_filter_dropped_{decision.reason}")
            self.metrics.add("rtcm_filter_dropped_bytes", len(frame.raw))
        self._record_thinning(frame, decision)
        self._publish_state(now)
        return decision.frame if decision.forward else None

    def _close_in_queue(
        self, decision: Decision, queued: MutableSequence[RtcmFrame]
    ) -> Decision:
        for index in range(len(queued) - 1, -1, -1):
            if queued[index] is decision.closes:
                queued[index] = replace(
                    decision.closes,
                    raw=with_multiple_message(decision.closes.raw, False),
                )
                self.metrics.add("rtcm_filter_epoch_end_bits_cleared")
                return replace(
                    decision,
                    forward=False,
                    reason=decision.dropped_as,
                    frame=None,
                    closes=None,
                )
        return decision

    def _record_thinning(self, frame: RtcmFrame, decision: Decision) -> None:
        if decision.new_decimated_epoch:
            self.metrics.add("rtcm_filter_decimated_epochs")
        if decision.reason == "epoch_end":
            self.metrics.add("rtcm_filter_epoch_end_frames")
        elif decision.forward and decision.frame is not frame:
            self.metrics.add("rtcm_filter_reencoded_frames")
        if decision.removed_satellites:
            self.metrics.add(
                "rtcm_filter_dropped_satellites", decision.removed_satellites
            )
        if decision.removed_cells:
            self.metrics.add("rtcm_filter_dropped_cells", decision.removed_cells)
        if decision.unshaped:
            self.metrics.add("rtcm_filter_unshaped_frames")

    def reset(self) -> None:
        """Forget per-source state after the RTCM source reconnects."""
        self.filter = RtcmFilter(self.config)
        self.epochs = EpochTracker()
        self._forget_activity()
        self._rate.clear()

    def starved(self, now: float) -> bool:
        """True while the source is active but nothing has been forwarded."""
        if self._held_back(
            self._first_admit_at, self._last_admit_at, self._last_forward_at, now
        ):
            return True
        return self._thinned and self._held_back(
            self._first_msm_at, self._last_msm_at, self._last_observation_at, now
        )

    def _held_back(
        self,
        first_in: float | None,
        last_in: float | None,
        last_out: float | None,
        now: float,
    ) -> bool:
        if first_in is None or last_in is None:
            return False
        if now - last_in >= self.STARVED_AFTER_S:
            return False  # the source is idle, not filtered away
        since = first_in if last_out is None else last_out
        return now - since >= self.starved_after_s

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
                **self._thinning_details,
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
                "the RTCM source is active but "
                + ("no MSM observation" if self._thinned else "nothing")
                + f" was forwarded for {self.starved_after_s:g} s; check the "
                "receiver's message types (preset msm4 forwards MSM4, or MSM7 as "
                "fallback, and drops MSM5/MSM6 and ephemerides)"
                + (
                    " and that epoch_interval_s, constellations and signals "
                    "match what it sends"
                    if self._thinned
                    else ""
                )
            )
            if starved
            else None,
        )
