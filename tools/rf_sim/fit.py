"""Estimate path-loss exponent, shadowing sigma and decorrelation from a walk test.

Input is a ``range_probe`` receive log: the per-packet CSV (``--csv``) or the
JSON report (``--report``, its ``track`` list).  Only packets with a distance
(``--reference`` given to range_probe) are used.

Method:

1. Signal power.  RadioLib's packet RSSI on the SX126x is the total in-band
   power, signal plus noise, so the signal is estimated as
   ``S = RSSI - 10 log10(1 + 10^(-SNR/10))`` (``--rssi-is-signal`` skips
   this).  Path loss is ``e.i.r.p. + G_rx - S`` with
   ``e.i.r.p. = e.r.p. + 2.15 dB``.
2. Local means.  Fast fading is averaged out by taking the linear mean of
   packets within each ``--local-mean-m`` of distance travelled (Lee's
   local-mean method; about 15 wavelengths for 5 m at 869 MHz).
3. Least squares ``L = L(d0) + 10 n log10(d/d0)`` on the local means; the
   residual standard deviation is the shadowing sigma.  The per-packet
   residual sigma (shadowing plus fading) is reported as well.
4. Decorrelation distance from the residuals' autocorrelation against the
   distance between packets, ``rho(dx) = exp(-dx/d_corr)`` (Gudmundson).

Censoring: lost packets have no RSSI, so near the edge of coverage only the
strongest packets are logged and the fit is biased towards low loss.  Bins
whose packet error rate exceeds 10 % are reported and excluded by default.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from tools.lora_usb.range_probe import haversine_m

from .propagation import DIPOLE_GAIN_DBI


class FitError(ValueError):
    pass


@dataclass(frozen=True)
class Sample:
    sequence: int
    distance_m: float
    rssi_dbm: float
    snr_db: float
    latitude: float | None = None
    longitude: float | None = None


def _num(value):
    if value in (None, ""):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def load_samples(path: Path) -> list[Sample]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FitError(f"{path}: cannot read: {exc.strerror}") from None
    if path.suffix.lower() == ".json" or text.lstrip().startswith("{"):
        try:
            report = json.loads(text)
        except json.JSONDecodeError as exc:
            raise FitError(f"{path.name}: invalid JSON: {exc}") from None
        rows = report.get("track") if isinstance(report, dict) else None
        if not isinstance(rows, list):
            raise FitError(
                f"{path.name}: no 'track' list; run range_probe rx with --nmea "
                "and --reference"
            )
    else:
        reader = csv.DictReader(text.splitlines())
        missing = {"sequence", "rssi_dbm", "snr_db", "distance_m"} - set(
            reader.fieldnames or ()
        )
        if missing:
            raise FitError(
                f"{path.name}: not a range_probe CSV, missing column(s) "
                + ", ".join(sorted(missing))
            )
        rows = list(reader)
    samples = []
    for row in rows:
        seq, dist = _num(row.get("sequence")), _num(row.get("distance_m"))
        rssi, snr = _num(row.get("rssi_dbm")), _num(row.get("snr_db"))
        if None in (seq, dist, rssi, snr) or dist <= 0:
            continue
        samples.append(
            Sample(
                int(seq),
                dist,
                rssi,
                snr,
                _num(row.get("latitude")),
                _num(row.get("longitude")),
            )
        )
    samples.sort(key=lambda s: s.sequence)
    return samples


def signal_dbm(sample: Sample, rssi_is_signal: bool = False) -> float:
    if rssi_is_signal:
        return sample.rssi_dbm
    return sample.rssi_dbm - 10 * math.log10(1 + 10 ** (-sample.snr_db / 10))


def _ols(xs, ys) -> tuple[float, float, float]:
    """Intercept, slope and residual standard deviation (ddof = 2)."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        raise FitError("all distances are equal; walk over a range of distances")
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    intercept = my - slope * mx
    resid = [y - intercept - slope * x for x, y in zip(xs, ys)]
    sigma = math.sqrt(sum(r * r for r in resid) / max(n - 2, 1))
    return intercept, slope, sigma


def per_bins(samples: list[Sample], bin_m: float) -> dict[int, tuple[int, int]]:
    """(received, lost) per distance bin; a loss goes to the previous packet's bin."""
    bins: dict[int, list[int]] = {}
    previous = None
    for s in samples:
        index = int(s.distance_m // bin_m)
        entry = bins.setdefault(index, [0, 0])
        entry[0] += 1
        if previous is not None and s.sequence > previous.sequence + 1:
            prev = bins.setdefault(int(previous.distance_m // bin_m), [0, 0])
            prev[1] += s.sequence - previous.sequence - 1
        previous = s
    return {k: (v[0], v[1]) for k, v in bins.items()}


def fit(
    samples: list[Sample],
    *,
    tx_erp_dbm: float,
    rx_gain_dbi: float = DIPOLE_GAIN_DBI,
    d0_m: float = 1.0,
    local_mean_m: float = 5.0,
    min_distance_m: float = 2.0,
    max_bin_per: float = 0.10,
    bin_m: float = 25.0,
    rssi_is_signal: bool = False,
) -> dict:
    eirp = tx_erp_dbm + DIPOLE_GAIN_DBI
    bins = per_bins(samples, bin_m)
    censored = {
        k
        for k, (ok, lost) in bins.items()
        if ok + lost and lost / (ok + lost) > max_bin_per
    }
    used = [
        s
        for s in samples
        if s.distance_m >= min_distance_m and int(s.distance_m // bin_m) not in censored
    ]
    if len(used) < 10:
        raise FitError(
            f"only {len(used)} usable packets (need 10); check distances, "
            "--min-distance-m and censored bins"
        )
    loss = [eirp + rx_gain_dbi - signal_dbm(s, rssi_is_signal) for s in used]
    logd = [10 * math.log10(s.distance_m / d0_m) for s in used]
    _, slope_raw, sigma_raw = _ols(logd, loss)
    # Local means over distance travelled (track distance if positions exist).
    travel = [0.0]
    for a, b in pairwise(used):
        if None not in (a.latitude, a.longitude, b.latitude, b.longitude):
            step = haversine_m(a.latitude, a.longitude, b.latitude, b.longitude)
        else:
            step = abs(b.distance_m - a.distance_m)
        travel.append(travel[-1] + step)
    groups: list[list[int]] = [[0]]
    for i in range(1, len(used)):
        if travel[i] - travel[groups[-1][0]] < local_mean_m:
            groups[-1].append(i)
        else:
            groups.append([i])
    gx, gy = [], []
    for g in groups:
        mw = sum(10 ** (-loss[i] / 10) for i in g) / len(g)
        gy.append(-10 * math.log10(mw))
        gx.append(sum(logd[i] for i in g) / len(g))
    if len(groups) >= 3:
        intercept, slope, sigma_local = _ols(gx, gy)
    else:
        intercept, slope, sigma_local = _ols(logd, loss)
    decorrelation = _decorrelation(
        used, travel, loss, logd, intercept, slope, sigma_local
    )
    return {
        "packets_total": len(samples),
        "packets_used": len(used),
        "local_means": len(groups),
        "distance_m": [
            min(s.distance_m for s in used),
            max(s.distance_m for s in used),
        ],
        "path_loss_exponent": slope,
        "loss_at_d0_db": intercept,
        "d0_m": d0_m,
        "shadowing_sigma_db": sigma_local,
        "per_packet_sigma_db": sigma_raw,
        "per_packet_exponent": slope_raw,
        "decorrelation_m": decorrelation,
        "censored_bins_m": sorted(k * bin_m for k in censored),
        "bins": {
            f"{k * bin_m:g}-{(k + 1) * bin_m:g}": {
                "received": ok,
                "lost": lost,
                "per": lost / (ok + lost) if ok + lost else None,
            }
            for k, (ok, lost) in sorted(bins.items())
        },
    }


def _decorrelation(used, travel, loss, logd, intercept, slope, sigma_local):
    """Fit exp(-dx/d) to the residual autocovariance, normalised by sigma^2."""
    if sigma_local <= 0 or len(used) < 30:
        return None
    resid = [y - intercept - slope * x for x, y in zip(logd, loss)]
    edges = (2.0, 5.0, 10.0, 20.0, 40.0, 80.0)
    sums = [[0.0, 0] for _ in edges[:-1]]
    for i in range(len(used)):
        for j in range(i + 1, min(len(used), i + 400)):
            dx = travel[j] - travel[i]
            if dx >= edges[-1]:
                break
            for b in range(len(edges) - 1):
                if edges[b] <= dx < edges[b + 1]:
                    sums[b][0] += resid[i] * resid[j]
                    sums[b][1] += 1
                    break
    num = den = 0.0
    for b, (total, count) in enumerate(sums):
        if count < 20:
            continue
        rho = total / count / (sigma_local**2)
        if rho <= 0.05:
            continue
        mid = (edges[b] + edges[b + 1]) / 2
        num += mid * mid
        den += -mid * math.log(min(rho, 0.999))
    return num / den if den > 0 else None


def format_fit(result: dict) -> str:
    lines = [
        (
            "Fit of field data (range_probe log); model "
            "L = L(d0) + 10 n log10(d/d0) + X, X ~ N(0, sigma^2)"
        ),
        (
            f"packets used {result['packets_used']} of {result['packets_total']}, "
            f"{result['local_means']} local means, distance "
            f"{result['distance_m'][0]:.0f}-{result['distance_m'][1]:.0f} m"
        ),
        (
            f"path-loss exponent n = {result['path_loss_exponent']:.2f}  "
            f"(per packet {result['per_packet_exponent']:.2f})"
        ),
        f"L(d0 = {result['d0_m']:g} m) = {result['loss_at_d0_db']:.1f} dB",
        (
            f"shadowing sigma = {result['shadowing_sigma_db']:.1f} dB  "
            f"(per packet incl. fast fading {result['per_packet_sigma_db']:.1f} dB)"
        ),
        "decorrelation distance = "
        + (
            "n/a (needs positions and >= 30 packets)"
            if result["decorrelation_m"] is None
            else f"{result['decorrelation_m']:.0f} m"
        ),
    ]
    if result["censored_bins_m"]:
        lines.append(
            "excluded bins with PER > 10 % (censored): "
            + ", ".join(f"{b:g} m" for b in result["censored_bins_m"])
        )
    lines += [
        "",
        "scenario snippet:",
        "environment:",
        "  propagation:",
        "    model: log_distance",
        f"    exponent: {result['path_loss_exponent']:.2f}",
        f"    loss_at_d0_db: {result['loss_at_d0_db']:.1f}",
        f"    d0_m: {result['d0_m']:g}",
        "  shadowing:",
        f"    sigma_db: {result['shadowing_sigma_db']:.1f}",
        "    decorrelation_m: "
        + (
            "15  # not estimated; assumption"
            if result["decorrelation_m"] is None
            else f"{result['decorrelation_m']:.0f}"
        ),
    ]
    return "\n".join(lines)
