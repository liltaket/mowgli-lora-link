"""Power against airtime: the numbers behind docs/research/TRADE_STUDY.md.

``python -m tools.rf_sim.trade_study exchange``
    Closed form.  The link budget each band can reach for a given correction
    quality, and how many dB a doubling of airtime buys in band P.

``python -m tools.rf_sim.trade_study sweep [--workers N] [--json FILE]``
    Monte Carlo.  Ten radio options, five base heights, four obstacle levels
    and four interference levels, each with twelve independent shadowing and
    fading realisations, robot points from 25 m to 12 km.  Prints the reach at
    which 90 % of locations still meet each criterion.  It takes a few minutes
    on a desktop with several workers.

``python -m tools.rf_sim.trade_study 2g4 [--workers N]``
    The same Monte Carlo for the 2.4 GHz lane: its firmware profile, the other
    SX1280 modulations it was chosen among, and bands P and O as references,
    base at 3 m, no interference (docs/research/LANE_2G4.md).  About a minute.

Simulation and calculation only: no number here is a measurement.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

from tools.lora_usb.airtime import LoRaPhy
from tools.lora_usb.rf_budget import mw_to_dbm, sensitivity_dbm

from .propagation import DIPOLE_GAIN_DBI
from .receiver import RECEIVERS
from .scenario import parse_scenario
from .simulate import link_table, simulate
from .traffic import DIETS, epoch_packets, mean_airtime_fraction

# -- closed form ---------------------------------------------------------------

#: (label, band, base e.r.p. dBm, airtime cap).  Downlink budgets, robot dipole.
TRANSMITTERS = (
    ("band P, 5 mW, dipoles", "P", mw_to_dbm(5), 1.0),
    ("band O, 141 mW, dipoles", "O", mw_to_dbm(141), 0.09),
    ("band O, 490 mW, base collinear", "O", 26.9, 0.09),
)
BANDWIDTHS = {"P": (62_500, 125_000, 250_000), "O": (62_500, 125_000)}
INTERVALS_S = (1, 2, 3, 5, 10, 15)
DIET_ORDER = ("full", "D0", "D1", "D2", "D3", "D4")
#: Correction quality tiers, best first (see the study for the reasoning).
TIERS = {
    "A": "full, D0 or D1 every 2 s or faster",
    "B": "D0-D2 every 5 s or faster, or any diet every 3 s or faster",
    "C": "any diet every 10 s or faster",
}


def tier(diet: str, interval_s: float) -> str | None:
    rank = DIET_ORDER.index(diet)
    if interval_s <= 2 and rank <= 2:
        return "A"
    if (interval_s <= 5 and rank <= 3) or interval_s <= 3:
        return "B"
    if interval_s <= 10:
        return "C"
    return None


def max_path_loss_db(erp_dbm: float, phy: LoRaPhy) -> float:
    """Downlink budget at the SX1262 sensitivity limit, robot dipole."""
    return erp_dbm + 2 * DIPOLE_GAIN_DBI - sensitivity_dbm(phy)


def best_per_tier() -> list[tuple]:
    """For each transmitter and tier: the feasible setting with most budget.

    Feasible: within the airtime cap, the epoch's burst within half the
    interval, and no packet longer than 2 s.
    """
    rows = []
    for label, band, erp, cap in TRANSMITTERS:
        candidates = []
        for sf, bw in itertools.product(range(5, 13), BANDWIDTHS[band]):
            phy = LoRaPhy(sf, bw)
            for diet, interval in itertools.product(DIET_ORDER, INTERVALS_S):
                quality = tier(diet, interval)
                packets = epoch_packets(0, phy, DIETS[diet][0], ())
                burst = packets[-1].end
                air = mean_airtime_fraction(phy, diet, interval, 10.0)
                longest = max(p.duration for p in packets)
                if quality and air <= cap and burst <= interval / 2 and longest <= 2:
                    mpl = max_path_loss_db(erp, phy)
                    candidates.append((quality, mpl, phy, diet, interval, air, burst))
        for name in TIERS:
            ok = [c for c in candidates if c[0] <= name]
            if ok:
                best = max(ok, key=lambda c: (round(c[1], 6), -c[4]))
                rows.append((name, label, *best[1:]))
    return rows


def exchange_rate() -> list[tuple]:
    """Band P, D1 every 2 s: budget and airtime as SF and BW slow down."""
    rows, first = [], None
    for sf, bw in (
        (5, 250_000),
        (5, 125_000),
        (6, 125_000),
        (7, 125_000),
        (8, 125_000),
    ):
        phy = LoRaPhy(sf, bw)
        air = mean_airtime_fraction(phy, "D1", 2, 10.0)
        mpl = max_path_loss_db(mw_to_dbm(5), phy)
        first = first or (air, mpl)
        doublings = math.log2(air / first[0])
        rate = (mpl - first[1]) / doublings if doublings > 0 else math.nan
        rows.append((phy.describe(), air, mpl, rate))
    return rows


def print_exchange() -> None:
    print("Best downlink budget per correction tier (SX1262 boosted gain)")
    for name, text in TIERS.items():
        print(f"  tier {name}: {text}")
    for name, label, mpl, phy, diet, interval, air, burst in best_per_tier():
        print(
            f"{name}  {label:32s} {phy.describe():22s} {diet:4s} every {interval:2d} s"
            f"  budget {mpl:6.1f} dB  airtime {100 * air:5.1f} %  burst {1000 * burst:5.0f} ms"
        )
    print("\nBand P, D1 every 2 s: what slower modulation buys")
    for name, air, mpl, rate in exchange_rate():
        tail = "" if math.isnan(rate) else f"  {rate:4.2f} dB per doubling"
        print(f"  {name:22s} airtime {100 * air:6.1f} %  budget {mpl:6.1f} dB{tail}")


# -- Monte Carlo sweep ------------------------------------------------------------

OPTIONS = [
    "p-today",
    "p-sf7-d2",
    "p-sf8-d0",
    {"use": "p-sf7-d3", "name": "p-sf7bw62-d3-3s", "bandwidth_hz": 62500,
     "interval_s": 3, "description": "band P 5 mW, SF7/BW62.5, D3 every 3 s"},
    {"use": "p-sf7-d3", "name": "p-sf9bw62-d4-10s", "spreading_factor": 9,
     "bandwidth_hz": 62500, "interval_s": 10, "diet": "D4",
     "description": "band P 5 mW, SF9/BW62.5, D4 every 10 s"},
    "o141-d1-5s",
    "o141-d3-3s",
    "o500-d1-5s",
    "o500-d3-3s",
    {"use": "o500-d4-3s", "name": "o500-sf6bw62-d4-10s", "spreading_factor": 6,
     "bandwidth_hz": 62500, "interval_s": 10,
     "description": "band O 490 mW collinear, SF6/BW62.5, D4 every 10 s"},
]  # fmt: skip
#: Compared by the ``2g4`` study: references, the firmware profile, then the
#: modulations and diets it was chosen among.
OPTIONS_2G4 = [
    "p-today",
    "o141-d3-3s",
    "g25-d3-1s",
    "g25-d1-2s",
    {"use": "g25-d3-1s", "name": "g25-sf7bw203-d3-1s", "spreading_factor": 7,
     "bandwidth_hz": 203_125},
    {"use": "g25-d3-1s", "name": "g25-sf8-d1-1s", "spreading_factor": 8,
     "diet": "D1"},
    {"use": "g25-d3-1s", "name": "g25-sf10-d3-2s", "spreading_factor": 10,
     "interval_s": 2},
    {"use": "g25-d3-1s", "name": "g25-sf11-d3-3s", "spreading_factor": 11,
     "interval_s": 3},
]  # fmt: skip
INTERFERENCE = {
    "none": None,
    "light": {"occupancy": 0.01, "burst_s": 0.1, "power_dbm_mean": -105},
    "moderate": {"occupancy": 0.05, "burst_s": 0.2, "power_dbm_mean": -100},
    "heavy": {"occupancy": 0.20, "burst_s": 0.3, "power_dbm_mean": -95},
}
HEIGHTS_M = (1.5, 3.0, 5.0, 8.0, 12.0)
#: Obstacle loss on every path (dB) -> Rician K factor (dB): more blockage,
#: weaker direct ray.
OBSTACLES = {0: 9.0, 10: 3.0, 20: 0.0, 30: -3.0}
REALISATIONS = range(1, 13)
CRITERIA = {
    "fresh": ("p_age_gt_10s", 0.01, "P(age > 10 s) <= 1 %"),
    "hold": ("p_age_gt_30s", 0.01, "P(age > 30 s) <= 1 %"),
    "uplink": ("uplink_success", 0.9, "uplink success >= 90 %"),
}


def scenario_data(interference: str, realisation: int, options=OPTIONS) -> dict:
    points, d = [], 25.0
    while d <= 12_000:
        points.append([round(d, 1), 0.0])
        d *= 1.06
    env = {
        "ground": {"preset": "medium_dry", "roughness_m": 0.02},
        "propagation": "two_ray",
        "shadowing": {"sigma_db": 4.0, "decorrelation_m": 20},
        "fading": {"k_factor_db": 9.0, "doppler_floor_hz": 0.5},
    }
    burst = INTERFERENCE[interference]
    if burst:
        burst = burst | {"power_dbm_sigma": 8}
        env["interference"] = {"robot": burst, "base": burst}
    return {
        "name": "trade",
        "description": "trade study line, 25 m to 12 km",
        "base": {"position_m": [0, 0], "antenna_height_m": 4.0},
        "robot": {"antenna_height_m": 0.3, "points": points},
        "environment": env,
        "options": options,
        "receivers": ["boosted"],
        "simulation": {"runs": 1, "dwell_s": 300, "warmup_s": 30, "seed": realisation},
    }


def run_case(case: tuple) -> list[tuple]:
    """All options for one (interference, height, loss, realisation[, options])."""
    interference, height, loss, realisation, *options = case
    scenario = parse_scenario(scenario_data(interference, realisation, *options))
    env = replace(
        scenario.environment, excess_loss_db=float(loss), k_factor_db=OBSTACLES[loss]
    )
    scenario = replace(scenario, base_height_m=height, environment=env)
    rows = []
    for option in scenario.options:
        result = simulate(
            scenario, option, RECEIVERS["boosted"], table=link_table(scenario, option)
        )
        for p in result.positions:
            rows.append(
                (interference, height, loss, realisation, option.name, p["distance_m"])
                + tuple(p[key] for key, _, _ in CRITERIA.values())
            )
    return rows


def location_reach(samples, reliability: float = 0.9, window: float = 1.15) -> float:
    """Last distance before the share of passing locations near it drops below ``reliability``.

    ``samples`` is ``[(distance_m, passed), ...]`` over all realisations;
    "near" is within a factor ``window`` either side.
    """
    reach = 0.0
    for d in sorted({s[0] for s in samples}):
        near = [ok for dist, ok in samples if d / window <= dist <= d * window]
        if sum(near) / len(near) < reliability:
            break
        reach = d
    return reach


def reach_tables(rows) -> dict:
    groups = defaultdict(list)
    for interference, height, loss, _, option, distance, *values in rows:
        groups[(interference, height, loss, option)].append((distance, values))
    out = {}
    for key, samples in groups.items():
        for index, (name, (_, limit, _)) in enumerate(CRITERIA.items()):
            higher_is_bad = name != "uplink"
            passed = [
                (d, (v[index] <= limit) if higher_is_bad else (v[index] >= limit))
                for d, v in samples
            ]
            out[key + (name,)] = location_reach(passed)
    return out


def print_tables(reach: dict) -> None:
    names = [o if isinstance(o, str) else o["name"] for o in OPTIONS]
    views = (
        ("base height (m), open ground, no interference", "height", HEIGHTS_M,
         {"interference": "none", "loss": 0}),
        ("obstacle loss (dB), base at 5 m, no interference", "loss", tuple(OBSTACLES),
         {"interference": "none", "height": 5.0}),
        ("interference, base at 5 m, 10 dB obstacle loss", "interference",
         tuple(INTERFERENCE), {"height": 5.0, "loss": 10}),
    )  # fmt: skip
    for criterion, (_, _, text) in CRITERIA.items():
        for title, axis, values, fixed in views:
            print(f"\nReach (m) at 90 % of locations, {text}; by {title}")
            print(f"{'option':22s}" + "".join(f"{v!s:>10s}" for v in values))
            for name in names:
                cells = []
                for value in values:
                    where = fixed | {axis: value}
                    key = (where["interference"], where["height"], where["loss"], name)
                    cells.append(f"{reach[key + (criterion,)]:10.0f}")
                print(f"{name:22s}" + "".join(cells))


def sweep(workers: int | None, json_path: str | None) -> None:
    cases = list(itertools.product(INTERFERENCE, HEIGHTS_M, OBSTACLES, REALISATIONS))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        rows = [row for chunk in pool.map(run_case, cases) for row in chunk]
    if json_path:
        with open(json_path, "w") as handle:
            json.dump(rows, handle)
    print("Simulation, not a measurement.")
    print_tables(reach_tables(rows))


def sweep_2g4(workers: int | None) -> None:
    height = 3.0
    cases = [
        ("none", height, loss, realisation, OPTIONS_2G4)
        for loss in OBSTACLES
        for realisation in REALISATIONS
    ]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        rows = [row for chunk in pool.map(run_case, cases) for row in chunk]
    reach = reach_tables(rows)
    print("Simulation, not a measurement.")
    options = parse_scenario(scenario_data("none", 1, OPTIONS_2G4)).options
    for criterion, (_, _, text) in CRITERIA.items():
        print(
            f"\nReach (m) at 90 % of locations, {text}; base at {height:g} m, "
            "by obstacle loss (dB)"
        )
        print(f"{'option':22s}{'air %':>8s}" + "".join(f"{v:>8d}" for v in OBSTACLES))
        for option in options:
            print(
                f"{option.name:22s}{100 * option.base_airtime_fraction:8.1f}"
                + "".join(
                    f"{reach['none', height, loss, option.name, criterion]:8.0f}"
                    for loss in OBSTACLES
                )
            )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.rf_sim.trade_study")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("exchange", help="closed-form budgets and exchange rate")
    run = sub.add_parser("sweep", help="Monte Carlo reach sweep")
    run.add_argument("--workers", type=int)
    run.add_argument("--json", help="write every per-location result here")
    lane = sub.add_parser("2g4", help="Monte Carlo reach of the 2.4 GHz lane")
    lane.add_argument("--workers", type=int)
    args = parser.parse_args(argv)
    if args.command == "exchange":
        print_exchange()
    elif args.command == "2g4":
        sweep_2g4(args.workers)
    else:
        sweep(args.workers, args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
