"""Read RTKLIB solution files and compute RTK quality metrics.

Solution files must use ``out-solformat=xyz`` and ``out-timeform=tow`` (see
rtkconf.py): columns are GPS week, time of week, ECEF X/Y/Z, quality flag,
satellite count, six standard deviations, age of differential and AR ratio.
"""

from __future__ import annotations

import bisect
import gzip
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

WEEK = 604800.0
WGS84_A = 6378137.0
WGS84_F = 1.0 / 298.257223563

Q_FIX = 1
Q_FLOAT = 2


@dataclass(frozen=True)
class Solution:
    time: float  # GPS seconds since the GPS epoch
    xyz: tuple[float, float, float]
    q: int
    ns: int
    age: float
    ratio: float


def _open_text(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="ascii", errors="replace")
    return path.open("r", encoding="ascii", errors="replace")


def read_pos(path: Path) -> list[Solution]:
    rows = []
    with _open_text(path) as handle:
        for line in handle:
            if line.startswith("%") or not line.strip():
                continue
            parts = line.split()
            if len(parts) < 15:
                continue
            rows.append(
                Solution(
                    time=int(parts[0]) * WEEK + float(parts[1]),
                    xyz=(float(parts[2]), float(parts[3]), float(parts[4])),
                    q=int(parts[5]),
                    ns=int(parts[6]),
                    age=float(parts[13]),
                    ratio=float(parts[14]),
                )
            )
    return rows


def ecef_to_llh(xyz: Sequence[float]) -> tuple[float, float, float]:
    x, y, z = xyz
    e2 = WGS84_F * (2.0 - WGS84_F)
    r2 = x * x + y * y
    v = WGS84_A
    zk = 0.0
    zz = z
    while abs(zz - zk) >= 1e-4:
        zk = zz
        sinp = zz / math.sqrt(r2 + zz * zz)
        v = WGS84_A / math.sqrt(1.0 - e2 * sinp * sinp)
        zz = z + v * e2 * sinp
    lat = (
        math.atan(zz / math.sqrt(r2))
        if r2 > 1e-12
        else (math.pi / 2 if z > 0 else -math.pi / 2)
    )
    lon = math.atan2(y, x) if r2 > 1e-12 else 0.0
    height = math.sqrt(r2 + zz * zz) - v
    return lat, lon, height


def enu_error(
    xyz: Sequence[float], truth: Sequence[float]
) -> tuple[float, float, float]:
    lat, lon, _ = ecef_to_llh(truth)
    dx, dy, dz = (a - b for a, b in zip(xyz, truth))
    sl, cl = math.sin(lat), math.cos(lat)
    so, co = math.sin(lon), math.cos(lon)
    east = -so * dx + co * dy
    north = -sl * co * dx - sl * so * dy + cl * dz
    up = cl * co * dx + cl * so * dy + sl * dz
    return east, north, up


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Linear-interpolation percentile; None for an empty sequence."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct / 100.0
    low = math.floor(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


@dataclass
class RunMetrics:
    epochs: int  # rover epochs expected
    solutions: int
    fixed: int
    floats: int
    h_fix: list[float]
    v_fix: list[float]
    h_all: list[float]
    v_all: list[float]
    ages: list[float]

    def merge(self, other: RunMetrics) -> RunMetrics:
        return RunMetrics(
            self.epochs + other.epochs,
            self.solutions + other.solutions,
            self.fixed + other.fixed,
            self.floats + other.floats,
            self.h_fix + other.h_fix,
            self.v_fix + other.v_fix,
            self.h_all + other.h_all,
            self.v_all + other.v_all,
            self.ages + other.ages,
        )

    def summary(self) -> dict[str, float | int | None]:
        fixed = max(self.fixed, 1)
        return {
            "epochs": self.epochs,
            "fix_ratio": self.fixed / self.epochs if self.epochs else None,
            "float_ratio": self.floats / self.epochs if self.epochs else None,
            "h50_fix": percentile(self.h_fix, 50),
            "h95_fix": percentile(self.h_fix, 95),
            "v50_fix": percentile(self.v_fix, 50),
            "v95_fix": percentile(self.v_fix, 95),
            "h50_all": percentile(self.h_all, 50),
            "h95_all": percentile(self.h_all, 95),
            "v50_all": percentile(self.v_all, 50),
            "v95_all": percentile(self.v_all, 95),
            "wrong5": sum(1 for h in self.h_fix if h > 0.05) / fixed
            if self.fixed
            else None,
            "wrong10": sum(1 for h in self.h_fix if h > 0.10) / fixed
            if self.fixed
            else None,
            "mean_age": sum(self.ages) / len(self.ages) if self.ages else None,
            "max_age": max(self.ages) if self.ages else None,
        }


def run_metrics(
    rows: Iterable[Solution], truth: Sequence[float], epochs: int
) -> RunMetrics:
    metrics = RunMetrics(epochs, 0, 0, 0, [], [], [], [], [])
    for row in rows:
        east, north, up = enu_error(row.xyz, truth)
        horizontal = math.hypot(east, north)
        metrics.solutions += 1
        metrics.h_all.append(horizontal)
        metrics.v_all.append(abs(up))
        if row.q == Q_FIX:
            metrics.fixed += 1
            metrics.h_fix.append(horizontal)
            metrics.v_fix.append(abs(up))
        elif row.q == Q_FLOAT:
            metrics.floats += 1
        if row.q in (Q_FIX, Q_FLOAT):
            metrics.ages.append(row.age)
    return metrics


@dataclass(frozen=True)
class FirstFix:
    ttff: float | None  # seconds from start to first fixed epoch
    ttcf: float | None  # seconds to first fixed epoch within 5 cm horizontally
    wrong: bool  # a fixed epoch with more than 10 cm horizontal error occurred


def first_fix(
    rows: Sequence[Solution], start: float, truth: Sequence[float]
) -> FirstFix:
    ttff = ttcf = None
    wrong = False
    for row in rows:
        if row.q != Q_FIX:
            continue
        east, north, _ = enu_error(row.xyz, truth)
        horizontal = math.hypot(east, north)
        if ttff is None:
            ttff = row.time - start
        if ttcf is None and horizontal <= 0.05:
            ttcf = row.time - start
        if horizontal > 0.10:
            wrong = True
    return FirstFix(ttff, ttcf, wrong)


def ttff_summary(
    samples: Sequence[FirstFix], window: float
) -> dict[str, float | int | None]:
    """Median and 90th percentile time to first fix over cold starts.

    Starts that never fix within the window count as ``inf``; a percentile
    that lands on them is reported as None (more than the window).
    """

    def stat(values: list[float], pct: float) -> float | None:
        value = percentile(values, pct)
        return None if value is None or math.isinf(value) else value

    ttff = [s.ttff if s.ttff is not None else math.inf for s in samples]
    ttcf = [s.ttcf if s.ttcf is not None else math.inf for s in samples]
    return {
        "starts": len(samples),
        "window_s": window,
        "fixed_starts": sum(1 for s in samples if s.ttff is not None),
        "ttff50": stat(ttff, 50),
        "ttff90": stat(ttff, 90),
        "ttcf50": stat(ttcf, 50),
        "ttcf90": stat(ttcf, 90),
        "wrong_starts": sum(1 for s in samples if s.wrong),
    }


@dataclass(frozen=True)
class PairingCheck:
    checked: int
    future: int  # epochs paired with a base epoch later than the rover epoch
    mismatched: int  # age differs from rover time minus latest earlier base epoch
    max_age: float


def check_pairing(
    rows: Sequence[Solution], base_times: Sequence[float], tolerance: float = 0.01
) -> PairingCheck:
    """Check that every relative solution used the latest base epoch at or
    before the rover epoch.

    ``base_times`` are the GPS seconds of the epochs in the base file given to
    RTKLIB. RTKLIB reports age = rover time - base time.
    """
    ordered = sorted(base_times)
    checked = future = mismatched = 0
    max_age = 0.0
    for row in rows:
        if row.q not in (Q_FIX, Q_FLOAT):
            continue
        checked += 1
        if row.age < -tolerance:
            future += 1
        index = bisect.bisect_right(ordered, row.time + tolerance) - 1
        if index < 0 or abs((row.time - ordered[index]) - row.age) > tolerance:
            mismatched += 1
        max_age = max(max_age, row.age)
    return PairingCheck(checked, future, mismatched, max_age)
