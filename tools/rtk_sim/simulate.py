"""Run the correction-link variants through RTKLIB and report the results.

For each data window (see fetch.py) and variant:

1. The base file is filtered to the variant's content, interval and loss
   (rinex3.py); the rover file keeps the rover's signals at 1 Hz.
2. rnx2rtkp, built with the real-time pairing patch, processes the rover
   in kinematic mode, forward only: fix-and-hold, continuous and
   instantaneous AR over the whole window, and fix-and-hold cold starts at
   regular offsets for time to first fix.
3. Solutions are compared with the rover's truth position: a static,
   fix-and-hold solution over the whole window with every 1 s base epoch.

``run`` writes solution files under <workdir>/runs; ``report`` pools the
windows of each station pair and writes markdown tables and a JSON summary.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as _dt
import fnmatch
import gzip
import json
import shutil
import subprocess
import sys
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path

from tools.rtk_sim import fetch, metrics, rinex3, rtkconf

GPS_EPOCH = rinex3.GPS_EPOCH
FULL_RUNS = ("fh", "cont", "inst")
ARMODE = {"fh": "fix-and-hold", "cont": "continuous", "inst": "instantaneous"}
# Instantaneous (single-epoch) AR: RTKLIB-EX resets every phase bias each
# epoch. Its gate on the float position variance (pos2-arthres1, 0.1 m^2)
# would then block every attempt, so it is opened for these runs only.
RUN_EXTRA = {"inst": {"pos2-arthres1": "100"}}
GROUPS = {"MAR": ("mar-a", "mar-b"), "MET": ("met-a", "met-b")}


@dataclass(frozen=True)
class Variant:
    name: str
    interval: float = 1.0
    signals: str = "dual"
    systems: str = "GEC"
    cap: int = 0
    cap_mode: str = "cnr"
    loss: str = "none"
    loss_rate: float = 0.0
    burst: float = 1.0
    seed: int = 1

    def base_filter(self) -> rinex3.FilterSpec:
        return rinex3.FilterSpec(
            signal_set=self.signals,
            systems=self.systems,
            kinds="CLS",  # MSM4 carries code, phase and CNR, no Doppler
            cap=self.cap,
            cap_mode=self.cap_mode,
            interval=self.interval,
            loss=self.loss,
            loss_rate=self.loss_rate,
            burst=self.burst,
            seed=self.seed,
        )

    @property
    def frequencies(self) -> int:
        return 1 if self.signals == "single" else 2


# Content diets from docs/research/RANGE_OPTIONS.md, plus single frequency and
# GLONASS. "dual" = GPS L1/L2C, Galileo E1/E5b, BeiDou B1I/B2b(I).
DIETS = {
    "D0": {"systems": "GEC"},
    "D1": {"systems": "GEC", "cap": 10},
    "D2": {"systems": "GEC", "cap": 8},
    "D3": {"systems": "GE", "cap": 10},
    "D4": {"systems": "GE", "cap": 8},
    "D0R": {"systems": "GREC"},
    "D3R": {"systems": "GRE", "cap": 10},
    "SF0": {"systems": "GEC", "signals": "single"},
    "SF4": {"systems": "GE", "cap": 8, "signals": "single"},
    "F9P0": {"systems": "GEC", "signals": "f9p"},
}


def _variant(diet: str, interval: float, **kwargs) -> Variant:
    parts = [diet, f"{interval:g}s"]
    if kwargs.get("loss", "none") != "none":
        tag = {"random": "loss", "burst": "burst", "per-system": "pkt"}[kwargs["loss"]]
        parts.append(f"{tag}{round(kwargs['loss_rate'] * 100)}")
        if kwargs["loss"] == "burst":
            parts.append(f"b{kwargs['burst']:g}")
    if kwargs.get("cap_mode") == "sticky":
        parts.append("sticky")
    return Variant(name="-".join(parts), interval=interval, **DIETS[diet], **kwargs)


def default_variants() -> list[Variant]:
    out: list[Variant] = []
    for interval in (1, 2, 3, 5, 10, 15, 30, 60):
        out.append(_variant("D0", interval))
    for interval in (2, 5):
        for rate in (0.1, 0.3, 0.5):
            out.append(_variant("D0", interval, loss="random", loss_rate=rate))
    out.append(_variant("D0", 2, loss="burst", loss_rate=0.3, burst=5))
    out.append(_variant("D0", 5, loss="burst", loss_rate=0.3, burst=3))
    for diet in ("D1", "D2", "D3", "D4"):
        for interval in (1, 2, 3, 5):
            out.append(_variant(diet, interval))
    for interval in (1, 2, 5):
        out.append(_variant("SF0", interval))
    out.append(_variant("SF4", 2))
    out.append(_variant("D0R", 1))
    out.append(_variant("D0R", 5))
    out.append(_variant("D3R", 3))
    out.append(_variant("F9P0", 1))
    out.append(_variant("F9P0", 5))
    out.append(_variant("D3", 3, loss="random", loss_rate=0.1))
    out.append(_variant("D3", 3, loss="random", loss_rate=0.3))
    out.append(_variant("D2", 5, loss="random", loss_rate=0.1))
    out.append(_variant("D2", 5, loss="random", loss_rate=0.3))
    out.append(_variant("D4", 2, loss="random", loss_rate=0.3))
    out.append(_variant("D1", 5, loss="per-system", loss_rate=0.1))
    out.append(_variant("D1", 5, loss="per-system", loss_rate=0.3))
    out.append(_variant("D3", 3, loss="per-system", loss_rate=0.3))
    # The same packet loss when the robot drops every incomplete epoch: with
    # three constellations an epoch survives with probability (1 - p)^3.
    out.append(_variant("D1", 5, loss="random", loss_rate=1 - 0.9**3))
    out.append(_variant("D1", 5, loss="random", loss_rate=1 - 0.7**3))
    out.append(_variant("D4", 3, cap_mode="sticky"))
    out.append(_variant("D2", 5, cap_mode="sticky"))
    names = [v.name for v in out]
    if len(names) != len(set(names)):
        raise AssertionError("duplicate variant names")
    return out


# ---------------------------------------------------------------------------
# Time helpers


def window_bounds(window: fetch.Window) -> tuple[float, float]:
    day = _dt.datetime(window.year, 1, 1, tzinfo=rinex3.UTC) + _dt.timedelta(
        days=window.doy - 1, hours=window.first_hour
    )
    start = (day - GPS_EPOCH).total_seconds()
    return start, start + window.hours * 3600.0 - 1.0


def rtklib_time(seconds: float) -> list[str]:
    stamp = GPS_EPOCH + _dt.timedelta(seconds=seconds)
    return [stamp.strftime("%Y/%m/%d"), stamp.strftime("%H:%M:%S")]


def ttff_starts(start: float, end: float, step: float, length: float) -> list[float]:
    starts = []
    t = start
    while t + length - 1.0 <= end + 1e-6:
        starts.append(t)
        t += step
    return starts


# ---------------------------------------------------------------------------
# Running RTKLIB


def run_rtklib(
    binary: str,
    conf: Path,
    out: Path,
    rover: Path,
    base: Path,
    nav: Path,
    span: tuple[float, float] | None = None,
) -> None:
    cmd = [binary, "-x", "0", "-k", str(conf), "-o", str(out)]
    if span is not None:
        cmd += ["-ts", *rtklib_time(span[0]), "-te", *rtklib_time(span[1])]
    cmd += [str(rover), str(base), str(nav)]
    subprocess.run(
        cmd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=3600,
    )
    events = out.with_name(out.stem + "_events.pos")
    events.unlink(missing_ok=True)


def gzip_file(path: Path) -> Path:
    target = path.with_name(path.name + ".gz")
    with path.open("rb") as src, gzip.open(target, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    path.unlink()
    return target


def prepare_window(
    window: fetch.Window, data_dir: Path, run_dir: Path, binary: str
) -> dict:
    """Filter the rover file, build the full base file and the truth."""
    run_dir.mkdir(parents=True, exist_ok=True)
    info_path = run_dir / "window.json"
    if info_path.exists():
        return json.loads(info_path.read_text())
    src = data_dir / window.name
    start, end = window_bounds(window)
    rover = run_dir / "rover.obs"
    rinex3.filter_file(
        src / "rover.obs",
        rover,
        rinex3.FilterSpec(
            signal_set="dual", systems="GREC", kinds="CLDS", start=start, end=end
        ),
    )
    base = run_dir / "base_full.obs"
    rinex3.filter_file(
        src / "base.obs",
        base,
        rinex3.FilterSpec(
            signal_set="dual", systems="GEC", kinds="CLS", start=start, end=end
        ),
    )
    conf = rtkconf.write_config(
        run_dir / "truth.conf",
        mode="static",
        systems="GEC",
        antex=data_dir / "igs20.atx",
    )
    truth_pos = run_dir / "truth.pos"
    run_rtklib(binary, conf, truth_pos, rover, base, src / "brdc.nav")
    rows = metrics.read_pos(truth_pos)
    if not rows or rows[-1].q != metrics.Q_FIX:
        raise RuntimeError(f"{window.name}: static truth solution is not fixed")
    rover_times = [t for t in rinex3.epoch_times(rover) if start <= t <= end]
    base.unlink()
    info = {
        "window": asdict(window),
        "start": start,
        "end": end,
        "truth_xyz": list(rows[-1].xyz),
        "rover_epochs": len(rover_times),
        "rover_times_first_last": [rover_times[0], rover_times[-1]],
    }
    (run_dir / "rover_times.json").write_text(json.dumps(rover_times))
    info_path.write_text(json.dumps(info, indent=2) + "\n")
    return info


def run_variant(job: dict) -> dict:
    """Process one variant on one window (runs in a worker thread; the work is in rnx2rtkp)."""
    variant = Variant(**job["variant"])
    window = fetch.WINDOWS[job["window"]]
    data_dir = Path(job["data_dir"])
    run_dir = Path(job["run_dir"])
    out_dir = run_dir / variant.name
    done = out_dir / "done.json"
    stamp = {
        "variant": asdict(variant),
        "run_extra": RUN_EXTRA,
        "ttff": [job["ttff_step"], job["ttff_window"]],
    }
    if done.exists() and all(
        json.loads(done.read_text()).get(k) == v for k, v in stamp.items()
    ):
        return json.loads(done.read_text())
    out_dir.mkdir(parents=True, exist_ok=True)
    nav = data_dir / window.name / "brdc.nav"
    antex = data_dir / "igs20.atx"
    rover = run_dir / "rover.obs"
    info = json.loads((run_dir / "window.json").read_text())
    base = out_dir / "base.obs"
    spec = variant.base_filter()
    spec.start, spec.end = info["start"], info["end"]
    # independent loss pattern per window, reproducible
    spec.seed = variant.seed * 100003 + zlib.crc32(window.name.encode())
    base_epochs = rinex3.filter_file(data_dir / window.name / "base.obs", base, spec)
    base_times = rinex3.epoch_times(base)
    with gzip.open(out_dir / "base_times.json.gz", "wt") as handle:
        json.dump(base_times, handle)
    for run in FULL_RUNS:
        conf = rtkconf.write_config(
            out_dir / f"{run}.conf",
            armode=ARMODE[run],
            systems=variant.systems,
            frequencies=variant.frequencies,
            antex=antex,
            extra=RUN_EXTRA.get(run),
        )
        pos = out_dir / f"{run}.pos"
        run_rtklib(job["binary"], conf, pos, rover, base, nav)
        gzip_file(pos)
    ttff_dir = out_dir / "ttff"
    ttff_dir.mkdir(exist_ok=True)
    conf = out_dir / "fh.conf"
    for index, t0 in enumerate(
        ttff_starts(info["start"], info["end"], job["ttff_step"], job["ttff_window"])
    ):
        pos = ttff_dir / f"{index:03d}.pos"
        run_rtklib(
            job["binary"],
            conf,
            pos,
            rover,
            base,
            nav,
            (t0, t0 + job["ttff_window"] - 1.0),
        )
        gzip_file(pos)
    base.unlink()
    result = {**stamp, "window": window.name, "base_epochs": base_epochs}
    done.write_text(json.dumps(result, indent=2) + "\n")
    return result


def cmd_run(args: argparse.Namespace) -> int:
    variants = [
        v
        for v in default_variants()
        if any(fnmatch.fnmatch(v.name, p) for p in args.variant or ["*"])
    ]
    windows = args.window or sorted(fetch.WINDOWS)
    jobs = []
    for name in windows:
        run_dir = args.workdir / "runs" / name
        print(f"preparing {name}", file=sys.stderr)
        prepare_window(fetch.WINDOWS[name], args.data_dir, run_dir, args.rnx2rtkp)
        for variant in variants:
            jobs.append(
                {
                    "variant": asdict(variant),
                    "window": name,
                    "data_dir": str(args.data_dir),
                    "run_dir": str(run_dir),
                    "binary": args.rnx2rtkp,
                    "ttff_step": args.ttff_step,
                    "ttff_window": args.ttff_window,
                }
            )
    failures = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(run_variant, job): job for job in jobs}
        for count, future in enumerate(concurrent.futures.as_completed(futures), 1):
            job = futures[future]
            try:
                future.result()
                status = "ok"
            except (
                OSError,
                ValueError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as exc:
                failures += 1
                status = f"FAILED: {exc}"
            print(
                f"[{count}/{len(jobs)}] {job['window']} {job['variant']['name']} {status}",
                file=sys.stderr,
            )
    return 1 if failures else 0


def cmd_pairing(args: argparse.Namespace) -> int:
    """Run stock and patched binaries on sparse variants and compare pairing."""
    window = fetch.WINDOWS[args.window[0] if args.window else "mar-a"]
    run_dir = args.workdir / "runs" / window.name
    info = prepare_window(window, args.data_dir, run_dir, args.rnx2rtkp)
    out_root = args.workdir / "pairing" / window.name
    out_root.mkdir(parents=True, exist_ok=True)
    truth = info["truth_xyz"]
    results = []
    names = args.variant or ["D0-5s-loss30", "D0-15s"]
    for variant in default_variants():
        if variant.name not in names:
            continue
        base = out_root / f"{variant.name}.obs"
        spec = variant.base_filter()
        spec.start, spec.end = info["start"], info["end"]
        rinex3.filter_file(args.data_dir / window.name / "base.obs", base, spec)
        base_times = rinex3.epoch_times(base)
        conf = rtkconf.write_config(
            out_root / f"{variant.name}.conf",
            systems=variant.systems,
            frequencies=variant.frequencies,
            antex=args.data_dir / "igs20.atx",
        )
        for label, binary in (
            ("stock", args.stock_rnx2rtkp),
            ("patched", args.rnx2rtkp),
        ):
            pos = out_root / f"{variant.name}-{label}.pos"
            run_rtklib(
                binary,
                conf,
                pos,
                run_dir / "rover.obs",
                base,
                args.data_dir / window.name / "brdc.nav",
            )
            rows = metrics.read_pos(pos)
            check = metrics.check_pairing(rows, base_times)
            summary = metrics.run_metrics(rows, truth, info["rover_epochs"]).summary()
            results.append(
                {"variant": variant.name, "binary": label, **asdict(check), **summary}
            )
        base.unlink()
    (out_root / "pairing.json").write_text(json.dumps(results, indent=2) + "\n")
    for row in results:
        print(
            f"{row['variant']:<16} {row['binary']:<8} checked={row['checked']} future={row['future']} "
            f"mismatched={row['mismatched']} max_age={row['max_age']:.0f} fix={row['fix_ratio']:.4f}"
        )
    return 0


# ---------------------------------------------------------------------------
# Reporting


def _add_pairing(
    a: metrics.PairingCheck, b: metrics.PairingCheck
) -> metrics.PairingCheck:
    return metrics.PairingCheck(
        a.checked + b.checked,
        a.future + b.future,
        a.mismatched + b.mismatched,
        max(a.max_age, b.max_age),
    )


def variant_report(
    workdir: Path, windows: tuple[str, ...], variant: Variant
) -> dict | None:
    pooled: dict[str, metrics.RunMetrics] = {}
    first_fixes: list[metrics.FirstFix] = []
    pairing = metrics.PairingCheck(0, 0, 0, 0.0)
    base_epochs = 0
    ttff_window = None
    for name in windows:
        run_dir = workdir / "runs" / name
        out_dir = run_dir / variant.name
        if not (out_dir / "done.json").exists():
            return None
        info = json.loads((run_dir / "window.json").read_text())
        truth = info["truth_xyz"]
        base_epochs += json.loads((out_dir / "done.json").read_text())["base_epochs"]
        with gzip.open(out_dir / "base_times.json.gz", "rt") as handle:
            base_times = json.load(handle)
        for run in FULL_RUNS:
            rows = metrics.read_pos(out_dir / f"{run}.pos.gz")
            result = metrics.run_metrics(rows, truth, info["rover_epochs"])
            pooled[run] = pooled[run].merge(result) if run in pooled else result
            pairing = _add_pairing(pairing, metrics.check_pairing(rows, base_times))
        rover_times = json.loads((run_dir / "rover_times.json").read_text())
        for path in sorted((out_dir / "ttff").glob("*.pos.gz")):
            rows = metrics.read_pos(path)
            index = int(path.name.split(".")[0])
            # cold start time = first rover epoch at or after the nominal start
            nominal = info["start"] + index * _ttff_step(workdir)
            start = next(t for t in rover_times if t >= nominal - 1e-3)
            first_fixes.append(metrics.first_fix(rows, start, truth))
            pairing = _add_pairing(pairing, metrics.check_pairing(rows, base_times))
        ttff_window = _ttff_window(workdir)
    return {
        "variant": asdict(variant),
        "base_epochs": base_epochs,
        "runs": {run: pooled[run].summary() for run in FULL_RUNS},
        "ttff": metrics.ttff_summary(first_fixes, ttff_window or 0.0),
        "pairing": asdict(pairing),
    }


def _settings(workdir: Path) -> dict:
    path = workdir / "settings.json"
    return (
        json.loads(path.read_text())
        if path.exists()
        else {"ttff_step": 300.0, "ttff_window": 600.0}
    )


def _ttff_step(workdir: Path) -> float:
    return float(_settings(workdir)["ttff_step"])


def _ttff_window(workdir: Path) -> float:
    return float(_settings(workdir)["ttff_window"])


def _fmt(value, kind: str) -> str:
    if value is None:
        return "–"
    if kind == "pct":
        return f"{100 * value:.1f}"
    if kind == "pct2":
        return f"{100 * value:.2f}"
    if kind == "cm":
        return f"{100 * value:.1f}"
    if kind == "s":
        return f"{value:.0f}"
    return str(value)


COLUMNS = (
    ("Fix %", lambda r: r["runs"]["fh"]["fix_ratio"], "pct"),
    ("H95 fix (cm)", lambda r: r["runs"]["fh"]["h95_fix"], "cm"),
    ("V95 fix (cm)", lambda r: r["runs"]["fh"]["v95_fix"], "cm"),
    ("H95 all (cm)", lambda r: r["runs"]["fh"]["h95_all"], "cm"),
    ("Wrong >5 cm %", lambda r: r["runs"]["fh"]["wrong5"], "pct2"),
    ("Wrong >10 cm %", lambda r: r["runs"]["fh"]["wrong10"], "pct2"),
    ("Cont fix %", lambda r: r["runs"]["cont"]["fix_ratio"], "pct"),
    ("Inst fix %", lambda r: r["runs"]["inst"]["fix_ratio"], "pct"),
    ("Inst wrong >10 cm %", lambda r: r["runs"]["inst"]["wrong10"], "pct2"),
    ("TTFF50 (s)", lambda r: r["ttff"]["ttff50"], "s"),
    ("TTFF90 (s)", lambda r: r["ttff"]["ttff90"], "s"),
    (
        "No fix",
        lambda r: (
            f"{r['ttff']['starts'] - r['ttff']['fixed_starts']}/{r['ttff']['starts']}"
        ),
        "str",
    ),
    ("Mean age (s)", lambda r: r["runs"]["fh"]["mean_age"], "age"),
)


def markdown_table(reports: list[dict]) -> str:
    head = "| Variant | " + " | ".join(c[0] for c in COLUMNS) + " |"
    sep = "| --- | " + " | ".join("---:" for _ in COLUMNS) + " |"
    lines = [head, sep]
    for report in reports:
        cells = []
        for _title, getter, kind in COLUMNS:
            value = getter(report)
            cells.append(
                f"{value:.1f}"
                if kind == "age" and value is not None
                else _fmt(value, kind)
            )
        lines.append(f"| {report['variant']['name']} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    variants = default_variants()
    summary: dict[str, list[dict]] = {}
    sections = []
    for group, windows in GROUPS.items():
        selected = tuple(
            w for w in windows if (args.workdir / "runs" / w / "window.json").exists()
        )
        if not selected:
            continue
        reports = [
            r
            for r in (variant_report(args.workdir, selected, v) for v in variants)
            if r is not None
        ]
        summary[group] = reports
        pairing_future = sum(r["pairing"]["future"] for r in reports)
        pairing_mismatch = sum(r["pairing"]["mismatched"] for r in reports)
        pairing_checked = sum(r["pairing"]["checked"] for r in reports)
        sections.append(
            f"## {group} ({', '.join(selected)})\n\n"
            f"Pairing check over every run of every variant: {pairing_checked} relative epochs, "
            f"{pairing_future} used a later base epoch, {pairing_mismatch} differ from the latest earlier base epoch.\n\n"
            + markdown_table(reports)
        )
    (args.workdir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    text = "# RTK correction simulation results\n\n" + "\n\n".join(sections) + "\n"
    (args.workdir / "report.md").write_text(text)
    print(text)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "pairing", "report"):
        p = sub.add_parser(name)
        p.add_argument("--workdir", required=True, type=Path)
        if name in ("run", "pairing"):
            p.add_argument("--data-dir", required=True, type=Path)
            p.add_argument(
                "--rnx2rtkp",
                required=True,
                help="rnx2rtkp built with the real-time pairing patch",
            )
            p.add_argument("--window", action="append", choices=sorted(fetch.WINDOWS))
            p.add_argument(
                "--variant", action="append", help="variant name or glob (repeatable)"
            )
        if name == "run":
            p.add_argument("--jobs", type=int, default=4)
            p.add_argument("--ttff-step", type=float, default=300.0)
            p.add_argument("--ttff-window", type=float, default=600.0)
        if name == "pairing":
            p.add_argument(
                "--stock-rnx2rtkp",
                required=True,
                help="unpatched rnx2rtkp for comparison",
            )
    args = parser.parse_args(argv)
    args.workdir.mkdir(parents=True, exist_ok=True)
    if args.command == "run":
        settings = {"ttff_step": args.ttff_step, "ttff_window": args.ttff_window}
        path = args.workdir / "settings.json"
        if path.exists() and json.loads(path.read_text()) != settings:
            parser.error(
                "TTFF settings differ from the existing workdir; use a new workdir"
            )
        path.write_text(json.dumps(settings) + "\n")
        return cmd_run(args)
    if args.command == "pairing":
        return cmd_pairing(args)
    return cmd_report(args)


if __name__ == "__main__":
    raise SystemExit(main())
