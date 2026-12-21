"""Two short-range sites: which link gives the best RTK, with which antennas.

    python -m tools.rf_sim.site_study orient          # closed form, no randomness
    python -m tools.rf_sim.site_study sweep [--workers N] [--json PATH]

Sites (all values assumptions, see docs/research/SITE_STUDY.md):

* **home**: the base modem sits indoors on the upper floor of a 12 x 10 m
  house, 1 m behind the front wall.  The robot mows a front lawn (window
  side, 5-40 m) and a back lawn behind the house (14-100 m).
* **open**: a field with no obstacles; the robot mows stripes 20-400 m from
  the base, which stands 0.5-4 m above the ground.

Every radio option carries the full four-constellation MSM4 set when its
band allows it: content, not rate, is what the RTK simulation found to set
time to first fix (docs/research/RTK_CORRECTION_SIM.md).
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

from tools.lora_usb.rf_budget import LoRaPhy, mw_to_dbm

from . import propagation as prop
from .options import ANTENNAS, BAND_O_HZ, BAND_P_HZ, RadioOption
from .receiver import RECEIVERS
from .scenario import parse_scenario
from .simulate import link_table, simulate

#: Band P e.r.p. limit (5 mW) less the firmware's deliberate 3 dB margin.
P_TARGET_ERP_DBM = mw_to_dbm(5) - 3.0
SX1262_MAX_DBM = 22.0


def conducted_dbm(band: str, antenna: prop.Antenna) -> float:
    """Whole-dB SX1262 setting for an antenna, as the build flags allow."""
    if band == "O":
        return SX1262_MAX_DBM
    need = P_TARGET_ERP_DBM - antenna.gain_dbi + prop.DIPOLE_GAIN_DBI
    return float(math.floor(need + antenna.cable_loss_db + 1e-9))


def erp_dbm(band: str, antenna: prop.Antenna, today_flags: bool = False) -> float:
    """Radiated e.r.p.; ``today_flags``: +4 dBm with a dipole declared."""
    power = 4.0 if today_flags else conducted_dbm(band, antenna)
    return power + antenna.gain_dbi - prop.DIPOLE_GAIN_DBI - antenna.cable_loss_db


#: (name, band, SF, BW, diet, interval s, today's build flags?)
RADIOS = (
    ("P SF5/BW250 full 1 s, today's flags", "P", 5, 250_000, "full", 1, True),
    ("P SF5/BW250 full 1 s", "P", 5, 250_000, "full", 1, False),
    ("P SF6/BW250 full 1 s", "P", 6, 250_000, "full", 1, False),
    ("P SF7/BW250 full 2 s", "P", 7, 250_000, "full", 2, False),
    ("P SF6/BW125 full 3 s", "P", 6, 125_000, "full", 3, False),
    ("O SF5/BW125 D3 3 s", "O", 5, 125_000, "D3", 3, False),
    ("O SF5/BW125 D1 5 s", "O", 5, 125_000, "D1", 5, False),
)

#: Median time to first fix from a cold start, seconds, Mårtsbo / Metsähovi
#: pairs (RTK_CORRECTION_SIM.md, content table: D0R stands in for "full").
TTFF_S = {"full": (28, 32), "D1": (32, 36), "D3": (42, 42)}


def radio_option(radio, base_antenna, robot_antenna) -> RadioOption:
    name, band, sf, bw, diet, interval, today = radio
    o = band == "O"
    return RadioOption(
        name,
        name,
        band,
        BAND_O_HZ if o else BAND_P_HZ,
        LoRaPhy(sf, bw),
        float(interval),
        diet,
        erp_dbm(band, base_antenna, today),
        base_antenna,
        erp_dbm(band, robot_antenna, today),
        robot_antenna,
        duty_limit=0.10 if o else None,
        governor_target=0.09 if o else None,
    )


# -- antenna setups ----------------------------------------------------------

#: Loss for detuning and the body next to each antenna (enclosure, board,
#: USB cable, mower).  Assumed: the small FPC depends on its surroundings.
INSTALL_DB = {"kit_fpc": 2.0, "rod_2dbi": 0.5}

#: name -> (base antenna, base axis, robot antenna, robot axis, base mount)
#: base mount: "indoor" (behind the front wall), "wall" (outside it, same
#: height) or "roof" (mast 1.5 m above the ridge).  Home site only for the
#: last two.
SETUPS = {
    "FPC, both upright": ("kit_fpc", "vertical", "kit_fpc", "vertical", "indoor"),
    "FPC, robot's flat": ("kit_fpc", "vertical", "kit_fpc", "horizontal", "indoor"),
    "FPC, base's flat": ("kit_fpc", "horizontal", "kit_fpc", "vertical", "indoor"),
    "2 dBi rods upright": ("rod_2dbi", "vertical", "rod_2dbi", "vertical", "indoor"),
    "rods, base outside wall": ("rod_2dbi", "vertical", "rod_2dbi", "vertical", "wall"),
    "rods, base above roof": ("rod_2dbi", "vertical", "rod_2dbi", "vertical", "roof"),
}
OPEN_SETUPS = tuple(SETUPS)[:4]


# -- sites ---------------------------------------------------------------------

HOUSE = [[-6, -5], [6, -5], [6, 5], [-6, 5]]
HOUSE_HEIGHT_M = 7.0
INTERIOR_DB_PER_M = 0.8
ROBOT_HEIGHT_M = 0.35
WALL_DB = (6, 12, 20, 30)
OPEN_HEIGHTS_M = (0.5, 1.0, 2.0, 4.0)
REALISATIONS = range(1, 7)

INTERFERENCE = {
    "none": None,
    # Generic SRD neighbours, as the trade study's "light" level.
    "light": {
        "robot": {"occupancy": 0.01, "burst_s": 0.1, "power_dbm_mean": -105},
        "base": {"occupancy": 0.01, "burst_s": 0.1, "power_dbm_mean": -105},
    },
    # A Z-Wave network in the house: short frames on 869.85 MHz, strong at
    # the indoor base, weaker at the robot outside.  Band O is clear of it.
    "Z-Wave in the house": {
        "robot": {"occupancy": 0.01, "burst_s": 0.008, "power_dbm_mean": -95},
        "base": {"occupancy": 0.01, "burst_s": 0.008, "power_dbm_mean": -70},
        "bands": ("P",),
    },
    "moderate": {
        "robot": {"occupancy": 0.05, "burst_s": 0.2, "power_dbm_mean": -100},
        "base": {"occupancy": 0.05, "burst_s": 0.2, "power_dbm_mean": -100},
    },
}
HOME_INTERFERENCE = ("none", "Z-Wave in the house", "moderate")
OPEN_INTERFERENCE = ("none", "light")


def _stripes(x0, x1, ys) -> list:
    pts, forward = [], True
    for y in ys:
        pts += [[x0, y], [x1, y]] if forward else [[x1, y], [x0, y]]
        forward = not forward
    return pts


def home_path() -> list:
    front = _stripes(-20, 20, range(-40, -9, 6))
    back = _stripes(-25, 25, range(10, 95, 6))
    x = front[-1][0]
    # Round the house's side, then into the back lawn's first stripe.
    return front + [[x, 10]] + back


def open_path() -> list:
    pts, up = [], True
    for x in range(20, 401, 20):
        pts += [[x, -30], [x, 30]] if up else [[x, 30], [x, -30]]
        up = not up
    return pts


def _environment(k_db, sigma, decor, xpd, install_db, interference, band):
    env = {
        "ground": {"preset": "medium_dry", "roughness_m": 0.03},
        "propagation": "two_ray",
        "shadowing": {"sigma_db": sigma, "decorrelation_m": decor},
        "fading": {"k_factor_db": k_db, "doppler_floor_hz": 0.5},
        "xpd_db": xpd,
        "excess_loss_db": install_db,
    }
    burst = INTERFERENCE[interference]
    if burst and band in burst.get("bands", ("P", "O")):
        env["interference"] = {
            side: burst[side] | {"power_dbm_sigma": 8} for side in ("robot", "base")
        }
    return env


def site_data(site, setup, condition, interference, band, realisation) -> dict:
    base_ant, base_axis, robot_ant, robot_axis, mount = SETUPS[setup]
    install = INSTALL_DB[base_ant] + INSTALL_DB[robot_ant]
    base = {"antenna_axis": base_axis}
    if base_axis == "horizontal":
        # Broadside to the lawns: along the front wall, or across the field.
        base["antenna_bearing_deg"] = 90.0 if site == "home" else 0.0
    robot = {"antenna_height_m": ROBOT_HEIGHT_M, "antenna_axis": robot_axis}
    if site == "home":
        position, height = {
            "indoor": ([0, -4], 4.5),
            "wall": ([0, -5.4], 4.5),
            "roof": ([0, 0], HOUSE_HEIGHT_M + 1.5),
        }[mount]
        base |= {"position_m": position, "antenna_height_m": height}
        robot |= {"path": home_path(), "speed_m_s": 0.4}
        obstacles = [
            {
                "type": "building",
                "name": "house",
                "footprint": HOUSE,
                "height_m": HOUSE_HEIGHT_M,
                "wall_loss_db": float(condition),
                "interior_loss_db_per_m": INTERIOR_DB_PER_M,
            }
        ]
        env = _environment(6.0, 5.0, 8, 8.0, install, interference, band)
        env["fading"]["nlos_k_factor_db"] = None
        duration = 2 * 2800
    else:
        base |= {"position_m": [0, 0], "antenna_height_m": float(condition)}
        robot |= {"path": open_path(), "speed_m_s": 0.5}
        obstacles = []
        env = _environment(9.0, 3.0, 20, 15.0, install, interference, band)
        duration = 2 * 3200
    return {
        "name": f"{site}-study",
        "description": "site study",
        "base": base,
        "robot": robot,
        "environment": env,
        "obstacles": obstacles,
        "options": ["p-today"],
        "receivers": ["boosted"],
        "simulation": {
            "runs": 1,
            "duration_s": duration,
            "warmup_s": 30,
            "seed": realisation,
            "path_step_m": 1.0,
            "map_cell_m": 5.0,
        },
    }


def area(site: str, row: dict) -> str | None:
    if site == "home":
        if row["y_m"] < -5:
            return "front"
        return "back" if row["y_m"] > 5 else None
    d = row["distance_m"]
    return f"{int(min(d, 399.9) // 100) * 100 + 100} m"


METRICS = (
    "p_age_gt_5s",
    "p_age_gt_10s",
    "p_age_gt_30s",
    "age_mean_s",
    "uplink_success",
)


def run_case(case: tuple) -> list[tuple]:
    """Every radio option for one (site, setup, condition, interference, seed)."""
    site, setup, condition, interference, realisation = case
    base_ant, _, robot_ant, _, _ = SETUPS[setup]
    rows = []
    for radio in RADIOS:
        band = radio[1]
        data = site_data(site, setup, condition, interference, band, realisation)
        scenario = parse_scenario(data)
        option = radio_option(radio, ANTENNAS[base_ant], ANTENNAS[robot_ant])
        scenario = replace(scenario, options=(option,))
        result = simulate(
            scenario, option, RECEIVERS["boosted"], table=link_table(scenario, option)
        )
        for p in result.positions:
            where = area(site, p)
            if where is not None:
                rows.append(
                    (site, setup, condition, interference, realisation, radio[0])
                    + (where, p["distance_m"])
                    + tuple(p[m] for m in METRICS)
                )
    return rows


# -- criteria and tables -------------------------------------------------------

#: "best": corrections no more than 5 s old 99 % of the time, which the RTK
#: simulation found costs almost nothing against 1 s.  A 2-3 s interval plus
#: a 1.1-1.3 s burst fails it after one lost epoch, so "good" (10 s) compares
#: robustness fairly.  "hold": age over 30 s at most 0.1 % of the time.
CRITERIA = {
    "best": lambda m: m["p_age_gt_5s"] <= 0.01,
    "good": lambda m: m["p_age_gt_10s"] <= 0.01,
    "hold": lambda m: m["p_age_gt_30s"] <= 0.001,
}


def share_tables(rows) -> dict:
    """Share of (cell, realisation) samples meeting each criterion."""
    groups = defaultdict(list)
    for site, setup, cond, inter, _, radio, where, _, *values in rows:
        groups[(site, setup, cond, inter, radio, where)].append(
            dict(zip(METRICS, values, strict=True))
        )
    out = {}
    for key, samples in groups.items():
        out[key] = {
            name: sum(test(m) for m in samples) / len(samples)
            for name, test in CRITERIA.items()
        } | {
            "worst_p_age_gt_5s": max(m["p_age_gt_5s"] for m in samples),
            "mean_age_s": sum(m["age_mean_s"] for m in samples) / len(samples),
            "uplink": sum(m["uplink_success"] for m in samples) / len(samples),
        }
    return out


def print_tables(shares: dict) -> None:
    radios = [r[0] for r in RADIOS]

    def table(title, site, axis_name, axis_values, fixed, where):
        print(f"\n{title}")
        width = max(9, *(len(str(v)) + 1 for v in axis_values))
        print(f"{'option':38s}" + "".join(f"{v!s:>{width}s}" for v in axis_values))
        for radio in radios:
            cells = []
            for value in axis_values:
                key = fixed | {axis_name: value}
                k = (site, key["setup"], key["cond"], key["inter"], radio, where)
                s = shares.get(k)
                cell = (
                    "-" if s is None else f"{100 * s['best']:.0f}/{100 * s['good']:.0f}"
                )
                cells.append(f"{cell:>{width}s}")
            print(f"{radio:38s}" + "".join(cells))

    print("Simulation, not a measurement. Cells: best/good, the share (%) of 5 m")
    print(
        "map cells x 6 realisations where P(age > 5 s) <= 1 % / P(age > 10 s) <= 1 %."
    )
    for where in ("front", "back"):
        table(
            f"Home, {where} lawn, FPCs upright, no interference: by wall loss (dB)",
            "home", "cond", WALL_DB,
            {"setup": "FPC, both upright", "inter": "none"}, where,
        )  # fmt: skip
    for wall in (12, 20, 30):
        table(
            f"Home, back lawn, {wall} dB walls, no interference: by antenna setup",
            "home", "setup", tuple(SETUPS),
            {"cond": wall, "inter": "none"}, "back",
        )  # fmt: skip
    table(
        "Home, back lawn, FPCs upright, 12 dB walls: by interference",
        "home", "inter", HOME_INTERFERENCE,
        {"setup": "FPC, both upright", "cond": 12}, "back",
    )  # fmt: skip
    for where in ("200 m", "300 m", "400 m"):
        table(
            f"Open field, {where} band, no interference: by base height (m), FPCs upright",
            "open", "cond", OPEN_HEIGHTS_M,
            {"setup": "FPC, both upright", "inter": "none"}, where,
        )  # fmt: skip
    table(
        "Open field, 300-400 m, base at 1 m, no interference: by antenna setup",
        "open", "setup", OPEN_SETUPS,
        {"cond": 1.0, "inter": "none"}, "400 m",
    )  # fmt: skip
    table(
        "Open field, 300-400 m, FPCs upright, light interference: by base height (m)",
        "open", "cond", OPEN_HEIGHTS_M,
        {"setup": "FPC, both upright", "inter": "light"}, "400 m",
    )  # fmt: skip


def cases() -> list[tuple]:
    home = itertools.product(
        ("home",), SETUPS, WALL_DB, HOME_INTERFERENCE, REALISATIONS
    )
    open_ = itertools.product(
        ("open",), OPEN_SETUPS, OPEN_HEIGHTS_M, OPEN_INTERFERENCE, REALISATIONS
    )
    keep = []
    for case in itertools.chain(home, open_):
        _, setup, _, interference, _ = case
        # Interference only with the plain setups, to keep the run short.
        if interference != "none" and setup not in (
            "FPC, both upright",
            "2 dBi rods upright",
        ):
            continue
        keep.append(case)
    return keep


def sweep(workers: int | None, json_path: str | None) -> None:
    with ProcessPoolExecutor(max_workers=workers) as pool:
        rows = [row for chunk in pool.map(run_case, cases()) for row in chunk]
    if json_path:
        with open(json_path, "w") as handle:
            json.dump(rows, handle)
    print_tables(share_tables(rows))


# -- closed form: orientation --------------------------------------------------

ORIENTATIONS = {
    "both upright": (prop.VERTICAL, prop.VERTICAL),
    "robot flat, broadside": (prop.VERTICAL, prop.horizontal_axis(math.pi / 2)),
    "robot flat, pointing at base": (prop.VERTICAL, prop.horizontal_axis(0.0)),
    "both flat, parallel, broadside": (
        prop.horizontal_axis(math.pi / 2),
        prop.horizontal_axis(math.pi / 2),
    ),
    "both flat, parallel, 45 deg": (
        prop.horizontal_axis(math.pi / 4),
        prop.horizontal_axis(math.pi / 4),
    ),
    "both flat, crossed": (prop.horizontal_axis(math.pi / 2), prop.horizontal_axis(0)),
}


def print_orientation() -> None:
    fpc = ANTENNAS["kit_fpc"]
    ground = prop.ground_preset("medium_dry", BAND_P_HZ, 0.03)
    print("Loss against both FPCs upright, two-ray over medium-dry ground (dB)")
    links = ((40, 4.5, ROBOT_HEIGHT_M), (100, 4.5, ROBOT_HEIGHT_M), (400, 1.0, 0.35))
    head = "".join(f"  {d} m, XPD {x:>2.0f}" for d, _, _ in links for x in (8, 15))
    print(f"{'orientation':32s}{head}")
    for name, (tx, rx) in ORIENTATIONS.items():
        cells = []
        for d, hb, hr in links:
            ref = prop.two_ray_loss_db(d, hb, hr, BAND_P_HZ, ground, fpc, fpc)
            for x in (8.0, 15.0):
                loss = prop.two_ray_loss_db(
                    d, hb, hr, BAND_P_HZ, ground, fpc, fpc, None, tx, rx, x
                )
                cells.append(f"{loss - ref:+14.1f}")
        print(f"{name:32s}" + "".join(cells))
    print("\ne.r.p. per antenna (band P keeps the firmware's 3 dB margin)")
    for name in ("kit_fpc", "rod_2dbi"):
        a = ANTENNAS[name]
        print(
            f"  {name:9s} band P {conducted_dbm('P', a):+.0f} dBm -> "
            f"{erp_dbm('P', a):5.2f} dBm e.r.p.; today's flags "
            f"{erp_dbm('P', a, True):5.2f} dBm; band O {erp_dbm('O', a):5.2f} dBm "
            f"= {10 ** (erp_dbm('O', a) / 10):.0f} mW"
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.rf_sim.site_study")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("orient", help="closed-form orientation losses and e.r.p.")
    run = sub.add_parser("sweep", help="Monte Carlo sweep of both sites")
    run.add_argument("--workers", type=int)
    run.add_argument("--json", help="write every per-cell result here")
    args = parser.parse_args(argv)
    if args.command == "orient":
        print_orientation()
    else:
        sweep(args.workers, args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
