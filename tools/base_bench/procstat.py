"""Linux /proc and cgroup v2 sampling: CPU seconds and resident memory."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

CLOCK_TICKS = os.sysconf("SC_CLK_TCK")


def _children(pid: int) -> list[int]:
    result = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        ppid = int(stat.rsplit(")", 1)[1].split()[1])
        if ppid == pid:
            child = int(entry.name)
            result.append(child)
            result.extend(_children(child))
    return result


def process_sample(pid: int, *, tree: bool = True) -> dict[str, float]:
    """CPU seconds (user+system) and RSS/HWM in KiB for a pid (and its tree)."""
    pids = [pid] + (_children(pid) if tree else [])
    cpu = rss = hwm = 0.0
    for item in pids:
        try:
            fields = Path(f"/proc/{item}/stat").read_text().rsplit(")", 1)[1].split()
            status = Path(f"/proc/{item}/status").read_text()
        except OSError:
            continue
        cpu += (int(fields[11]) + int(fields[12])) / CLOCK_TICKS
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                rss += int(line.split()[1])
            elif line.startswith("VmHWM:"):
                hwm += int(line.split()[1])
    return {"cpu_s": cpu, "rss_kib": rss, "hwm_kib": hwm, "pids": len(pids)}


def cgroup_dir_for_container(container_id: str) -> Path | None:
    for candidate in (
        Path(f"/sys/fs/cgroup/system.slice/docker-{container_id}.scope"),
        Path(f"/sys/fs/cgroup/docker/{container_id}"),
    ):
        if candidate.is_dir():
            return candidate
    return None


def cgroup_sample(directory: Path) -> dict[str, float]:
    cpu_usec = 0
    for line in (directory / "cpu.stat").read_text().splitlines():
        key, value = line.split()
        if key == "usage_usec":
            cpu_usec = int(value)
    current = int((directory / "memory.current").read_text())
    peak_path = directory / "memory.peak"
    peak = int(peak_path.read_text()) if peak_path.exists() else current
    anon = file_ = 0
    for line in (directory / "memory.stat").read_text().splitlines():
        key, value = line.split()
        if key == "anon":
            anon = int(value)
        elif key == "file":
            file_ = int(value)
    return {
        "cpu_s": cpu_usec / 1e6,
        "memory_current_kib": current / 1024,
        "memory_peak_kib": peak / 1024,
        "anon_kib": anon / 1024,
        "file_kib": file_ / 1024,
    }


def measure(sample, duration_s: float, interval_s: float = 1.0) -> dict[str, float]:
    """CPU percent over a window plus max/mean of the memory figures."""
    first = sample()
    peaks: dict[str, float] = {}
    sums: dict[str, float] = {}
    count = 0
    end = time.monotonic() + duration_s
    started = time.monotonic()
    last = first
    while time.monotonic() < end:
        time.sleep(interval_s)
        last = sample()
        count += 1
        for key, value in last.items():
            if key == "cpu_s":
                continue
            peaks[key] = max(peaks.get(key, 0.0), value)
            sums[key] = sums.get(key, 0.0) + value
    wall = time.monotonic() - started
    result = {
        "window_s": round(wall, 2),
        "cpu_s": round(last["cpu_s"] - first["cpu_s"], 4),
        "cpu_percent_of_one_core": round(
            100 * (last["cpu_s"] - first["cpu_s"]) / wall, 3
        ),
    }
    for key, peak in peaks.items():
        result[f"{key}_max"] = round(peak, 1)
        result[f"{key}_mean"] = round(sums[key] / max(count, 1), 1)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--pid", type=int)
    target.add_argument("--container", help="docker container id (full)")
    parser.add_argument("--duration", type=float, default=30.0)
    parser.add_argument("--no-tree", action="store_true")
    args = parser.parse_args()
    if args.pid:
        result = measure(
            lambda: process_sample(args.pid, tree=not args.no_tree), args.duration
        )
    else:
        directory = cgroup_dir_for_container(args.container)
        if directory is None:
            raise SystemExit("cgroup for container not found")
        result = measure(lambda: cgroup_sample(directory), args.duration)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
