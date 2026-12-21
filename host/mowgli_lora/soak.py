"""Long-duration soak: replay an RTCM capture through the real base and robot
services over two attached modems and write a deterministic JSON report.

The measuring logic (:class:`SoakRecorder`) is pure: it only sees source frames,
delivered frames and timestamps, so it is tested with fakes.  The hardware
runner (:func:`main`) needs two modems and refuses to go beyond the legacy
30 s / 1 Hz limits unless the modems report a profile without an airtime budget
(2, 3 or 5).

Both modems must be attached to the machine running this command, because
latency and correction age are measured with a single clock.  Synthetic input
is transport-valid only and must never be described as real corrections.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tools.lora_usb import profiles
from tools.lora_usb.application import synthetic_epoch

from .config import ModemConfig, ServiceConfig
from .metrics import Metrics
from .rtcm import msm_constellation_level
from .rtcm_filter import FilterConfig

LEGACY_MAX_DURATION_S = 30.0
LEGACY_MAX_RATE_HZ = 1.0

#: Default acceptance criteria; override on the command line.
DEFAULT_CRITERIA = {
    "min_delivery_ratio": 0.99,
    "max_loss_burst_frames": 5,
    "max_latency_p99_ms": 1000.0,
    "max_hard_errors": 0,
}


class SoakError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Profile gating
# ---------------------------------------------------------------------------


def check_limits(
    profile_id: int,
    duration_s: float,
    rate_hz: float | None,
    speed: float,
    allow_legacy: bool = False,
) -> None:
    """Raise ``SoakError`` if this profile may not run this soak."""
    if not math.isfinite(duration_s) or duration_s <= 0:
        raise SoakError("--duration-s is required and must be positive")
    if profile_id in profiles.UNLIMITED_PROFILE_IDS:
        return
    if profile_id in profiles.DUTY_LIMITED_PROFILE_IDS:
        raise SoakError(
            f"modem reports profile {profile_id} ({profiles.describe(profile_id)}); "
            "its airtime governor refuses sends beyond the duty-cycle budget and "
            "sends nothing for an hour after a reset, so the soak needs a band-P "
            "build"
        )
    if profile_id == profiles.LEGACY_PROFILE_ID:
        if not allow_legacy:
            raise SoakError(
                "modem reports legacy profile 1 (868.3 MHz bench profile); flash "
                "the band-P image, or pass --allow-legacy-profile for a short "
                f"bench run (limit {LEGACY_MAX_DURATION_S:g} s)"
            )
        if duration_s > LEGACY_MAX_DURATION_S:
            raise SoakError(
                "legacy profile 1 (868.3 MHz bench profile): duration limited to "
                f"{LEGACY_MAX_DURATION_S:g} s; flash the band-P image for a soak"
            )
        if rate_hz is not None and rate_hz > LEGACY_MAX_RATE_HZ:
            raise SoakError("legacy profile 1: synthetic rate limited to 1 Hz")
        if speed > 1.0:
            raise SoakError("legacy profile 1: replay speed limited to 1.0")
        return
    raise SoakError(f"refusing to run on unknown profile_id {profile_id}")


# ---------------------------------------------------------------------------
# Bounded histogram
# ---------------------------------------------------------------------------


class Histogram:
    """Fixed-width histogram: bounded memory, deterministic percentiles."""

    def __init__(self, bin_s: float, max_s: float) -> None:
        self.bin_s = bin_s
        self.bins = [0] * (int(max_s / bin_s) + 1)
        self.count = 0
        self.total = 0.0
        self.maximum = 0.0

    def add(self, value_s: float) -> None:
        value_s = max(0.0, value_s)
        self.bins[min(int(value_s / self.bin_s), len(self.bins) - 1)] += 1
        self.count += 1
        self.total += value_s
        self.maximum = max(self.maximum, value_s)

    def percentile(self, q: float) -> float | None:
        """Nearest rank; returns the centre of the bin holding that rank."""
        if not self.count:
            return None
        rank = max(1, math.ceil(q / 100.0 * self.count))
        seen = 0
        for index, size in enumerate(self.bins):
            seen += size
            if seen >= rank:
                return (index + 0.5) * self.bin_s
        return self.maximum

    def summary_ms(self) -> dict[str, float | int | None]:
        def ms(value: float | None) -> float | None:
            return None if value is None else round(value * 1000, 2)

        return {
            "samples": self.count,
            "mean": ms(self.total / self.count) if self.count else None,
            "p50": ms(self.percentile(50)),
            "p90": ms(self.percentile(90)),
            "p95": ms(self.percentile(95)),
            "p99": ms(self.percentile(99)),
            "max": ms(self.maximum) if self.count else None,
        }


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Entry:
    raw: bytes
    message_type: int
    t_in: float
    epoch: int
    status: str | None = None  # "delivered" or "lost"


@dataclass(slots=True)
class _EpochAcc:
    admitted: Counter
    delivered: Counter


class SoakRecorder:
    """Match delivered frames to admitted source frames and aggregate results.

    A delivered frame is matched to the oldest unresolved admitted frame with
    identical bytes.  An admitted frame that is still unmatched after
    ``match_age_s`` is lost; the RTCM transport discards anything older than
    about a second, so a looped capture cannot be confused with its own repeat.
    Source frames are grouped into epochs by a gap of more than ``epoch_gap_s``
    between consecutive source frames.
    """

    def __init__(
        self,
        match_age_s: float = 5.0,
        epoch_gap_s: float = 0.5,
        age_sample_s: float = 1.0,
    ) -> None:
        self.match_age_s, self.epoch_gap_s = match_age_s, epoch_gap_s
        self.age_sample_s = age_sample_s
        self.entries: deque[_Entry] = deque()
        self.by_raw: dict[bytes, deque[_Entry]] = {}
        self.latency = Histogram(0.001, 10.0)
        self.correction_age = Histogram(0.010, 60.0)
        self.source_frames = 0
        self.source_bytes = 0
        self.admitted = Counter[int]()
        self.filtered_out = Counter[int]()
        self.delivered = Counter[int]()
        self.lost = Counter[int]()
        self.delivered_bytes = 0
        self.unexpected_outputs = 0
        self.loss_bursts = Counter[int]()
        self._run = 0
        self._epoch = 0
        self._last_source_t: float | None = None
        self._epochs: dict[int, _EpochAcc] = {}
        self._closed_through = 0
        self.epochs_total = 0
        self.epochs_complete = 0
        self.type_epochs = Counter[int]()
        self.type_epochs_complete = Counter[int]()
        self._last_msm_source_t: float | None = None
        self._next_sample: float | None = None
        self.queue_peak = {"frames": 0, "fragments": 0}
        self.first_t: float | None = None
        self.last_t: float | None = None

    # -- inputs -------------------------------------------------------------

    def on_source(self, raw: bytes, now: float, admitted: bool) -> None:
        message_type = int.from_bytes(raw[3:5], "big") >> 4
        if self.first_t is None:
            self.first_t = now
        self.last_t = now
        if self._last_source_t is None or now - self._last_source_t > self.epoch_gap_s:
            self._epoch += 1
        self._last_source_t = now
        self.source_frames += 1
        self.source_bytes += len(raw)
        if not admitted:
            self.filtered_out[message_type] += 1
            return
        self.admitted[message_type] += 1
        entry = _Entry(raw, message_type, now, self._epoch)
        self.entries.append(entry)
        self.by_raw.setdefault(raw, deque()).append(entry)
        acc = self._epochs.setdefault(self._epoch, _EpochAcc(Counter(), Counter()))
        acc.admitted[message_type] += 1

    def on_output(self, raw: bytes, now: float) -> None:
        self.last_t = now
        self.expire(now)
        pending = self.by_raw.get(raw)
        if not pending:
            self.unexpected_outputs += 1
            return
        entry = pending.popleft()
        if not pending:
            del self.by_raw[raw]
        entry.status = "delivered"
        self.latency.add(now - entry.t_in)
        self.delivered_bytes += len(raw)
        if msm_constellation_level(entry.message_type) is not None:
            self._last_msm_source_t = max(self._last_msm_source_t or 0.0, entry.t_in)
        self._finalize_head()

    def expire(self, now: float) -> None:
        self._finalize_head()
        while self.entries and now - self.entries[0].t_in > self.match_age_s:
            head = self.entries[0]
            head.status = "lost"
            pending = self.by_raw[head.raw]
            pending.popleft()
            if not pending:
                del self.by_raw[head.raw]
            self._finalize_head()

    def tick(self, now: float) -> None:
        """Expire old frames and take the periodic correction-age sample."""
        self.last_t = now
        self.expire(now)
        if self._next_sample is None:
            self._next_sample = now
        if now >= self._next_sample:
            if self._last_msm_source_t is not None:
                self.correction_age.add(now - self._last_msm_source_t)
            while self._next_sample <= now:
                self._next_sample += self.age_sample_s

    def observe_queues(self, frames: int, fragments: int) -> None:
        self.queue_peak["frames"] = max(self.queue_peak["frames"], frames)
        self.queue_peak["fragments"] = max(self.queue_peak["fragments"], fragments)

    # -- aggregation --------------------------------------------------------

    def _finalize_head(self) -> None:
        while self.entries and self.entries[0].status is not None:
            entry = self.entries.popleft()
            acc = self._epochs[entry.epoch]
            self._close_epochs_before(entry.epoch)
            if entry.status == "lost":
                self.lost[entry.message_type] += 1
                self._run += 1
            else:
                self.delivered[entry.message_type] += 1
                acc.delivered[entry.message_type] += 1
                self._end_run()

    def _end_run(self) -> None:
        if self._run:
            self.loss_bursts[self._run] += 1
            self._run = 0

    def _close_epochs_before(self, epoch: int) -> None:
        for number in sorted(n for n in self._epochs if n < epoch):
            self._close_epoch(number)

    def _close_epoch(self, number: int) -> None:
        acc = self._epochs.pop(number)
        complete = True
        for message_type, count in acc.admitted.items():
            self.type_epochs[message_type] += 1
            if acc.delivered[message_type] == count:
                self.type_epochs_complete[message_type] += 1
            else:
                complete = False
        self.epochs_total += 1
        self.epochs_complete += int(complete)

    # -- report -------------------------------------------------------------

    def finish(self, now: float) -> None:
        """Resolve everything still pending (call once at the end)."""
        self.last_t = now
        self.expire(now + self.match_age_s + 1.0)
        self._end_run()
        for number in sorted(self._epochs):
            self._close_epoch(number)

    def report(self) -> dict:
        admitted = sum(self.admitted.values())
        delivered = sum(self.delivered.values())
        lost = sum(self.lost.values())
        bursts = sorted(self.loss_bursts.items())
        per_type = {}
        for message_type in sorted(set(self.admitted) | set(self.filtered_out)):
            epochs = self.type_epochs[message_type]
            per_type[str(message_type)] = {
                "admitted": self.admitted[message_type],
                "delivered": self.delivered[message_type],
                "lost": self.lost[message_type],
                "filtered_out": self.filtered_out[message_type],
                "epochs_with_type": epochs,
                "epochs_complete": self.type_epochs_complete[message_type],
                "epoch_completeness": (
                    self.type_epochs_complete[message_type] / epochs if epochs else None
                ),
            }
        return {
            "source": {
                "frames": self.source_frames,
                "bytes": self.source_bytes,
                "admitted_frames": admitted,
                "filtered_out_frames": sum(self.filtered_out.values()),
            },
            "delivery": {
                "delivered": delivered,
                "lost": lost,
                "unresolved": len(self.entries),
                "unexpected_outputs": self.unexpected_outputs,
                "delivered_bytes": self.delivered_bytes,
                "delivery_ratio": delivered / admitted if admitted else None,
                "delivery_ratio_of_source": (
                    delivered / self.source_frames if self.source_frames else None
                ),
            },
            "loss_bursts": {
                "count": sum(self.loss_bursts.values()),
                "longest_frames": max(self.loss_bursts, default=0),
                "histogram": {str(length): n for length, n in bursts},
            },
            "epochs": {
                "total": self.epochs_total,
                "complete": self.epochs_complete,
                "completeness": (
                    self.epochs_complete / self.epochs_total
                    if self.epochs_total
                    else None
                ),
                "gap_s": self.epoch_gap_s,
            },
            "per_type": per_type,
            "latency_ms": self.latency.summary_ms(),
            "correction_age_ms": self.correction_age.summary_ms(),
            "queue_peak": dict(self.queue_peak),
        }


# ---------------------------------------------------------------------------
# Metrics -> errors, criteria
# ---------------------------------------------------------------------------

#: Counters whose non-zero value means the modem or USB path misbehaved.
HARD_ERROR_KEYS = (
    ("base", "modem_errors"),
    ("base", "usb_response_timeouts"),
    ("base", "rtcm_fragments_tx_failed"),
    ("base", "rtcm_fragments_tx_uncertain"),
    ("base", "modem_event_drops"),
    ("robot", "modem_errors"),
    ("robot", "modem_event_drops"),
    ("robot", "rtcm_reassembly_conflicts"),
)
DROP_KEYS = (
    "rtcm_frames_dropped_queue_full",
    "rtcm_frames_dropped_stale",
    "rtcm_fragments_dropped_stale",
    "rtcm_frames_dropped_source_reset",
    "rtcm_fragments_dropped_disconnected",
)


def error_report(base: dict, robot: dict) -> dict:
    sides = {"base": base, "robot": robot}
    hard = {f"{side}_{key}": sides[side].get(key, 0) for side, key in HARD_ERROR_KEYS}
    return {
        "hard_errors": hard,
        "hard_error_total": sum(hard.values()),
        "queue_drops": {key: base.get(key, 0) for key in DROP_KEYS},
        "robot_rejected_fragments": robot.get("rtcm_fragments_rejected", 0),
        "robot_reassembly_timeouts": robot.get("rtcm_reassembly_timeouts", 0),
        "base_usb_reconnects": base.get("usb_reconnects", 0),
        "robot_usb_reconnects": robot.get("usb_reconnects", 0),
    }


def evaluate(report: dict, criteria: dict) -> dict:
    ratio = report["delivery"]["delivery_ratio"]
    p99 = report["latency_ms"]["p99"]
    checks = {
        "delivery_ratio": ratio is not None and ratio >= criteria["min_delivery_ratio"],
        "loss_burst": report["loss_bursts"]["longest_frames"]
        <= criteria["max_loss_burst_frames"],
        "latency_p99": p99 is not None and p99 <= criteria["max_latency_p99_ms"],
        "hard_errors": report["errors"]["hard_error_total"]
        <= criteria["max_hard_errors"],
    }
    return {"criteria": dict(criteria), "checks": checks, "pass": all(checks.values())}


# ---------------------------------------------------------------------------
# Input schedules
# ---------------------------------------------------------------------------


class ReplaySchedule:
    """Loop an MLR1 recording forever at its recorded timing (scaled)."""

    def __init__(self, records: list[tuple[int, bytes]], speed: float = 1.0) -> None:
        if len(records) < 2:
            raise SoakError("recording needs at least two frames")
        origin = records[0][0]
        self.offsets = [(ts - origin) / 1e9 / speed for ts, _ in records]
        self.frames = [raw for _, raw in records]
        gaps = sorted(
            b - a
            for a, b in zip(self.offsets, self.offsets[1:], strict=False)
            if b - a >= 0.2 / speed
        )
        epoch_gap = gaps[len(gaps) // 2] if gaps else 1.0 / speed
        self.period = self.offsets[-1] + epoch_gap
        self.span = self.offsets[-1]
        self._loop = 0
        self._index = 0

    @property
    def loops_started(self) -> int:
        return self._loop + (1 if self._index else 0)

    def due(self, elapsed: float) -> list[bytes]:
        out = []
        while True:
            when = self._loop * self.period + self.offsets[self._index]
            if when > elapsed:
                return out
            out.append(self.frames[self._index])
            self._index += 1
            if self._index == len(self.frames):
                self._index, self._loop = 0, self._loop + 1


class SyntheticSchedule:
    """Transport-valid synthetic epochs at ``rate_hz`` (never real corrections)."""

    def __init__(self, rate_hz: float) -> None:
        if not math.isfinite(rate_hz) or rate_hz <= 0:
            raise SoakError("--rtcm-hz must be positive")
        self.rate_hz = rate_hz
        self.epoch = 0

    def due(self, elapsed: float) -> list[bytes]:
        out: list[bytes] = []
        while self.epoch / self.rate_hz <= elapsed:
            self.epoch += 1
            out.extend(synthetic_epoch(self.epoch))
        return out


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class RecordingOutput:
    """Stands in for the robot's TCP output and timestamps every frame."""

    def __init__(self, recorder: SoakRecorder, clock: Callable[[], float]) -> None:
        self.recorder, self.clock = recorder, clock

    def publish(self, raw: bytes) -> int:
        self.recorder.on_output(raw, self.clock())
        return 1

    def flush(self) -> None:
        return


def write_atomic(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def run_soak(
    base,
    robot,
    recorder: SoakRecorder,
    schedule,
    duration_s: float,
    *,
    base_metrics: Metrics,
    robot_metrics: Metrics,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    drain_s: float = 3.0,
    checkpoint: Callable[[dict], None] | None = None,
    checkpoint_s: float = 600.0,
    meta: dict | None = None,
    criteria: dict | None = None,
    stop: Callable[[], bool] = lambda: False,
) -> dict:
    criteria = criteria or DEFAULT_CRITERIA
    start = clock()
    next_checkpoint = start + checkpoint_s

    def build(final: bool) -> dict:
        report = recorder.report()
        report["errors"] = error_report(
            base_metrics.snapshot(), robot_metrics.snapshot()
        )
        report["final"] = final
        report["elapsed_s"] = round(clock() - start, 3)
        report.update(meta or {})
        report["evaluation"] = evaluate(report, criteria)
        report["pass"] = bool(final and report["evaluation"]["pass"])
        return report

    while not stop():
        now = clock()
        elapsed = now - start
        if elapsed < duration_s:
            for raw in schedule.due(elapsed):
                before = base.ingress.forwarded_frames
                base.ingest(raw, now)
                recorder.on_source(raw, now, base.ingress.forwarded_frames > before)
        base.step(now)
        robot.step(now)
        recorder.tick(clock())
        recorder.observe_queues(len(base.queue), len(base.fragments))
        if checkpoint is not None and now >= next_checkpoint:
            next_checkpoint = now + checkpoint_s
            checkpoint(build(False))
        if elapsed >= duration_s and (
            (base.idle and not recorder.entries) or elapsed >= duration_s + drain_s
        ):
            break
        sleep(0.001)
    recorder.finish(clock())
    return build(True)


def probe_profile_id(port: str) -> int:
    """Open the port briefly, read INFO.profile_id, close it again."""
    from tools.lora_usb.client import ModemClient

    client = ModemClient(port)
    try:
        client.hello()
        return profiles.profile_id_from_info(client.info)
    finally:
        client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay an RTCM capture through the real base and robot "
        "services on two attached modems and write a JSON soak report"
    )
    parser.add_argument("--base-port", required=True)
    parser.add_argument("--robot-port", required=True)
    parser.add_argument("--duration-s", type=float, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--recording", type=Path, help="MLR1 capture of a real base")
    source.add_argument(
        "--synthetic",
        action="store_true",
        help="transport-valid synthetic RTCM (not real corrections)",
    )
    parser.add_argument("--speed", type=float, default=1.0, help="recording speed")
    parser.add_argument("--rtcm-hz", type=float, default=1.0, help="synthetic rate")
    parser.add_argument(
        "--filter",
        choices=("none", "msm4"),
        help="base RTCM filter preset (default: msm4 for a recording, none "
        "for synthetic input)",
    )
    parser.add_argument("--no-msm7-fallback", action="store_true")
    parser.add_argument(
        "--allow-legacy-profile",
        action="store_true",
        help="permit a short bench run on legacy profile 1 (868.3 MHz)",
    )
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--checkpoint-s", type=float, default=600.0)
    parser.add_argument("--min-delivery-ratio", type=float)
    parser.add_argument("--max-loss-burst-frames", type=int)
    parser.add_argument("--max-latency-p99-ms", type=float)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not math.isfinite(args.speed) or args.speed <= 0:
        parser.error("--speed must be positive")
    if args.checkpoint_s <= 0:
        parser.error("--checkpoint-s must be positive")
    criteria = dict(DEFAULT_CRITERIA)
    for key in ("min_delivery_ratio", "max_loss_burst_frames", "max_latency_p99_ms"):
        if (value := getattr(args, key)) is not None:
            criteria[key] = value
    # Fail on an unusable duration before touching any hardware.
    if not math.isfinite(args.duration_s) or args.duration_s <= 0:
        parser.error("--duration-s must be positive")
    if args.recording:
        from .rtcm_tool import _records

        schedule = ReplaySchedule(list(_records(args.recording)), args.speed)
        rate_hz = None
    else:
        schedule = SyntheticSchedule(args.rtcm_hz)
        rate_hz = args.rtcm_hz
    profile_ids = {probe_profile_id(port) for port in (args.base_port, args.robot_port)}
    if len(profile_ids) != 1:
        parser.error(f"modems report different profiles: {sorted(profile_ids)}")
    profile_id = profile_ids.pop()
    try:
        check_limits(
            profile_id, args.duration_s, rate_hz, args.speed, args.allow_legacy_profile
        )
    except SoakError as exc:
        parser.error(str(exc))
    filter_name = args.filter or ("msm4" if args.recording else "none")
    filter_config = FilterConfig(filter_name, msm7_fallback=not args.no_msm7_fallback)

    from .modem import ModemTransport
    from .service import BaseService, RobotService

    base_metrics, robot_metrics = Metrics(), Metrics()
    base_transport = ModemTransport(args.base_port, base_metrics)
    robot_transport = ModemTransport(args.robot_port, robot_metrics)
    # Keep the profile check live for the whole run: a modem that reconnects
    # with other firmware must stop transmitting, not inherit the start-up
    # check made through a separate client.
    base_transport.allowed_profiles = frozenset({profile_id})
    robot_transport.allowed_profiles = frozenset({profile_id})
    recorder = SoakRecorder()
    base = BaseService(
        ServiceConfig("base", ModemConfig(args.base_port), rtcm_filter=filter_config),
        base_transport,
        base_metrics,
    )
    robot = RobotService(
        robot_transport, RecordingOutput(recorder, time.monotonic), robot_metrics
    )
    meta = {
        "mode": "physical-soak",
        "profile_id": profile_id,
        "profile": profiles.describe(profile_id),
        "duration_s": args.duration_s,
        "input": (
            {"kind": "recording", "name": args.recording.name, "speed": args.speed}
            if args.recording
            else {"kind": "synthetic", "rtcm_hz": args.rtcm_hz}
        ),
        "filter": {
            "preset": filter_name,
            "msm7_fallback": filter_config.msm7_fallback,
        },
    }
    try:
        report = run_soak(
            base,
            robot,
            recorder,
            schedule,
            args.duration_s,
            base_metrics=base_metrics,
            robot_metrics=robot_metrics,
            checkpoint=lambda partial: write_atomic(args.report, partial),
            checkpoint_s=args.checkpoint_s,
            meta=meta,
            criteria=criteria,
        )
    finally:
        base_transport.close()
        robot_transport.close()
    report["base_metrics"] = base_metrics.snapshot()
    report["robot_metrics"] = robot_metrics.snapshot()
    write_atomic(args.report, report)
    print(json.dumps({k: report[k] for k in ("delivery", "latency_ms", "pass")}))
    return 0 if report["pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
