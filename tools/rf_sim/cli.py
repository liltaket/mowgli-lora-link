"""Command line: ``python -m tools.rf_sim {run,fit,options}``."""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict, replace
from pathlib import Path

from . import report
from .fit import FitError, fit, format_fit, load_samples
from .options import OPTIONS
from .receiver import RECEIVERS, Interference
from .scenario import ScenarioError, load_scenario
from .simulate import link_table, simulate


def _clean(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def apply_overrides(scenario, args):
    """Sensitivity overrides from the command line."""
    env = scenario.environment
    env_changes = {}
    if args.sigma_db is not None:
        env_changes["shadowing_sigma_db"] = args.sigma_db
    if args.decorrelation_m is not None:
        env_changes["decorrelation_m"] = args.decorrelation_m
    if args.k_factor_db is not None:
        env_changes["k_factor_db"] = args.k_factor_db
    if args.vegetation_model is not None:
        env_changes["vegetation_model"] = args.vegetation_model
    if args.extra_loss_db is not None:
        env_changes["excess_loss_db"] = args.extra_loss_db
    if args.interference_occupancy is not None:
        burst = Interference(
            args.interference_occupancy,
            0.1,
            args.interference_dbm,
            args.interference_sigma_db,
        )
        env_changes["robot_interference"] = burst
        env_changes["base_interference"] = burst
    changes = {}
    if env_changes:
        changes["environment"] = replace(env, **env_changes)
    if args.base_height_m is not None:
        changes["base_height_m"] = args.base_height_m
    if args.robot_height_m is not None:
        changes["robot"] = replace(scenario.robot, antenna_height_m=args.robot_height_m)
    if args.runs is not None or args.seed is not None:
        sim = scenario.simulation
        changes["simulation"] = replace(
            sim,
            runs=sim.runs if args.runs is None else args.runs,
            seed=sim.seed if args.seed is None else args.seed,
        )
    return replace(scenario, **changes) if changes else scenario


def _positive(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.rf_sim",
        description="Monte Carlo RF link simulator for the RTCM correction link "
        "(simulation, not a measurement)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="simulate a scenario")
    run.add_argument("scenario", type=Path)
    run.add_argument("--option", action="append", help="only these options")
    run.add_argument(
        "--receiver",
        action="append",
        choices=sorted(RECEIVERS),
        help="only these receiver setups",
    )
    run.add_argument("--seed", type=int)
    run.add_argument("--runs", type=int)
    run.add_argument("--csv", type=Path, help="per-position results")
    run.add_argument("--json", type=Path, help="full results")
    run.add_argument("--svg", type=Path, help="directory for one SVG map per result")
    sens = run.add_argument_group("sensitivity overrides")
    sens.add_argument("--base-height-m", type=_positive)
    sens.add_argument("--robot-height-m", type=_positive)
    sens.add_argument("--sigma-db", type=float)
    sens.add_argument("--decorrelation-m", type=_positive)
    sens.add_argument("--k-factor-db", type=float)
    sens.add_argument("--vegetation-model", choices=("p833", "weissberger"))
    sens.add_argument(
        "--extra-loss-db",
        type=float,
        help="fixed excess loss on every path (grass, mower body, mismatch)",
    )
    sens.add_argument(
        "--interference-occupancy",
        type=float,
        help="co-channel burst occupancy at both receivers (0..0.99)",
    )
    sens.add_argument("--interference-dbm", type=float, default=-110.0)
    sens.add_argument("--interference-sigma-db", type=float, default=10.0)

    fit_cmd = sub.add_parser("fit", help="fit path loss to a range_probe log")
    fit_cmd.add_argument("log", type=Path, help="range_probe --csv or --report file")
    fit_cmd.add_argument(
        "--tx-erp-dbm", type=float, default=6.99, help="transmitter e.r.p. (5 mW)"
    )
    fit_cmd.add_argument(
        "--rx-gain-dbi",
        type=float,
        default=2.15,
        help="receive antenna gain minus cable loss",
    )
    fit_cmd.add_argument("--d0-m", type=_positive, default=1.0)
    fit_cmd.add_argument("--local-mean-m", type=_positive, default=5.0)
    fit_cmd.add_argument("--min-distance-m", type=float, default=2.0)
    fit_cmd.add_argument("--bin-m", type=_positive, default=25.0)
    fit_cmd.add_argument(
        "--max-bin-per",
        type=float,
        default=0.10,
        help="exclude distance bins with a higher packet error rate (censoring)",
    )
    fit_cmd.add_argument("--rssi-is-signal", action="store_true")
    fit_cmd.add_argument("--json", action="store_true")

    sub.add_parser("options", help="list built-in radio options")
    return parser


def _run(args) -> int:
    scenario = apply_overrides(load_scenario(args.scenario), args)
    options = list(scenario.options)
    if args.option:
        known = {o.name: o for o in options} | OPTIONS
        unknown = [name for name in args.option if name not in known]
        if unknown:
            print(f"unknown option(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        options = [known[name] for name in args.option]
    receivers = list(scenario.receivers)
    if args.receiver:
        receivers = [RECEIVERS[name] for name in args.receiver]
    if args.interference_occupancy is not None and not (
        0 <= args.interference_occupancy <= 0.99
    ):
        print("--interference-occupancy must be in 0..0.99", file=sys.stderr)
        return 2
    results = []
    for option in options:
        table = link_table(scenario, option)
        for rx in receivers:
            results.append(simulate(scenario, option, rx, table=table))
    print(report.format_report(scenario, results))
    if args.csv:
        report.write_csv(args.csv, results)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "label": report.LABEL,
            "scenario": scenario.name,
            "seed": scenario.simulation.seed,
            "runs": scenario.simulation.runs,
            "results": [asdict(r) for r in results],
        }
        args.json.write_text(json.dumps(_clean(payload), indent=1) + "\n")
    if args.svg:
        args.svg.mkdir(parents=True, exist_ok=True)
        for r in results:
            name = f"{scenario.name}_{r.option}_{r.receiver}.svg"
            (args.svg / name).write_text(report.svg_map(scenario, r))
    return 0


def _fit(args) -> int:
    samples = load_samples(args.log)
    result = fit(
        samples,
        tx_erp_dbm=args.tx_erp_dbm,
        rx_gain_dbi=args.rx_gain_dbi,
        d0_m=args.d0_m,
        local_mean_m=args.local_mean_m,
        min_distance_m=args.min_distance_m,
        max_bin_per=args.max_bin_per,
        bin_m=args.bin_m,
        rssi_is_signal=args.rssi_is_signal,
    )
    if args.json:
        print(json.dumps(_clean(result), indent=2))
    else:
        print(format_fit(result))
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            return _run(args)
        if args.command == "fit":
            return _fit(args)
    except (ScenarioError, FitError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for option in OPTIONS.values():
        print(
            f"{option.name:12} {option.description} "
            f"(base airtime {100 * option.base_airtime_fraction:.1f} %)"
        )
    return 0
