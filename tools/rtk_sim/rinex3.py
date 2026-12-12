"""Filter, decimate and thin RINEX 3 (and 4) observation files (stdlib only).

The base-station file is reshaped to what a sparse correction link would
deliver, and the rover file to the signals a mass-market rover tracks:

- **Signals.** Per constellation and band, keep one tracking code per
  satellite, chosen from a priority list. Doppler can be dropped, as in MSM4.
- **Constellations.** Keep only the listed systems.
- **Satellite cap.** Per constellation and epoch, keep the N satellites with
  the strongest carrier-to-noise density on the first band ("cnr"), or keep
  the previous selection while its satellites stay in view and within a
  margin of the strongest ones ("sticky").
- **Interval.** Keep epochs whose GPS time is a multiple of the interval.
- **Loss.** Drop whole epochs at random, in Gilbert-Elliott bursts, or drop
  each constellation's packet independently.

Observation values are copied verbatim; only columns, satellites and epochs
are removed. Special-event records (epoch flags 2-6) are dropped.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import random
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

UTC = _dt.timezone.utc  # GPS time is handled as a plain time scale
GPS_EPOCH = _dt.datetime(1980, 1, 6, tzinfo=UTC)
FIELD = 16  # width of one observation field: F14.3, LLI, signal strength
EpochTime = tuple[int, int, int, int, int, float]

# Per system and band: tracking-code attributes in order of preference.
# "f9p": what a u-blox ZED-F9P tracks (GPS L1C/A+L2C, Galileo E1+E5b,
# BeiDou B1I+B2I, GLONASS G1+G2 C/A). BeiDou-3 satellites broadcast B2b
# rather than B2I on 1207.14 MHz; "dual" accepts it so that they stay dual
# frequency, as on receivers that track B2b (for example the Unicore UM98x).
SIGNAL_SETS: dict[str, dict[str, dict[str, str]]] = {
    "f9p": {
        "G": {"1": "C", "2": "LXS"},
        "E": {"1": "CXB", "7": "QXI"},
        "C": {"2": "I", "7": "I"},
        "R": {"1": "C", "2": "C"},
    },
    "dual": {
        "G": {"1": "C", "2": "LXS"},
        "E": {"1": "CXB", "7": "QXI"},
        "C": {"2": "I", "7": "IDZX"},
        "R": {"1": "C", "2": "CP"},
    },
    "single": {
        "G": {"1": "C"},
        "E": {"1": "CXB"},
        "C": {"2": "I"},
        "R": {"1": "C"},
    },
}


@dataclass
class Epoch:
    """One observation epoch: time, flag, receiver clock text and satellites."""

    time: float  # seconds since the GPS epoch (no leap seconds involved)
    ymdhms: EpochTime
    flag: int
    clock: str
    sats: dict[str, list[str]]  # satellite id -> fields in header order


@dataclass
class Header:
    lines: list[str]  # all header lines except obs types and END OF HEADER
    obs_types: dict[str, list[str]] = field(default_factory=dict)
    version: str = ""


def gps_seconds(
    year: int, month: int, day: int, hour: int, minute: int, sec: float
) -> float:
    delta = _dt.datetime(year, month, day, hour, minute, tzinfo=UTC) - GPS_EPOCH
    return delta.days * 86400.0 + delta.seconds + sec


def _label(line: str) -> str:
    return line[60:].strip()


def parse_header(lines: Iterator[str]) -> Header:
    header = Header(lines=[])
    pending_sys = ""
    pending_count = 0
    for raw in lines:
        line = raw.rstrip("\r\n")
        label = _label(line)
        if label == "END OF HEADER":
            break
        if label == "RINEX VERSION / TYPE":
            header.version = line[:9].strip()
            # RINEX 4 observation records are the same as in RINEX 3
            if not header.version.startswith(("3", "4")):
                raise ValueError(f"not a RINEX 3 or 4 file (version {header.version})")
        if label == "SYS / # / OBS TYPES":
            if line[0] != " ":
                pending_sys = line[0]
                pending_count = int(line[3:6])
                header.obs_types[pending_sys] = []
            types = line[7:60].split()
            header.obs_types[pending_sys].extend(types)
            continue
        header.lines.append(line)
    else:
        raise ValueError("RINEX header without END OF HEADER")
    if pending_sys and len(header.obs_types[pending_sys]) != pending_count:
        raise ValueError(f"obs type count mismatch for system {pending_sys}")
    return header


def parse_epoch_line(line: str) -> tuple[EpochTime | None, int, int, str]:
    """Return (time, flag, record count, clock text) of an epoch record.

    Special-event records (flags 2-5) may leave the time blank; their time
    is then None.
    """
    if not line.startswith(">"):
        raise ValueError(f"expected epoch record, got {line[:20]!r}")
    flag = int(line[31:32].strip() or 0)
    count = int(line[32:35].strip() or 0)
    clock = line[35:].rstrip()
    if flag > 1 and not line[2:29].strip():
        return None, flag, count, clock
    year = int(line[2:6])
    month = int(line[7:9])
    day = int(line[10:12])
    hour = int(line[13:15])
    minute = int(line[16:18])
    sec = float(line[18:29])
    return (year, month, day, hour, minute, sec), flag, count, clock


def read_epochs(lines: Iterator[str], header: Header) -> Iterator[Epoch]:
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        ymdhms, flag, count, clock = parse_epoch_line(line)
        records = [next(lines).rstrip("\r\n") for _ in range(count)]
        if flag > 1 or ymdhms is None:
            continue  # special events and cycle-slip records
        sats: dict[str, list[str]] = {}
        for record in records:
            sat = record[:3].replace(" ", "0")
            types = header.obs_types.get(sat[0])
            if types is None:
                continue
            body = record[3:].ljust(FIELD * len(types))
            sats[sat] = [body[i * FIELD : (i + 1) * FIELD] for i in range(len(types))]
        yield Epoch(gps_seconds(*ymdhms), ymdhms, flag, clock, sats)


def read_rinex(path: Path) -> tuple[Header, Iterator[Epoch]]:
    handle = path.open("r", encoding="ascii", errors="replace")
    lines = iter(handle)
    try:
        header = parse_header(lines)
    except Exception:
        handle.close()
        raise

    def epochs() -> Iterator[Epoch]:
        try:
            yield from read_epochs(lines, header)
        finally:
            handle.close()

    return header, epochs()


def format_obs_types(obs_types: dict[str, list[str]]) -> list[str]:
    out = []
    for sys_id, types in obs_types.items():
        for start in range(0, max(len(types), 1), 13):
            chunk = types[start : start + 13]
            lead = f"{sys_id}  {len(types):3d}" if start == 0 else " " * 6
            body = lead + "".join(f" {t:>3}" for t in chunk)
            out.append(f"{body:<60}SYS / # / OBS TYPES")
    return out


def format_epoch(epoch: Epoch, types: dict[str, list[str]]) -> list[str]:
    year, month, day, hour, minute, sec = epoch.ymdhms
    head = (
        f"> {year:4d} {month:02d} {day:02d} {hour:02d} {minute:02d}"
        f"{sec:11.7f}  {epoch.flag:d}{len(epoch.sats):3d}{epoch.clock}"
    )
    out = [head.rstrip()]
    for sat, fields in epoch.sats.items():
        out.append((sat + "".join(fields)).rstrip())
    return out


def write_rinex(
    path: Path,
    header: Header,
    obs_types: dict[str, list[str]],
    epochs: Iterable[Epoch],
    interval: float | None = None,
) -> int:
    dropped = ("# OF SATELLITES", "PRN / # OF OBS")
    count = 0
    with path.open("w", encoding="ascii") as out:
        type_lines = format_obs_types(obs_types)
        for line in header.lines:
            label = _label(line)
            if label in dropped:
                continue
            if label == "INTERVAL" and interval is not None:
                line = f"{interval:10.3f}{'':50}INTERVAL"
            out.write(line + "\n")
        for line in type_lines:
            out.write(line + "\n")
        out.write(f"{'':60}END OF HEADER\n")
        for epoch in epochs:
            for line in format_epoch(epoch, obs_types):
                out.write(line + "\n")
            count += 1
    return count


# ---------------------------------------------------------------------------
# Signal selection


@dataclass
class SignalPlan:
    """Which input columns feed which output columns, per system."""

    out_types: dict[str, list[str]]
    # per system: list of (band, [(attribute, {kind: input index})]) in priority order
    bands: dict[str, list[tuple[str, list[tuple[str, dict[str, int]]]]]]
    kinds: str


def plan_signals(
    header: Header, signal_set: str, systems: str, kinds: str = "CLDS"
) -> SignalPlan:
    spec = SIGNAL_SETS[signal_set]
    out_types: dict[str, list[str]] = {}
    bands: dict[str, list[tuple[str, list[tuple[str, dict[str, int]]]]]] = {}
    for sys_id in systems:
        types = header.obs_types.get(sys_id)
        if not types or sys_id not in spec:
            continue
        index = {t: i for i, t in enumerate(types)}
        sys_out: list[str] = []
        sys_bands = []
        for band, attributes in spec[sys_id].items():
            options = []
            for attr in attributes:
                cols = {
                    k: index[f"{k}{band}{attr}"]
                    for k in kinds
                    if f"{k}{band}{attr}" in index
                }
                if "L" in cols and "C" in cols:
                    options.append((attr, cols))
            if options:
                sys_bands.append((band, options))
                sys_out.extend(f"{k}{band}" for k in kinds)
        if sys_bands:
            out_types[sys_id] = sys_out
            bands[sys_id] = sys_bands
    return SignalPlan(out_types, bands, kinds)


def output_types(
    plan: SignalPlan, chosen_attr: dict[str, dict[str, str]]
) -> dict[str, list[str]]:
    """Header obs types: one code per band, the attribute used most often."""
    result = {}
    for sys_id, sys_bands in plan.bands.items():
        types = []
        for band, options in sys_bands:
            attr = chosen_attr.get(sys_id, {}).get(band, options[0][0])
            types.extend(f"{k}{band}{attr}" for k in plan.kinds)
        result[sys_id] = types
    return result


def select_signals(epoch: Epoch, plan: SignalPlan) -> Epoch:
    """Keep, per satellite and band, the first tracked code in priority order.

    The output column for a band holds whichever code was chosen for that
    satellite; RTKLIB pairs base and rover by carrier frequency, so the code
    attribute in the header does not need to match the satellite's.
    """
    blank = " " * FIELD
    sats: dict[str, list[str]] = {}
    for sat, fields in epoch.sats.items():
        sys_bands = plan.bands.get(sat[0])
        if not sys_bands:
            continue
        out: list[str] = []
        have_phase = False
        for _band, options in sys_bands:
            picked = None
            for _attr, cols in options:
                if fields[cols["L"]][:14].strip():
                    picked = cols
                    break
            for kind in plan.kinds:
                if picked is not None and kind in picked:
                    out.append(fields[picked[kind]])
                else:
                    out.append(blank)
            have_phase = have_phase or picked is not None
        if have_phase:
            sats[sat] = out
    return Epoch(epoch.time, epoch.ymdhms, epoch.flag, epoch.clock, sats)


# ---------------------------------------------------------------------------
# Satellite caps


def _cnr(fields: list[str], types: list[str]) -> float:
    """Carrier-to-noise density on the first band that has one, else 0."""
    for i, t in enumerate(types):
        if t.startswith("S"):
            text = fields[i][:14].strip()
            if text:
                try:
                    return float(text)
                except ValueError:
                    return 0.0
    return 0.0


class SatelliteCap:
    """Keep at most ``limit`` satellites per constellation and epoch."""

    def __init__(self, limit: int, mode: str = "cnr", margin_db: float = 3.0):
        if mode not in ("cnr", "sticky"):
            raise ValueError(f"unknown cap mode {mode}")
        self.limit = limit
        self.mode = mode
        self.margin = margin_db
        self.previous: dict[str, list[str]] = {}

    def apply(self, epoch: Epoch, types: dict[str, list[str]]) -> Epoch:
        by_sys: dict[str, list[tuple[float, str]]] = {}
        for sat, fields in epoch.sats.items():
            by_sys.setdefault(sat[0], []).append((_cnr(fields, types[sat[0]]), sat))
        keep: set[str] = set()
        for sys_id, entries in by_sys.items():
            entries.sort(key=lambda item: (-item[0], item[1]))
            if self.mode == "cnr" or sys_id not in self.previous:
                chosen = [sat for _, sat in entries[: self.limit]]
            else:
                chosen = self._sticky(sys_id, entries)
            self.previous[sys_id] = chosen
            keep.update(chosen)
        sats = {sat: fields for sat, fields in epoch.sats.items() if sat in keep}
        return Epoch(epoch.time, epoch.ymdhms, epoch.flag, epoch.clock, sats)

    def _sticky(self, sys_id: str, entries: list[tuple[float, str]]) -> list[str]:
        cnr = {sat: value for value, sat in entries}
        ranked = [sat for _, sat in entries]
        if len(ranked) <= self.limit:
            return ranked
        threshold = entries[self.limit - 1][0]
        kept = [
            sat
            for sat in self.previous[sys_id]
            if sat in cnr and cnr[sat] >= threshold - self.margin
        ]
        kept = kept[: self.limit]
        for sat in ranked:
            if len(kept) >= self.limit:
                break
            if sat not in kept:
                kept.append(sat)
        return sorted(kept, key=lambda sat: (-cnr[sat], sat))


# ---------------------------------------------------------------------------
# Epoch thinning


def keep_interval(time: float, interval: float, tolerance: float = 0.05) -> bool:
    if interval <= 1.0:
        return True
    rounded = round(time)
    if abs(time - rounded) > tolerance:
        return False
    return rounded % round(interval) == 0


class LossModel:
    """Decide which correction epochs (or packets) are lost.

    - ``none``: nothing lost.
    - ``random``: each epoch lost independently with probability ``rate``.
    - ``burst``: two-state Gilbert-Elliott chain with average loss ``rate``
      and mean burst length ``burst`` epochs; every epoch in the bad state
      is lost.
    - ``per-system``: each constellation's packet lost independently with
      probability ``rate`` (one packet per constellation and epoch).
    """

    def __init__(
        self, kind: str = "none", rate: float = 0.0, burst: float = 1.0, seed: int = 1
    ):
        if kind not in ("none", "random", "burst", "per-system"):
            raise ValueError(f"unknown loss model {kind}")
        if not 0.0 <= rate < 1.0:
            raise ValueError("loss rate must be in [0, 1)")
        self.kind = kind
        self.rate = rate
        self.rng = random.Random(seed)
        self.bad = False
        if kind == "burst":
            if burst < 1.0:
                raise ValueError("mean burst length must be at least 1 epoch")
            self.p_recover = 1.0 / burst
            self.p_enter = rate * self.p_recover / (1.0 - rate)
            if self.p_enter > 1.0:
                raise ValueError("loss rate too high for that burst length")

    def apply(self, epoch: Epoch) -> Epoch | None:
        if self.kind == "none" or self.rate == 0.0:
            return epoch
        if self.kind == "random":
            return None if self.rng.random() < self.rate else epoch
        if self.kind == "burst":
            if self.bad:
                self.bad = self.rng.random() >= self.p_recover
            else:
                self.bad = self.rng.random() < self.p_enter
            return None if self.bad else epoch
        lost = {
            sys_id
            for sys_id in sorted({sat[0] for sat in epoch.sats})
            if self.rng.random() < self.rate
        }
        sats = {sat: fields for sat, fields in epoch.sats.items() if sat[0] not in lost}
        if not sats:
            return None
        return Epoch(epoch.time, epoch.ymdhms, epoch.flag, epoch.clock, sats)


@dataclass
class FilterSpec:
    signal_set: str = "dual"
    systems: str = "GREC"
    kinds: str = "CLDS"
    cap: int = 0
    cap_mode: str = "cnr"
    interval: float = 1.0
    loss: str = "none"
    loss_rate: float = 0.0
    burst: float = 1.0
    seed: int = 1
    start: float | None = None  # GPS seconds, inclusive
    end: float | None = None  # GPS seconds, inclusive


def filter_epochs(
    header: Header, epochs: Iterable[Epoch], spec: FilterSpec
) -> tuple[dict[str, list[str]], Iterator[Epoch]]:
    plan = plan_signals(header, spec.signal_set, spec.systems, spec.kinds)
    cap = SatelliteCap(spec.cap, spec.cap_mode) if spec.cap > 0 else None
    loss = LossModel(spec.loss, spec.loss_rate, spec.burst, spec.seed)
    types = output_types(plan, {})

    def run() -> Iterator[Epoch]:
        for epoch in epochs:
            if spec.start is not None and epoch.time < spec.start - 1e-3:
                continue
            if spec.end is not None and epoch.time > spec.end + 1e-3:
                break
            if not keep_interval(epoch.time, spec.interval):
                continue
            epoch = select_signals(epoch, plan)
            if cap is not None:
                epoch = cap.apply(epoch, types)
            kept = loss.apply(epoch)
            if kept is None or not kept.sats:
                continue
            yield kept

    return types, run()


def filter_file(src: Path, dst: Path, spec: FilterSpec) -> int:
    header, epochs = read_rinex(src)
    types, out = filter_epochs(header, epochs, spec)
    interval = spec.interval if spec.interval > 1.0 else None
    return write_rinex(dst, header, types, out, interval)


def epoch_times(path: Path) -> list[float]:
    """GPS seconds of every epoch record in a RINEX 3 observation file."""
    times = []
    with path.open("r", encoding="ascii", errors="replace") as handle:
        in_header = True
        for line in handle:
            if in_header:
                in_header = _label(line) != "END OF HEADER"
                continue
            if line.startswith(">"):
                ymdhms, flag, _count, _clock = parse_epoch_line(line.rstrip("\r\n"))
                if flag <= 1 and ymdhms is not None:
                    times.append(gps_seconds(*ymdhms))
    return times


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Filter a RINEX 3 observation file.")
    parser.add_argument("src", type=Path)
    parser.add_argument("dst", type=Path)
    parser.add_argument("--signals", default="dual", choices=sorted(SIGNAL_SETS))
    parser.add_argument(
        "--systems", default="GREC", help="constellation letters, e.g. GEC"
    )
    parser.add_argument(
        "--kinds", default="CLDS", help="observation kinds to keep; CLS mimics MSM4"
    )
    parser.add_argument(
        "--cap", type=int, default=0, help="satellites per constellation (0: no cap)"
    )
    parser.add_argument("--cap-mode", default="cnr", choices=("cnr", "sticky"))
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument(
        "--loss", default="none", choices=("none", "random", "burst", "per-system")
    )
    parser.add_argument("--loss-rate", type=float, default=0.0)
    parser.add_argument(
        "--burst", type=float, default=1.0, help="mean burst length in epochs"
    )
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args(argv)
    spec = FilterSpec(
        signal_set=args.signals,
        systems=args.systems,
        kinds=args.kinds,
        cap=args.cap,
        cap_mode=args.cap_mode,
        interval=args.interval,
        loss=args.loss,
        loss_rate=args.loss_rate,
        burst=args.burst,
        seed=args.seed,
    )
    count = filter_file(args.src, args.dst, spec)
    print(f"{count} epochs written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
