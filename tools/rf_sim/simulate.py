"""Monte Carlo engine: one option and receiver setup over a scenario.

Per run a new shadowing field is drawn (shared by all options and both link
directions, so options are compared on the same garden).  The base sends each
epoch's fragments back to back; the robot decodes each packet with
probability ``1 - PER(SINR)`` where

``SINR = P_rx - shadow + 10 log10(g_fade) - (N + I)``

``P_rx`` is the deterministic received power (e.r.p. + 2.15 dB, propagation
loss with antenna patterns, obstacle excess, receive antenna peak gain), the
shadow value is taken at the robot's position, ``g_fade`` is the packet's
Rician/Rayleigh power gain and ``I`` an interference burst if one overlaps.
An MSM frame is lost if any fragment is lost; an epoch is complete when all
its MSM frames arrive.  The robot answers with telemetry in the quiet window
after the burst, as ``host/mowgli_lora/robot_control.py`` does.

Robot layouts: ``points`` keeps the robot still at each point for
``dwell_s`` per run; ``path`` moves it along a polyline at ``speed_m_s``,
back and forth, for ``duration_s`` per run.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from functools import cache
from itertools import pairwise

from tools.lora_usb.airtime import TELEMETRY_AIR_BYTES
from tools.lora_usb.profiles import link_timing

from . import propagation as prop
from .fading import FadingProcess, ShadowField
from .geometry import obstruction
from .lora_per import PerTable
from .options import RadioOption
from .receiver import ReceiverSetup, db_to_lin, lin_to_db, noise_dbm
from .scenario import Scenario
from .terrain import terrain_path
from .traffic import (
    ROBOT_GAP_S,
    DutyCycleGovernor,
    Epoch,
    build_schedule,
    max_window_airtime,
    telemetry_airtime_s,
)

AGE_THRESHOLDS_S = (2.0, 5.0, 10.0, 30.0)
#: Reach criterion for points layouts: P(age > 10 s) at most 1 %.
REACH_AGE_S = 10.0
REACH_MAX_FRACTION = 0.01
_PER_TABLE = PerTable()


# ---------------------------------------------------------------------------
# Positions and deterministic link budget
# ---------------------------------------------------------------------------


def discretise_path(points, step_m: float):
    """Points every ``step_m`` along a polyline and their path distance."""
    out = [points[0]]
    dist = [0.0]
    for (x0, y0), (x1, y1) in pairwise(points):
        seg = math.hypot(x1 - x0, y1 - y0)
        n = max(1, math.ceil(seg / step_m))
        for i in range(1, n + 1):
            f = i / n
            out.append((x0 + (x1 - x0) * f, y0 + (y1 - y0) * f))
            dist.append(dist[-1] + seg / n)
    return out, dist


@dataclass
class LinkTable:
    """Per-position deterministic received powers and LOS flags."""

    positions: list
    distances_m: list
    downlink_dbm: list
    uplink_dbm: list
    nlos: list


def _compass(deg: float) -> tuple[float, float]:
    """Plan unit vector of a compass bearing (0 = +y, 90 = +x)."""
    rad = math.radians(deg)
    return math.sin(rad), math.cos(rad)


def antenna_axes(scenario: Scenario, robot_xy, heading_xy) -> tuple:
    """Base and robot antenna axes in the base-to-robot link frame."""
    bx, by = scenario.base_xy
    dx, dy = robot_xy[0] - bx, robot_xy[1] - by
    d = math.hypot(dx, dy)
    ux, uy = (dx / d, dy / d) if d > 1e-9 else (1.0, 0.0)

    def link_frame(wx, wy):
        return (wx * ux + wy * uy, -wx * uy + wy * ux, 0.0)

    base = prop.VERTICAL
    if scenario.base_antenna_axis == "horizontal":
        base = link_frame(*_compass(scenario.base_antenna_bearing_deg))
    robot = prop.VERTICAL
    if scenario.robot.antenna_axis == "horizontal":
        hx, hy = heading_xy
        a = math.radians(scenario.robot.antenna_mount_deg)
        # Rotate the heading clockwise by the mount angle (compass sense).
        wx = hx * math.cos(a) + hy * math.sin(a)
        wy = -hx * math.sin(a) + hy * math.cos(a)
        robot = link_frame(wx, wy)
    return base, robot


def headings(scenario: Scenario, positions) -> list:
    """Plan unit heading at each position: along the path, else fixed."""
    if scenario.robot.mode != "path" or len(positions) < 2:
        return [_compass(scenario.robot.heading_deg)] * len(positions)
    out: list = [None] * len(positions)
    for i in range(len(positions) - 1):
        dx = positions[i + 1][0] - positions[i][0]
        dy = positions[i + 1][1] - positions[i][1]
        n = math.hypot(dx, dy)
        if n > 1e-9:
            out[i] = (dx / n, dy / n)
    # Repeated points and the last point keep the heading before them.
    last = next((h for h in out if h is not None), _compass(0.0))
    for i, h in enumerate(out):
        last = out[i] = h or last
    return out


def propagation_loss_db(
    scenario: Scenario,
    option: RadioOption,
    robot_xy,
    rx_antenna,
    tx_antenna,
    heading_xy=(0.0, 1.0),
) -> tuple[float, bool]:
    env = scenario.environment
    bx, by = scenario.base_xy
    d = max(math.hypot(robot_xy[0] - bx, robot_xy[1] - by), 0.5)
    hb, hr = scenario.base_height_m, scenario.robot.antenna_height_m
    f = option.frequency_hz
    base_axis, robot_axis = antenna_axes(scenario, robot_xy, heading_xy)
    terrain_db = 0.0
    if scenario.terrain is not None:
        path = terrain_path(
            scenario.terrain, scenario.base_xy, hb, robot_xy, hr, prop.wavelength_m(f)
        )
        hb, hr, terrain_db = (
            path.base_height_m,
            path.robot_height_m,
            path.diffraction_db,
        )
    if env.propagation == "two_ray":
        loss = prop.two_ray_loss_db(
            d,
            hb,
            hr,
            f,
            env.ground.at(f),
            tx_antenna,
            rx_antenna,
            tx_axis=base_axis,
            rx_axis=robot_axis,
            xpd_db=env.xpd_db,
        )
    else:
        if env.propagation == "free_space":
            loss = prop.free_space_loss_db(math.hypot(d, hb - hr), f)
        else:
            loss = prop.log_distance_loss_db(
                d, env.path_loss_exponent, env.loss_at_d0_db, env.d0_m
            )
        if base_axis != prop.VERTICAL or robot_axis != prop.VERTICAL:
            loss += prop.orientation_loss_db(
                d, hb, hr, tx_antenna, rx_antenna, base_axis, robot_axis, env.xpd_db
            )
    block = obstruction(
        scenario.base_xy,
        scenario.base_height_m,
        robot_xy,
        scenario.robot.antenna_height_m,
        scenario.obstacles,
        f,
        env.vegetation_model,
    )
    return loss + terrain_db + block.excess_db + env.excess_loss_db, block.nlos


def link_table(scenario: Scenario, option: RadioOption) -> LinkTable:
    robot = scenario.robot
    if robot.mode == "path":
        positions, _ = discretise_path(robot.points, scenario.simulation.path_step_m)
    else:
        positions = list(robot.points)
    bx, by = scenario.base_xy
    down, up, nlos, dist = [], [], [], []
    for xy, heading in zip(positions, headings(scenario, positions), strict=True):
        loss, blocked = propagation_loss_db(
            scenario, option, xy, option.robot_antenna, option.base_antenna, heading
        )
        eirp_base = option.base_erp_dbm + prop.DIPOLE_GAIN_DBI
        eirp_robot = option.robot_erp_dbm + prop.DIPOLE_GAIN_DBI
        down.append(eirp_base - loss + option.robot_antenna.gain_dbi)
        up.append(eirp_robot - loss + option.base_antenna.gain_dbi)
        nlos.append(blocked)
        dist.append(math.hypot(xy[0] - bx, xy[1] - by))
    return LinkTable(positions, dist, down, up, nlos)


# ---------------------------------------------------------------------------
# Correction age
# ---------------------------------------------------------------------------


@dataclass
class AgeStats:
    total_s: float = 0.0
    above_s: dict = field(default_factory=lambda: dict.fromkeys(AGE_THRESHOLDS_S, 0.0))
    integral: float = 0.0
    max_age_s: float = 0.0

    def add_segment(self, a: float, b: float, epoch_time: float) -> None:
        """Robot time ``[a, b)`` during which the newest epoch is ``epoch_time``."""
        if b <= a:
            return
        self.total_s += b - a
        self.integral += ((b - epoch_time) ** 2 - (a - epoch_time) ** 2) / 2
        self.max_age_s = max(self.max_age_s, b - epoch_time)
        for x in AGE_THRESHOLDS_S:
            self.above_s[x] += max(0.0, b - max(a, epoch_time + x))

    def merge(self, other: AgeStats) -> None:
        self.total_s += other.total_s
        self.integral += other.integral
        self.max_age_s = max(self.max_age_s, other.max_age_s)
        for x in AGE_THRESHOLDS_S:
            self.above_s[x] += other.above_s[x]

    def fraction_above(self, x: float) -> float:
        return self.above_s[x] / self.total_s if self.total_s else math.nan

    @property
    def mean_age_s(self) -> float:
        return self.integral / self.total_s if self.total_s else math.nan


def age_segments(arrivals, start: float, end: float, initial_epoch: float):
    """Yield ``(a, b, epoch_time)`` covering ``[start, end)``.

    ``arrivals`` are ``(arrival_time, epoch_time)`` of complete epochs in
    arrival order.  Before the first arrival the newest correction is taken to
    be ``initial_epoch``.
    """
    current = initial_epoch
    cursor = start
    for arrival, epoch_time in arrivals:
        if arrival <= start:
            current = max(current, epoch_time)
            continue
        if arrival >= end:
            break
        yield cursor, arrival, current
        cursor = arrival
        current = max(current, epoch_time)
    yield cursor, end, current


# ---------------------------------------------------------------------------
# Accumulators
# ---------------------------------------------------------------------------


@dataclass
class Tally:
    epochs: int = 0
    epochs_sent: int = 0
    epochs_complete: int = 0
    frames: int = 0
    frames_ok: int = 0
    packets: int = 0
    packets_ok: int = 0
    uplink: int = 0
    uplink_ok: int = 0
    uplink_skipped: int = 0
    snr_sum: float = 0.0
    snr_count: int = 0
    age: AgeStats = field(default_factory=AgeStats)

    def merge(self, other: Tally) -> None:
        for name in (
            "epochs",
            "epochs_sent",
            "epochs_complete",
            "frames",
            "frames_ok",
            "packets",
            "packets_ok",
            "uplink",
            "uplink_ok",
            "uplink_skipped",
            "snr_count",
        ):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.snr_sum += other.snr_sum
        self.age.merge(other.age)

    def summary(self) -> dict:
        def ratio(a, b):
            return a / b if b else math.nan

        return {
            "epochs": self.epochs,
            "epoch_delivery": ratio(self.epochs_complete, self.epochs),
            "epoch_delivery_of_sent": ratio(self.epochs_complete, self.epochs_sent),
            "epochs_skipped": ratio(self.epochs - self.epochs_sent, self.epochs),
            "frame_delivery": ratio(self.frames_ok, self.frames),
            "packet_delivery": ratio(self.packets_ok, self.packets),
            "uplink_success": ratio(self.uplink_ok, self.uplink),
            "uplink_skipped": self.uplink_skipped,
            "mean_snr_db": ratio(self.snr_sum, self.snr_count),
            "age_mean_s": self.age.mean_age_s,
            "age_max_s": self.age.max_age_s,
            **{
                f"p_age_gt_{x:g}s": self.age.fraction_above(x) for x in AGE_THRESHOLDS_S
            },
        }


# ---------------------------------------------------------------------------
# One timeline
# ---------------------------------------------------------------------------


@dataclass
class _Link:
    downlink_dbm: float
    uplink_dbm: float
    shadow_db: float
    k_linear: float


class _Simulator:
    def __init__(self, scenario: Scenario, option: RadioOption, rx: ReceiverSetup):
        self.scenario = scenario
        self.option = option
        env = scenario.environment
        f = option.frequency_hz
        bw = option.phy.bandwidth_hz
        fa = env.external_fa_db(f)
        self.noise_robot_mw = db_to_lin(
            noise_dbm(
                bw,
                rx.system_noise_figure_db(
                    option.robot_antenna.cable_loss_db,
                    True,
                    option.radio_noise_figure_db,
                ),
                fa,
            )
        )
        self.noise_base_mw = db_to_lin(
            noise_dbm(
                bw,
                rx.system_noise_figure_db(
                    option.base_antenna.cable_loss_db,
                    False,
                    option.radio_noise_figure_db,
                ),
                fa,
            )
        )
        self.k_los = db_to_lin(env.k_factor_db)
        self.k_nlos = (
            0.0 if env.nlos_k_factor_db is None else db_to_lin(env.nlos_k_factor_db)
        )
        self.wavelength = prop.wavelength_m(f)
        self.telemetry_s = telemetry_airtime_s(option.phy)
        self.tele_table = _PER_TABLE.table(option.phy, TELEMETRY_AIR_BYTES)
        self.tables: dict[int, list[float]] = {}

    def _table(self, size: int) -> list[float]:
        table = self.tables.get(size)
        if table is None:
            table = self.tables[size] = _PER_TABLE.table(self.option.phy, size)
        return table

    def run_timeline(
        self,
        epochs: list[Epoch],
        link_at,
        rng: random.Random,
        start: float,
        end: float,
        speed: float,
        tally_for,
    ) -> None:
        """Simulate ``epochs`` (times in ``[start, end)`` are measured).

        ``link_at(t)`` gives the ``_Link`` and position key at time ``t``;
        ``tally_for(key)`` returns the accumulator for a position key.
        """
        env = self.scenario.environment
        option = self.option
        fading = FadingProcess(rng, self.wavelength, env.doppler_floor_hz)
        robot_gov = (
            DutyCycleGovernor(option.governor_target or option.duty_limit)
            if option.duty_limit is not None
            else None
        )
        quiet_s = link_timing(option.phy).uplink_quiet_s
        tele_interval = option.telemetry_interval_s
        next_tele = start if tele_interval > 0 else math.inf
        arrivals: list[tuple[float, float]] = []
        robot_interf = env.robot_interference
        base_interf = env.base_interference
        lookup = _PER_TABLE.lookup

        def receive(t, duration, power_dbm, noise_mw, interf, link, table):
            gain = fading.power_gain(t, link.k_linear, speed)
            noise = noise_mw + interf.sample_mw(rng, duration)
            snr = power_dbm - link.shadow_db + lin_to_db(gain) - lin_to_db(noise)
            return rng.random() >= lookup(table, snr)

        for epoch in epochs:
            measured = start <= epoch.time < end
            link0, key0 = link_at(epoch.time)
            tally = tally_for(key0) if measured else None
            if tally is not None:
                tally.epochs += 1
                tally.frames += epoch.msm_frames
                tally.snr_sum += (
                    link0.downlink_dbm
                    - link0.shadow_db
                    - lin_to_db(self.noise_robot_mw)
                )
                tally.snr_count += 1
            burst_end = epoch.end
            heard_end = False
            window_open = -math.inf
            if epoch.sent:
                lost_frames = set()
                for index, packet in enumerate(epoch.packets):
                    mid = packet.start + packet.duration / 2
                    link, _ = link_at(mid)
                    ok = receive(
                        packet.start,
                        packet.duration,
                        link.downlink_dbm,
                        self.noise_robot_mw,
                        robot_interf,
                        link,
                        self._table(packet.size),
                    )
                    if tally is not None:
                        tally.packets += 1
                        tally.packets_ok += ok
                    if not ok and packet.frame_index >= 0:
                        lost_frames.add(packet.frame_index)
                    if index == len(epoch.packets) - 1:
                        heard_end = ok
                complete = not lost_frames
                if tally is not None:
                    tally.epochs_sent += 1
                    tally.frames_ok += epoch.msm_frames - len(lost_frames)
                    tally.epochs_complete += complete
                if complete:
                    arrivals.append((burst_end, epoch.time))
                window_open = burst_end + (ROBOT_GAP_S if heard_end else quiet_s)
            # Telemetry: due samples wait for the quiet window after a burst.
            next_epoch = epoch.time + option.interval_s
            while next_tele < next_epoch:
                t_tx = max(next_tele, window_open)
                if t_tx + self.telemetry_s > next_epoch:
                    break
                next_tele = t_tx + tele_interval
                tele_measured = start <= t_tx < end
                link, key = link_at(t_tx)
                t_tally = tally_for(key) if tele_measured else None
                if robot_gov is not None and not robot_gov.offer(
                    [(t_tx, self.telemetry_s)]
                ):
                    if t_tally is not None:
                        t_tally.uplink_skipped += 1
                    continue
                ok = receive(
                    t_tx,
                    self.telemetry_s,
                    link.uplink_dbm,
                    self.noise_base_mw,
                    base_interf,
                    link,
                    self.tele_table,
                )
                if t_tally is not None:
                    t_tally.uplink += 1
                    t_tally.uplink_ok += ok
        self._ages(arrivals, epochs, start, end, link_at, tally_for)

    def _ages(self, arrivals, epochs, start, end, link_at, tally_for) -> None:
        first = epochs[0].time if epochs else start
        if self.scenario.robot.mode == "points":
            _, key = link_at(start)
            tally = tally_for(key)
            for a, b, e in age_segments(arrivals, start, end, first):
                tally.age.add_segment(a, b, e)
            return
        # Moving robot: split age segments at 1 s steps by position.
        step = 1.0
        for a, b, e in age_segments(arrivals, start, end, first):
            t = a
            while t < b:
                u = min(b, math.floor(t / step + 1) * step)
                _, key = link_at((t + u) / 2)
                tally_for(key).age.add_segment(t, u, e)
                t = u


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


@dataclass
class Result:
    scenario: str
    option: str
    receiver: str
    totals: dict
    positions: list
    governor: dict
    link: dict


def _seed(*parts) -> random.Random:
    return random.Random(":".join(str(p) for p in parts))


@cache
def governor_report(option: RadioOption, hours: float = 2.0) -> dict:
    """Steady-state airtime of the base schedule over ``hours`` (no RF)."""
    gov = (
        DutyCycleGovernor(option.governor_target or option.duty_limit)
        if option.duty_limit is not None
        else None
    )
    span = hours * 3600.0
    epochs = build_schedule(
        option.phy,
        option.diet,
        option.interval_s,
        option.static_interval_s,
        0.0,
        span,
        gov,
        prefill_s=3600.0 if gov else 0.0,
    )
    sent = [(p.start, p.duration) for e in epochs if e.sent for p in e.packets]
    worst = max_window_airtime(sent, 3600.0)
    return {
        "nominal_airtime": option.base_airtime_fraction,
        "worst_hour_airtime": worst / 3600.0,
        "epochs_skipped": sum(not e.sent for e in epochs) / max(len(epochs), 1),
        "duty_limit": option.duty_limit,
        "governor_target": option.governor_target,
    }


def simulate(
    scenario: Scenario,
    option: RadioOption,
    receiver: ReceiverSetup,
    *,
    seed: int | None = None,
    runs: int | None = None,
    table: LinkTable | None = None,
) -> Result:
    sim = scenario.simulation
    seed = sim.seed if seed is None else seed
    runs = sim.runs if runs is None else runs
    table = table or link_table(scenario, option)
    engine = _Simulator(scenario, option, receiver)
    env = scenario.environment
    gov = (
        DutyCycleGovernor(option.governor_target or option.duty_limit)
        if option.duty_limit is not None
        else None
    )
    robot = scenario.robot
    span = sim.dwell_s if robot.mode == "points" else sim.duration_s
    epochs = build_schedule(
        option.phy,
        option.diet,
        option.interval_s,
        option.static_interval_s,
        -sim.warmup_s,
        span,
        gov,
        prefill_s=3600.0 if gov else 0.0,
    )
    k_for = [engine.k_nlos if n else engine.k_los for n in table.nlos]
    tallies: dict = {}

    def tally_for(key):
        tally = tallies.get(key)
        if tally is None:
            tally = tallies[key] = Tally()
        return tally

    cell = sim.map_cell_m
    for run in range(runs):
        field_rng = _seed(seed, "shadow", scenario.name, run)
        shadow = ShadowField(env.shadowing_sigma_db, env.decorrelation_m, field_rng)
        shadows = [shadow(x, y) for x, y in table.positions]
        if robot.mode == "points":
            for i in range(len(table.positions)):
                link = _Link(
                    table.downlink_dbm[i], table.uplink_dbm[i], shadows[i], k_for[i]
                )
                rng = _seed(
                    seed, "fade", scenario.name, option.name, receiver.name, run, i
                )
                engine.run_timeline(
                    epochs,
                    lambda t, link=link, i=i: (link, i),
                    rng,
                    0.0,
                    span,
                    0.0,
                    tally_for,
                )
        else:
            n = len(table.positions)
            step = sim.path_step_m
            length = step * (n - 1)
            links = [
                _Link(table.downlink_dbm[i], table.uplink_dbm[i], shadows[i], k_for[i])
                for i in range(n)
            ]
            keys = [
                (math.floor(x / cell), math.floor(y / cell)) for x, y in table.positions
            ]

            def link_at(t, links=links, keys=keys, length=length, step=step, n=n):
                travelled = robot.speed_m_s * (t + sim.warmup_s)
                s = travelled % (2 * length) if length else 0.0
                if s > length:
                    s = 2 * length - s
                i = min(n - 1, int(s / step + 0.5))
                return links[i], keys[i]

            rng = _seed(seed, "fade", scenario.name, option.name, receiver.name, run)
            engine.run_timeline(
                epochs, link_at, rng, 0.0, span, robot.speed_m_s, tally_for
            )
    total = Tally()
    for tally in tallies.values():
        total.merge(tally)
    totals = total.summary()
    positions = _position_rows(scenario, table, tallies, cell)
    totals.update(_coverage(scenario, positions))
    return Result(
        scenario.name,
        option.name,
        receiver.name,
        totals,
        positions,
        governor_report(option),
        {
            "noise_robot_dbm": lin_to_db(engine.noise_robot_mw),
            "noise_base_dbm": lin_to_db(engine.noise_base_mw),
            "robot_nf_db": receiver.system_noise_figure_db(
                option.robot_antenna.cable_loss_db, True, option.radio_noise_figure_db
            ),
        },
    )


def _position_rows(scenario, table: LinkTable, tallies, cell) -> list[dict]:
    bx, by = scenario.base_xy
    rows = []
    if scenario.robot.mode == "points":
        for i, (x, y) in enumerate(table.positions):
            tally = tallies.get(i)
            if tally is None:
                continue
            rows.append(
                {
                    "x_m": x,
                    "y_m": y,
                    "distance_m": table.distances_m[i],
                    "nlos": table.nlos[i],
                    **tally.summary(),
                }
            )
        return rows
    for key in sorted(tallies):
        tally = tallies[key]
        x, y = (key[0] + 0.5) * cell, (key[1] + 0.5) * cell
        rows.append(
            {
                "x_m": x,
                "y_m": y,
                "distance_m": math.hypot(x - bx, y - by),
                "nlos": None,
                **tally.summary(),
            }
        )
    return rows


def _coverage(scenario, rows) -> dict:
    key = f"p_age_gt_{REACH_AGE_S:g}s"
    ok = [r for r in rows if r[key] == r[key]]
    good = [r for r in ok if r[key] <= REACH_MAX_FRACTION]
    out = {"coverage": len(good) / len(ok) if ok else math.nan}
    if scenario.robot.mode == "points":
        reach = 0.0
        for row in sorted(ok, key=lambda r: r["distance_m"]):
            if row[key] > REACH_MAX_FRACTION:
                break
            reach = row["distance_m"]
        out["reach_m"] = reach
    return out
