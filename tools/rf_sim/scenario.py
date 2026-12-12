"""Scenario files (YAML): geometry, environment, options and run settings.

Every key is checked; an error names the file and the key path, for example
``open_lawn.yaml: obstacles[1].height_m: must be a positive number``.
See ``tools/rf_sim/scenarios/`` and docs/research/RF_SIMULATION.md for the
schema.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from . import propagation as prop
from .geometry import Obstacle
from .options import OPTIONS, OVERRIDABLE, RadioOption, derive
from .receiver import MAN_MADE_NOISE, RECEIVERS, Interference, ReceiverSetup
from .terrain import Terrain


class ScenarioError(ValueError):
    pass


@dataclass(frozen=True)
class GroundSpec:
    preset: str | None = "medium_dry"
    relative_permittivity: float | None = None
    conductivity_s_m: float | None = None
    roughness_m: float = 0.02

    def at(self, frequency_hz: float) -> prop.Ground:
        if self.preset is not None:
            return prop.ground_preset(self.preset, frequency_hz, self.roughness_m)
        return prop.Ground(
            self.relative_permittivity, self.conductivity_s_m, self.roughness_m
        )


@dataclass(frozen=True)
class Environment:
    ground: GroundSpec = field(default_factory=GroundSpec)
    #: "two_ray", "free_space" or "log_distance".
    propagation: str = "two_ray"
    path_loss_exponent: float = 3.0
    loss_at_d0_db: float = 40.0
    d0_m: float = 1.0
    shadowing_sigma_db: float = 4.0
    decorrelation_m: float = 15.0
    k_factor_db: float = 6.0
    #: None = Rayleigh in NLOS.
    nlos_k_factor_db: float | None = None
    doppler_floor_hz: float = 0.5
    vegetation_model: str = "p833"
    #: Fixed excess loss on every path (grass, mower body, mismatch), dB.
    excess_loss_db: float = 0.0
    #: Cross-polar discrimination: depolarised power reaching a mismatched
    #: or end-on antenna, dB below a vertical-to-vertical link.
    xpd_db: float = 10.0
    man_made_noise: str | None = None
    external_noise_fa_db: float | None = None
    robot_interference: Interference = field(default_factory=Interference)
    base_interference: Interference = field(default_factory=Interference)

    def external_fa_db(self, frequency_hz: float) -> float | None:
        if self.external_noise_fa_db is not None:
            return self.external_noise_fa_db
        if self.man_made_noise is None:
            return None
        from .receiver import man_made_noise_fa_db

        return man_made_noise_fa_db(self.man_made_noise, frequency_hz)


@dataclass(frozen=True)
class Robot:
    antenna_height_m: float
    mode: str  # "path" (moving) or "points" (stationary dwell at each point)
    points: tuple[tuple[float, float], ...]
    speed_m_s: float = 0.4
    #: "vertical" or "horizontal".
    antenna_axis: str = "vertical"
    #: Horizontal antenna: angle between its axis and the heading, degrees.
    antenna_mount_deg: float = 0.0
    #: Heading at stationary points (compass degrees: 0 = +y, 90 = +x).  A
    #: moving robot heads along its path.
    heading_deg: float = 0.0


@dataclass(frozen=True)
class Simulation:
    runs: int = 4
    duration_s: float = 1800.0
    dwell_s: float = 120.0
    warmup_s: float = 30.0
    seed: int = 1
    path_step_m: float = 1.0
    map_cell_m: float = 10.0


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    base_xy: tuple[float, float]
    base_height_m: float
    robot: Robot
    environment: Environment
    obstacles: tuple[Obstacle, ...]
    options: tuple[RadioOption, ...]
    receivers: tuple[ReceiverSetup, ...]
    simulation: Simulation
    source: str = "<scenario>"
    #: "vertical" or "horizontal".
    base_antenna_axis: str = "vertical"
    #: Horizontal base antenna: compass bearing of its axis, degrees.
    base_antenna_bearing_deg: float = 0.0
    terrain: Terrain | None = None


# ---------------------------------------------------------------------------
# Checked access
# ---------------------------------------------------------------------------


class _Node:
    def __init__(self, data, path: str, source: str) -> None:
        self.data, self.path, self.source = data, path, source

    def fail(self, message: str, key: str | None = None):
        where = self.path if key is None else self._join(key)
        raise ScenarioError(f"{self.source}: {where or '<top>'}: {message}")

    def _join(self, key) -> str:
        if isinstance(key, int):
            return f"{self.path}[{key}]"
        return f"{self.path}.{key}" if self.path else str(key)

    def mapping(self, allowed) -> _Node:
        if not isinstance(self.data, dict):
            self.fail(f"must be a mapping, got {type(self.data).__name__}")
        unknown = sorted(str(k) for k in self.data if k not in allowed)
        if unknown:
            self.fail(
                f"unknown key(s) {', '.join(unknown)}; allowed: "
                + ", ".join(sorted(allowed))
            )
        return self

    def has(self, key) -> bool:
        return isinstance(self.data, dict) and key in self.data

    def child(self, key) -> _Node:
        if isinstance(self.data, dict):
            if key not in self.data:
                self.fail("is required", key)
            return _Node(self.data[key], self._join(key), self.source)
        return _Node(self.data[key], self._join(key), self.source)

    def items(self) -> list[_Node]:
        if not isinstance(self.data, list):
            self.fail(f"must be a list, got {type(self.data).__name__}")
        return [_Node(v, self._join(i), self.source) for i, v in enumerate(self.data)]

    def number(self, key, default=None, *, minimum=None, positive=False, maximum=None):
        if not self.has(key):
            if default is None:
                self.fail("is required", key)
            return default
        value = self.data[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            self.fail(f"must be a number, got {value!r}", key)
        value = float(value)
        if not math.isfinite(value):
            self.fail("must be finite", key)
        if positive and value <= 0:
            self.fail(f"must be a positive number, got {value:g}", key)
        if minimum is not None and value < minimum:
            self.fail(f"must be >= {minimum:g}, got {value:g}", key)
        if maximum is not None and value > maximum:
            self.fail(f"must be <= {maximum:g}, got {value:g}", key)
        return value

    def number_value(self) -> float:
        value = self.data
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            self.fail(f"must be a number, got {value!r}")
        if not math.isfinite(float(value)):
            self.fail("must be finite")
        return float(value)

    def optional_number(self, key, **kw):
        if not self.has(key) or self.data[key] is None:
            return None
        return self.number(key, **kw)

    def text(self, key, default=None, choices=None):
        if not self.has(key):
            if default is None:
                self.fail("is required", key)
            return default
        value = self.data[key]
        if not isinstance(value, str):
            self.fail(f"must be a string, got {value!r}", key)
        if choices is not None and value not in choices:
            self.fail(f"must be one of {', '.join(choices)}; got {value!r}", key)
        return value

    def point(self) -> tuple[float, float]:
        if (
            not isinstance(self.data, (list, tuple))
            or len(self.data) != 2
            or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in self.data
            )
        ):
            self.fail(f"must be an [x, y] pair of numbers in metres, got {self.data!r}")
        return float(self.data[0]), float(self.data[1])

    def points(self, minimum: int) -> tuple[tuple[float, float], ...]:
        pts = tuple(item.point() for item in self.items())
        if len(pts) < minimum:
            self.fail(f"needs at least {minimum} points")
        return pts

    def range_pair(self, key) -> tuple[float, float]:
        node = self.child(key)
        lo, hi = node.point()
        if hi <= lo:
            node.fail("must be [min, max] with max > min")
        return lo, hi


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _interference(node: _Node) -> Interference:
    node.mapping(
        {"occupancy", "burst_s", "power_dbm_mean", "power_dbm_sigma", "rejection_db"}
    )
    return Interference(
        node.number("occupancy", 0.0, minimum=0, maximum=0.99),
        node.number("burst_s", 0.1, positive=True),
        node.number("power_dbm_mean", -110.0),
        node.number("power_dbm_sigma", 10.0, minimum=0),
        node.number("rejection_db", 0.0),
    )


def _environment(node: _Node) -> Environment:
    node.mapping(
        {
            "ground",
            "propagation",
            "shadowing",
            "fading",
            "vegetation_model",
            "excess_loss_db",
            "xpd_db",
            "noise",
            "interference",
        }
    )
    ground = GroundSpec()
    if node.has("ground"):
        g = node.child("ground").mapping(
            {"preset", "relative_permittivity", "conductivity_s_m", "roughness_m"}
        )
        roughness = g.number("roughness_m", 0.02, minimum=0)
        if g.has("preset"):
            ground = GroundSpec(
                g.text("preset", choices=sorted(prop.GROUND_COEFFICIENTS)),
                roughness_m=roughness,
            )
        else:
            ground = GroundSpec(
                None,
                g.number("relative_permittivity", minimum=1),
                g.number("conductivity_s_m", minimum=0),
                roughness,
            )
    kw: dict = {"ground": ground}
    if node.has("propagation"):
        p = node.child("propagation")
        if isinstance(p.data, str):
            kw["propagation"] = node.text(
                "propagation", choices=("two_ray", "free_space", "log_distance")
            )
        else:
            p.mapping({"model", "exponent", "loss_at_d0_db", "d0_m"})
            kw["propagation"] = p.text(
                "model", choices=("two_ray", "free_space", "log_distance")
            )
            kw["path_loss_exponent"] = p.number("exponent", 3.0, positive=True)
            kw["loss_at_d0_db"] = p.number("loss_at_d0_db", 40.0)
            kw["d0_m"] = p.number("d0_m", 1.0, positive=True)
    if node.has("shadowing"):
        s = node.child("shadowing").mapping({"sigma_db", "decorrelation_m"})
        kw["shadowing_sigma_db"] = s.number("sigma_db", 4.0, minimum=0)
        kw["decorrelation_m"] = s.number("decorrelation_m", 15.0, positive=True)
    if node.has("fading"):
        f = node.child("fading").mapping(
            {"k_factor_db", "nlos_k_factor_db", "doppler_floor_hz"}
        )
        kw["k_factor_db"] = f.number("k_factor_db", 6.0)
        kw["nlos_k_factor_db"] = f.optional_number("nlos_k_factor_db")
        kw["doppler_floor_hz"] = f.number("doppler_floor_hz", 0.5, positive=True)
    if node.has("vegetation_model"):
        kw["vegetation_model"] = node.text(
            "vegetation_model", choices=("p833", "weissberger")
        )
    if node.has("excess_loss_db"):
        kw["excess_loss_db"] = node.number("excess_loss_db", minimum=0)
    if node.has("xpd_db"):
        kw["xpd_db"] = node.number("xpd_db", minimum=0)
    if node.has("noise"):
        n = node.child("noise").mapping({"man_made", "fa_db"})
        if n.has("man_made") and n.data["man_made"] not in (None, "none"):
            kw["man_made_noise"] = n.text("man_made", choices=sorted(MAN_MADE_NOISE))
        kw["external_noise_fa_db"] = n.optional_number("fa_db")
    if node.has("interference"):
        i = node.child("interference").mapping({"robot", "base"})
        if i.has("robot"):
            kw["robot_interference"] = _interference(i.child("robot"))
        if i.has("base"):
            kw["base_interference"] = _interference(i.child("base"))
    return Environment(**kw)


def _obstacle(node: _Node, index: int) -> Obstacle:
    node.mapping(
        {
            "type",
            "name",
            "footprint",
            "height_m",
            "wall_loss_db",
            "interior_loss_db_per_m",
            "specific_attenuation_db_m",
            "max_attenuation_db",
        }
    )
    kind = node.text("type", choices=("building", "vegetation"))
    footprint = node.child("footprint").points(3)
    if kind == "building":
        for key in ("specific_attenuation_db_m", "max_attenuation_db"):
            if node.has(key):
                node.fail("applies only to vegetation", key)
    else:
        for key in ("wall_loss_db", "interior_loss_db_per_m"):
            if node.has(key):
                node.fail("applies only to buildings", key)
    return Obstacle(
        node.text("name", f"{kind}{index}"),
        kind,
        footprint,
        node.number("height_m", positive=True),
        node.number("wall_loss_db", 0.0, minimum=0) if kind == "building" else 0.0,
        node.number("interior_loss_db_per_m", 0.0, minimum=0)
        if kind == "building"
        else 0.0,
        node.optional_number("specific_attenuation_db_m", positive=True),
        node.optional_number("max_attenuation_db", positive=True),
    )


def _stripes(node: _Node) -> tuple[tuple[float, float], ...]:
    node.mapping({"x", "y", "spacing_m"})
    x0, x1 = node.range_pair("x")
    y0, y1 = node.range_pair("y")
    spacing = node.number("spacing_m", positive=True)
    pts = []
    y, forward = y0, True
    while y <= y1 + 1e-9:
        pts += [(x0, y), (x1, y)] if forward else [(x1, y), (x0, y)]
        forward = not forward
        y += spacing
    return tuple(pts)


AXES = ("vertical", "horizontal")


def _robot(node: _Node, base_xy) -> Robot:
    robot = _robot_layout(node, base_xy)
    axis = node.text("antenna_axis", "vertical", choices=AXES)
    if axis == "vertical" and node.has("antenna_mount_deg"):
        node.fail("applies only to a horizontal antenna", "antenna_mount_deg")
    if robot.mode == "path" and node.has("heading_deg"):
        node.fail("applies only to stationary layouts", "heading_deg")
    return replace(
        robot,
        antenna_axis=axis,
        antenna_mount_deg=node.number("antenna_mount_deg", 0.0),
        heading_deg=node.number("heading_deg", 0.0),
    )


def _robot_layout(node: _Node, base_xy) -> Robot:
    node.mapping(
        {
            "antenna_height_m",
            "antenna_axis",
            "antenna_mount_deg",
            "heading_deg",
            "speed_m_s",
            "path",
            "stripes",
            "points",
            "grid",
            "radial",
        }
    )
    height = node.number("antenna_height_m", positive=True)
    layouts = [
        k for k in ("path", "stripes", "points", "grid", "radial") if node.has(k)
    ]
    if len(layouts) != 1:
        node.fail("needs exactly one of path, stripes, points, grid, radial")
    layout = layouts[0]
    if layout == "path":
        return Robot(
            height,
            "path",
            node.child("path").points(2),
            node.number("speed_m_s", 0.4, positive=True),
        )
    if layout == "stripes":
        return Robot(
            height,
            "path",
            _stripes(node.child("stripes")),
            node.number("speed_m_s", 0.4, positive=True),
        )
    if node.has("speed_m_s"):
        node.fail("applies only to path and stripes layouts", "speed_m_s")
    if layout == "points":
        return Robot(height, "points", node.child("points").points(1))
    if layout == "grid":
        g = node.child("grid").mapping({"x", "y", "step_m"})
        x0, x1 = g.range_pair("x")
        y0, y1 = g.range_pair("y")
        step = g.number("step_m", positive=True)
        nx, ny = int((x1 - x0) / step + 1e-9) + 1, int((y1 - y0) / step + 1e-9) + 1
        if nx * ny > 20_000:
            g.fail(f"has {nx * ny} points; keep it at most 20000")
        pts = tuple(
            (x0 + i * step, y0 + j * step) for j in range(ny) for i in range(nx)
        )
        return Robot(height, "points", pts)
    r = node.child("radial").mapping({"bearing_deg", "from_m", "to_m", "step_m"})
    bearing = math.radians(r.number("bearing_deg", 0.0))
    start = r.number("from_m", positive=True)
    stop = r.number("to_m", positive=True)
    step = r.number("step_m", positive=True)
    if stop < start:
        r.fail("must not be smaller than from_m", "to_m")
    pts = []
    d = start
    while d <= stop + 1e-9:
        pts.append(
            (base_xy[0] + d * math.sin(bearing), base_xy[1] + d * math.cos(bearing))
        )
        d += step
    return Robot(height, "points", tuple(pts))


def _options(node: _Node) -> tuple[RadioOption, ...]:
    out = []
    for item in node.items():
        if isinstance(item.data, str):
            if item.data not in OPTIONS:
                item.fail(
                    f"unknown option {item.data!r}; built-in options: "
                    + ", ".join(OPTIONS)
                )
            out.append(OPTIONS[item.data])
            continue
        item.mapping({"use"} | set(OVERRIDABLE))
        name = item.text("use", choices=tuple(OPTIONS))
        overrides = {}
        for key, kind in OVERRIDABLE.items():
            if item.has(key):
                if kind is str:
                    overrides[key] = item.text(key)
                elif kind is int:
                    value = item.number(key)
                    if value != int(value):
                        item.fail("must be an integer", key)
                    overrides[key] = int(value)
                else:
                    overrides[key] = item.number(key)
        try:
            out.append(derive(OPTIONS[name], overrides))
        except ValueError as exc:
            item.fail(str(exc))
    names = [o.name for o in out]
    if len(set(names)) != len(names):
        node.fail("option names must be unique (give derived options a name)")
    if not out:
        node.fail("needs at least one option")
    return tuple(out)


def _simulation(node: _Node) -> Simulation:
    node.mapping(
        {
            "runs",
            "duration_s",
            "dwell_s",
            "warmup_s",
            "seed",
            "path_step_m",
            "map_cell_m",
        }
    )
    runs = node.number("runs", 4, minimum=1)
    seed = node.number("seed", 1, minimum=0)
    if runs != int(runs) or seed != int(seed):
        node.fail("runs and seed must be integers")
    return Simulation(
        int(runs),
        node.number("duration_s", 1800.0, positive=True),
        node.number("dwell_s", 120.0, positive=True),
        node.number("warmup_s", 30.0, minimum=0),
        int(seed),
        node.number("path_step_m", 1.0, positive=True),
        node.number("map_cell_m", 10.0, positive=True),
    )


def _terrain(node: _Node) -> Terrain:
    node.mapping({"origin_m", "step_m", "heights_m"})
    x0, y0 = node.child("origin_m").point()
    rows = []
    for row in node.child("heights_m").items():
        rows.append(tuple(row.child(i).number_value() for i in range(len(row.items()))))
    try:
        return Terrain(x0, y0, node.number("step_m", positive=True), tuple(rows))
    except ValueError as exc:
        node.fail(str(exc))


TOP_KEYS = {
    "terrain",
    "name",
    "description",
    "base",
    "robot",
    "environment",
    "obstacles",
    "options",
    "receivers",
    "simulation",
}


def parse_scenario(data, source: str = "<scenario>") -> Scenario:
    root = _Node(data, "", source).mapping(TOP_KEYS)
    base = root.child("base").mapping(
        {"position_m", "antenna_height_m", "antenna_axis", "antenna_bearing_deg"}
    )
    base_xy = base.child("position_m").point()
    base_h = base.number("antenna_height_m", positive=True)
    base_axis = base.text("antenna_axis", "vertical", choices=AXES)
    if base_axis == "vertical" and base.has("antenna_bearing_deg"):
        base.fail("applies only to a horizontal antenna", "antenna_bearing_deg")
    robot = _robot(root.child("robot"), base_xy)
    env = (
        _environment(root.child("environment"))
        if root.has("environment")
        else Environment()
    )
    obstacles = ()
    if root.has("obstacles") and root.data["obstacles"] is not None:
        obstacles = tuple(
            _obstacle(item, i) for i, item in enumerate(root.child("obstacles").items())
        )
    options = _options(root.child("options"))
    receivers: tuple[ReceiverSetup, ...] = (RECEIVERS["boosted"],)
    if root.has("receivers"):
        names = []
        for item in root.child("receivers").items():
            if item.data not in RECEIVERS:
                item.fail(
                    f"unknown receiver {item.data!r}; choose " + ", ".join(RECEIVERS)
                )
            names.append(item.data)
        if not names:
            root.fail("needs at least one receiver", "receivers")
        receivers = tuple(RECEIVERS[n] for n in names)
    sim = (
        _simulation(root.child("simulation"))
        if root.has("simulation")
        else Simulation()
    )
    return Scenario(
        root.text("name", Path(source).stem),
        root.text("description", ""),
        base_xy,
        base_h,
        robot,
        env,
        obstacles,
        options,
        receivers,
        sim,
        source,
        base_axis,
        base.number("antenna_bearing_deg", 0.0),
        _terrain(root.child("terrain")) if root.has("terrain") else None,
    )


def load_scenario(path: str | Path) -> Scenario:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ScenarioError(f"{path}: cannot read: {exc.strerror}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ScenarioError(f"{path.name}: invalid YAML: {exc}") from None
    return parse_scenario(data, path.name)
