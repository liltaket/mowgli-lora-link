"""Plan-view obstacles and the excess loss they add to one base-robot link.

Each obstacle is a polygon footprint with a height.  Along the straight
base-robot ray the obstacle offers up to four parallel paths:

* **through**: walls (building) or foliage depth (vegetation), counted only
  where the ray is below the obstacle's top;
* **over**: diffraction over the top edges where the ray enters and leaves the
  footprint (Deygout over those edges, ITU-R P.526);
* **left / right**: diffraction around the footprint's corners in the
  horizontal plane (Deygout over the corners on that side).

A base inside a building (on an upper floor, say) has only the path through
the walls.

Their powers are added incoherently (``propagation.power_sum_loss_db``).
Obstacles are combined in series by adding their losses.  Both steps are
modelling choices, not taken from a standard: adding losses of separate
obstacles that each see the full path resembles the Epstein-Peterson method
without its sub-path geometry and is optimistic for closely spaced obstacles.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import pairwise

from . import propagation as prop

Point = tuple[float, float]


@dataclass(frozen=True)
class Obstacle:
    name: str
    kind: str  # "building" or "vegetation"
    footprint: tuple[Point, ...]
    height_m: float
    #: Building: loss per wall (or roof) the ray passes through.
    wall_loss_db: float = 0.0
    #: Building: extra loss per metre inside the footprint.
    interior_loss_db_per_m: float = 0.0
    #: Vegetation: specific attenuation (dB/m) and P.833 maximum (dB).
    specific_db_m: float | None = None
    max_attenuation_db: float | None = None


def point_in_polygon(point: Point, polygon) -> bool:
    x, y = point
    inside = False
    n = len(polygon)
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            cross = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < cross:
                inside = not inside
    return inside


def _segment_params(p0: Point, p1: Point, a: Point, b: Point) -> float | None:
    """Parameter t on p0->p1 where it crosses segment a-b, or None."""
    rx, ry = p1[0] - p0[0], p1[1] - p0[1]
    sx, sy = b[0] - a[0], b[1] - a[1]
    denom = rx * sy - ry * sx
    if abs(denom) < 1e-12:
        return None
    qx, qy = a[0] - p0[0], a[1] - p0[1]
    t = (qx * sy - qy * sx) / denom
    u = (qx * ry - qy * rx) / denom
    if -1e-12 <= t <= 1 + 1e-12 and -1e-12 <= u <= 1 + 1e-12:
        return min(max(t, 0.0), 1.0)
    return None


def inside_intervals(p0: Point, p1: Point, polygon) -> list[tuple[float, float]]:
    """Parameter intervals of segment p0->p1 that lie inside ``polygon``."""
    ts = {0.0, 1.0}
    n = len(polygon)
    for i in range(n):
        t = _segment_params(p0, p1, polygon[i], polygon[(i + 1) % n])
        if t is not None:
            ts.add(t)
    ordered = sorted(ts)
    out: list[tuple[float, float]] = []
    for a, b in pairwise(ordered):
        if b - a < 1e-12:
            continue
        mid = (a + b) / 2
        point = (p0[0] + (p1[0] - p0[0]) * mid, p0[1] + (p1[1] - p0[1]) * mid)
        if point_in_polygon(point, polygon):
            if out and abs(out[-1][1] - a) < 1e-12:
                out[-1] = (out[-1][0], b)
            else:
                out.append((a, b))
    return out


def _below_top(s_a, s_b, z0, z1, d, height):
    """Sub-interval of [s_a, s_b] (metres) where the ray is below ``height``."""
    slope = (z1 - z0) / d
    if abs(slope) < 1e-15:
        return (s_a, s_b) if z0 < height else None
    s_cross = (height - z0) / slope
    if slope > 0:  # rising ray: below the top before s_cross
        lo, hi = s_a, min(s_b, s_cross)
    else:
        lo, hi = max(s_a, s_cross), s_b
    return (lo, hi) if hi - lo > 1e-9 else None


@dataclass(frozen=True)
class LinkObstruction:
    excess_db: float
    nlos: bool


def obstruction(
    base: Point,
    h_base: float,
    robot: Point,
    h_robot: float,
    obstacles,
    frequency_hz: float,
    vegetation_model: str = "p833",
) -> LinkObstruction:
    lam = prop.wavelength_m(frequency_hz)
    dx, dy = robot[0] - base[0], robot[1] - base[1]
    d = math.hypot(dx, dy)
    if d < 1e-6 or not obstacles:
        return LinkObstruction(0.0, False)
    ux, uy = dx / d, dy / d
    total = 0.0
    nlos = False
    start, end = (0.0, h_base), (d, h_robot)
    for ob in obstacles:
        intervals = inside_intervals(base, robot, ob.footprint)
        offsets = []
        for vx, vy in ob.footprint:
            rx, ry = vx - base[0], vy - base[1]
            offsets.append((rx * ux + ry * uy, -rx * uy + ry * ux))
        if not intervals:
            # Clear in plan view: only the nearest corner can cut the
            # Fresnel zone, and only if the ray is below the obstacle's top.
            nearest = None
            for s, off in offsets:
                if 0 < s < d:
                    z_line = h_base + (h_robot - h_base) * s / d
                    if z_line < ob.height_m and (
                        nearest is None or abs(off) < abs(nearest[1])
                    ):
                        nearest = (s, off)
            if nearest is not None:
                nu = prop.fresnel_nu(-abs(nearest[1]), nearest[0], d - nearest[0], lam)
                total += prop.knife_edge_loss_db(nu)
            continue
        terminal_inside = point_in_polygon(robot, ob.footprint) or point_in_polygon(
            base, ob.footprint
        )
        edges = []
        through_len = 0.0
        crossings = 0
        for ta, tb in intervals:
            sa, sb = ta * d, tb * d
            for s in (sa, sb):
                if 1e-6 < s < d - 1e-6:
                    edges.append((s, ob.height_m))
            clipped = _below_top(sa, sb, h_base, h_robot, d, ob.height_m)
            if clipped is not None:
                through_len += clipped[1] - clipped[0]
                crossings += sum(1 for s in clipped if 1e-6 < s < d - 1e-6)
        over = prop.deygout_loss_db(edges, start, end, lam)
        if through_len <= 0:
            total += over  # ray passes above: partial Fresnel loss only
            continue
        nlos = True
        if ob.kind == "building":
            through = crossings * ob.wall_loss_db + through_len * (
                ob.interior_loss_db_per_m
            )
        elif vegetation_model == "weissberger":
            through = prop.weissberger_loss_db(through_len, frequency_hz)
        else:
            gamma = ob.specific_db_m or prop.p833_specific_attenuation_db_m(
                frequency_hz
            )
            am = ob.max_attenuation_db or prop.p833_max_attenuation_db(frequency_hz)
            through = prop.p833_loss_db(through_len, gamma, am, terminal_inside)
        if ob.kind == "vegetation" and terminal_inside:
            total += through  # P.833 eq. (1) already includes the other paths
            continue
        if (
            ob.kind == "building"
            and h_base < ob.height_m
            and point_in_polygon(base, ob.footprint)
        ):
            # An indoor base reaches no roof edge or corner without crossing
            # a wall: only the path through the walls is left.  (A robot
            # path that cuts a footprint keeps all paths.)
            total += through
            continue
        paths = [over, through]
        for sign in (1, -1):
            side = [
                (s, sign * off) for s, off in offsets if sign * off > 0 and 0 < s < d
            ]
            if side:
                paths.append(prop.deygout_loss_db(side, (0.0, 0.0), (d, 0.0), lam))
        total += prop.power_sum_loss_db(paths)
    return LinkObstruction(total, nlos)
