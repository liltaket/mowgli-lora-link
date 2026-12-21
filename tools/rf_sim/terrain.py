"""Ground height under a site: effective antenna heights and terrain diffraction.

A scenario may give ground heights on a regular grid (metres, any datum).
For each base-robot path the profile is sampled, and:

* a least-squares line through the profile is the reflecting plane; each
  antenna's height above that line is its effective height for the two-ray
  model.  This is the smooth-earth idea of ITU-R P.452-17 (section 5.1.6.3,
  simplified to one regression line, no earth curvature at these ranges).
  An effective height is never taken below the antenna's own height: a
  hollow under a terminal is not credited as a loss here, because a blocked
  path is handled by the diffraction term;
* terrain that rises into the path adds diffraction: the Deygout loss over
  the real profile (ITU-R P.526-15 section 4.5.1, principal edge plus one
  each side) less the same loss over the regression line itself, never below
  zero.  Subtracting the smooth profile's loss is the delta-Bullington idea of
  ITU-R P.452-17 section 4.5: the smooth ground is the two-ray model's job and
  is not counted twice, so flat or evenly sloping ground adds nothing and a
  valley never adds loss.

The grid is bilinearly interpolated and clamped at its edges.  Obstacles keep
heights above local ground; with terrain they are still placed on the
terminals' plane, which is a fair approximation only where the ground under
them is level with it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from . import propagation as prop

#: Profile spacing, metres.
PROFILE_STEP_M = 5.0


@dataclass(frozen=True)
class Terrain:
    origin_x_m: float
    origin_y_m: float
    step_m: float
    #: heights[j][i] at (origin_x + i step, origin_y + j step).
    heights_m: tuple[tuple[float, ...], ...]

    def __post_init__(self) -> None:
        if self.step_m <= 0:
            raise ValueError("terrain step must be positive")
        if len(self.heights_m) < 2 or len(self.heights_m[0]) < 2:
            raise ValueError("terrain needs at least 2 x 2 heights")
        if len({len(row) for row in self.heights_m}) != 1:
            raise ValueError("terrain rows must all have the same length")

    def height(self, x: float, y: float) -> float:
        nx, ny = len(self.heights_m[0]), len(self.heights_m)
        fx = min(max((x - self.origin_x_m) / self.step_m, 0.0), nx - 1.0)
        fy = min(max((y - self.origin_y_m) / self.step_m, 0.0), ny - 1.0)
        i, j = min(int(fx), nx - 2), min(int(fy), ny - 2)
        tx, ty = fx - i, fy - j
        z = self.heights_m
        low = z[j][i] * (1 - tx) + z[j][i + 1] * tx
        high = z[j + 1][i] * (1 - tx) + z[j + 1][i + 1] * tx
        return low * (1 - ty) + high * ty

    def profile(self, a, b) -> list[tuple[float, float]]:
        d = math.hypot(b[0] - a[0], b[1] - a[1])
        n = max(2, math.ceil(d / PROFILE_STEP_M) + 1)
        out = []
        for k in range(n):
            f = k / (n - 1)
            x, y = a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f
            out.append((d * f, self.height(x, y)))
        return out


@dataclass(frozen=True)
class TerrainPath:
    base_height_m: float
    robot_height_m: float
    diffraction_db: float


def terrain_path(
    terrain: Terrain, base_xy, h_base: float, robot_xy, h_robot: float, lam: float
) -> TerrainPath:
    """Effective antenna heights and terrain diffraction for one path."""
    prof = terrain.profile(base_xy, robot_xy)
    d = prof[-1][0]
    zb, zr = prof[0][1], prof[-1][1]
    if d < 1e-6:
        return TerrainPath(h_base, h_robot, 0.0)
    n = len(prof)
    ms = sum(s for s, _ in prof) / n
    mz = sum(z for _, z in prof) / n
    sxx = sum((s - ms) ** 2 for s, _ in prof)
    slope = sum((s - ms) * (z - mz) for s, z in prof) / sxx if sxx else 0.0

    def plane(s):
        return mz + slope * (s - ms)

    hb = zb + h_base - plane(0.0)
    hr = zr + h_robot - plane(d)
    start, end = (0.0, hb), (d, hr)
    real = prop.deygout_loss_db(
        [(s, z - plane(s)) for s, z in prof[1:-1]], start, end, lam
    )
    smooth = prop.deygout_loss_db([(s, 0.0) for s, _ in prof[1:-1]], start, end, lam)
    return TerrainPath(max(h_base, hb), max(h_robot, hr), max(0.0, real - smooth))
