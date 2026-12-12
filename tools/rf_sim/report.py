"""Text tables, CSV rows and a dependency-free SVG map of simulation results."""

from __future__ import annotations

import csv
import html
import math
from itertools import pairwise
from pathlib import Path

from .simulate import AGE_THRESHOLDS_S, REACH_AGE_S, REACH_MAX_FRACTION, Result

LABEL = "SIMULATION (model output, not a measurement)"


def _pct(value, digits=1) -> str:
    if value is None or math.isnan(value):
        return "-"
    return f"{100 * value:.{digits}f}"


def summary_table(results: list[Result]) -> str:
    head = (
        f"{'option':12} {'receiver':16} {'air%':>5} {'skip%':>5} {'epoch%':>6} "
        + " ".join(f"{'>' + format(x, 'g') + 's%':>6}" for x in AGE_THRESHOLDS_S)
        + f" {'maxage':>6} {'up%':>6} {'cover%':>6} {'reach_m':>7}"
    )
    lines = [head, "-" * len(head)]
    for r in results:
        t, g = r.totals, r.governor
        reach = t.get("reach_m")
        lines.append(
            f"{r.option:12} {r.receiver:16} {_pct(g['worst_hour_airtime']):>5} "
            f"{_pct(g['epochs_skipped']):>5} {_pct(t['epoch_delivery']):>6} "
            + " ".join(f"{_pct(t[f'p_age_gt_{x:g}s'], 2):>6}" for x in AGE_THRESHOLDS_S)
            + f" {t['age_max_s']:6.1f} {_pct(t['uplink_success']):>6} "
            f"{_pct(t['coverage'], 0):>6} "
            f"{'-' if reach is None else format(reach, '.0f'):>7}"
        )
    return "\n".join(lines)


def _layout(scenario) -> str:
    robot, sim = scenario.robot, scenario.simulation
    if robot.mode == "path":
        pts = robot.points
        length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in pairwise(pts))
        return (
            f"path of {length:.0f} m at {robot.speed_m_s:g} m/s, "
            f"{sim.duration_s:g} s x {sim.runs} runs"
        )
    return f"{len(robot.points)} points, {sim.dwell_s:g} s x {sim.runs} runs each"


def format_report(scenario, results: list[Result]) -> str:
    lines = [
        LABEL,
        f"scenario {scenario.name}: {scenario.description}",
        (
            f"base {scenario.base_height_m:g} m, robot antenna "
            f"{scenario.robot.antenna_height_m:g} m, {_layout(scenario)}, "
            f"seed {scenario.simulation.seed}"
        ),
        "",
        summary_table(results),
        "",
        (
            "air% = base airtime in the worst rolling hour (governor applied); "
            "skip% = epochs the band O governor skipped;"
        ),
        (
            "epoch% = epochs whose MSM frames all arrived; >Xs% = share of time the "
            "rover's newest correction is older than X s;"
        ),
        "maxage = longest correction age seen (s); up% = robot telemetry received;",
        (
            f"cover% = positions with P(age > {REACH_AGE_S:g} s) <= "
            f"{100 * REACH_MAX_FRACTION:g} %; reach_m = farthest distance with all "
            "nearer points meeting that (points layouts)."
        ),
    ]
    return "\n".join(lines)


CSV_FIELDS = (
    "scenario",
    "option",
    "receiver",
    "x_m",
    "y_m",
    "distance_m",
    "nlos",
    "mean_snr_db",
    "epoch_delivery",
    "frame_delivery",
    "packet_delivery",
    *(f"p_age_gt_{x:g}s" for x in AGE_THRESHOLDS_S),
    "age_mean_s",
    "age_max_s",
    "uplink_success",
)


def write_csv(path: Path, results: list[Result]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as sink:
        writer = csv.DictWriter(sink, CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for r in results:
            for row in r.positions:
                out = {
                    "scenario": r.scenario,
                    "option": r.option,
                    "receiver": r.receiver,
                }
                for key in CSV_FIELDS[3:]:
                    value = row.get(key)
                    out[key] = round(value, 4) if isinstance(value, float) else value
                writer.writerow(out)


def _colour(value: float) -> str:
    """Red (0) through amber to green (1)."""
    if math.isnan(value):
        return "#999999"
    v = min(max(value, 0.0), 1.0)
    if v < 0.5:
        r, g = 215, int(48 + (v / 0.5) * (175 - 48))
    else:
        r, g = (
            int(215 - ((v - 0.5) / 0.5) * (215 - 26)),
            int(175 - ((v - 0.5) / 0.5) * 25),
        )
    return f"#{r:02x}{g:02x}3c"


def svg_map(scenario, result: Result, metric: str = "epoch_delivery") -> str:
    xs = [p[0] for p in scenario.robot.points] + [scenario.base_xy[0]]
    ys = [p[1] for p in scenario.robot.points] + [scenario.base_xy[1]]
    for ob in scenario.obstacles:
        xs += [p[0] for p in ob.footprint]
        ys += [p[1] for p in ob.footprint]
    pad = 10.0
    x0, x1, y0, y1 = min(xs) - pad, max(xs) + pad, min(ys) - pad, max(ys) + pad
    size = 640.0
    scale = size / max(x1 - x0, y1 - y0)
    width, height = (x1 - x0) * scale, (y1 - y0) * scale

    def sx(x):
        return (x - x0) * scale

    def sy(y):
        return height - (y - y0) * scale

    parts = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" '
            f'height="{height + 60:.0f}" font-family="sans-serif" font-size="12">'
        ),
        f'<rect width="{width:.0f}" height="{height:.0f}" fill="#f4f7f0"/>',
    ]
    for ob in scenario.obstacles:
        fill = "#9aa0a6" if ob.kind == "building" else "#7fb069"
        pts = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in ob.footprint)
        parts.append(
            f'<polygon points="{pts}" fill="{fill}" fill-opacity="0.7" '
            f'stroke="#333"><title>{html.escape(ob.name)} {ob.height_m:g} m'
            "</title></polygon>"
        )
    cell = scenario.simulation.map_cell_m if scenario.robot.mode == "path" else None
    radius = max(2.0, min(8.0, 0.35 * scale * _spacing(scenario)))
    for row in result.positions:
        colour = _colour(row.get(metric, math.nan))
        tip = (
            f"{row['distance_m']:.0f} m: {metric} {row.get(metric, math.nan):.3f}, "
            f"P(age>10 s) {row['p_age_gt_10s']:.3f}"
        )
        if cell:
            half = cell / 2
            parts.append(
                f'<rect x="{sx(row["x_m"] - half):.1f}" y="{sy(row["y_m"] + half):.1f}" '
                f'width="{cell * scale:.1f}" height="{cell * scale:.1f}" '
                f'fill="{colour}"><title>{tip}</title></rect>'
            )
        else:
            parts.append(
                f'<circle cx="{sx(row["x_m"]):.1f}" cy="{sy(row["y_m"]):.1f}" '
                f'r="{radius:.1f}" fill="{colour}"><title>{tip}</title></circle>'
            )
    bx, by = sx(scenario.base_xy[0]), sy(scenario.base_xy[1])
    parts.append(
        f'<polygon points="{bx:.1f},{by - 8:.1f} {bx - 7:.1f},{by + 6:.1f} '
        f'{bx + 7:.1f},{by + 6:.1f}" fill="#1f4e9c"><title>base</title></polygon>'
    )
    caption = (
        f"{LABEL}: {html.escape(scenario.name)}, {html.escape(result.option)}, "
        f"{html.escape(result.receiver)}. Colour: {metric} (red 0, green 1)."
    )
    parts.append(f'<text x="6" y="{height + 20:.0f}">{caption}</text>')
    parts.append(
        f'<text x="6" y="{height + 40:.0f}">Scale: {x1 - x0:.0f} m across. '
        "Grey: buildings, green: vegetation, blue triangle: base.</text>"
    )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _spacing(scenario) -> float:
    pts = scenario.robot.points
    if len(pts) < 2:
        return 10.0
    best = math.inf
    for a, b in pairwise(pts):
        d = math.hypot(a[0] - b[0], a[1] - b[1])
        if d > 0:
            best = min(best, d)
    return best if math.isfinite(best) else 10.0
