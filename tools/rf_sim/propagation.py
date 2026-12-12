"""Deterministic propagation models: free space, two-ray, diffraction, vegetation.

Every function returns a loss in dB (positive = weaker signal).  Sources:

* Free space: Friis transmission equation, as ITU-R P.525-4 eq. (1):
  ``L = 20 log10(4 pi d / lambda)``.
* Two-ray: direct plus ground-reflected ray with the Fresnel reflection
  coefficient of a lossy dielectric, e.g. Parsons, *The Mobile Radio
  Propagation Channel*, 2nd ed., section 2.4, and Rappaport, *Wireless
  Communications*, 2nd ed., section 4.6.  Complex relative permittivity
  ``eps_c = eps_r - j 60 sigma lambda`` (ITU-R P.527).  Optional Ament
  roughness factor ``exp(-8 (pi h_rms sin psi / lambda)^2)`` (Ament 1953).
* Knife edge: ITU-R P.526-15 eq. (31), ``J(v) = 6.9 + 20 log10(sqrt((v -
  0.1)^2 + 1) + v - 0.1)`` for ``v > -0.78``, with ``v = h sqrt(2/lambda
  (1/d1 + 1/d2))`` (P.526 eq. (26)).  Several edges: the Deygout (1966)
  construction, limited to a principal edge plus one edge on each side.
* Vegetation: ITU-R P.833-10 eq. (1) ``A = Am (1 - exp(-d gamma / Am))`` with
  ``Am = A1 f^alpha`` (eq. (2)); single trees or hedges with both terminals
  outside use ``A = d gamma`` (section 3.1).  Weissberger's modified
  exponential decay model is offered as an alternative.
* Antenna orientation: a linear antenna radiates a field along the part of its
  axis perpendicular to the ray, scaled by its element pattern (half-wave
  dipole, or the ``sin`` pattern of an electrically short dipole, Balanis,
  *Antenna Theory*, 4th ed., sections 4.2 and 4.6).  The ground ray is split
  into its horizontal (TE) and in-plane (TM) parts with their own Fresnel
  coefficients.  Scattering that moves power into the other polarisation is a
  floor ``xpd_db`` below a vertical-to-vertical link (cross-polar
  discrimination); its value is an assumption of each scenario.
"""

from __future__ import annotations

import cmath
import math
from dataclasses import dataclass

SPEED_OF_LIGHT = 299_792_458.0
DIPOLE_GAIN_DBI = 2.15


def wavelength_m(frequency_hz: float) -> float:
    return SPEED_OF_LIGHT / frequency_hz


def free_space_loss_db(distance_m: float, frequency_hz: float) -> float:
    """Free-space basic transmission loss between isotropic antennas."""
    if distance_m <= 0:
        raise ValueError("distance must be positive")
    return 20 * math.log10(4 * math.pi * distance_m / wavelength_m(frequency_hz))


# ---------------------------------------------------------------------------
# Ground
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Ground:
    relative_permittivity: float
    conductivity_s_m: float
    #: RMS height of surface irregularities (grass, bumps), metres.
    roughness_m: float = 0.0

    def complex_permittivity(self, frequency_hz: float) -> complex:
        lam = wavelength_m(frequency_hz)
        return complex(self.relative_permittivity, -60 * self.conductivity_s_m * lam)


#: ITU-R P.2040 Table 3 ground types: eps_r = a f^b, sigma = c f^d, f in GHz.
#: The table states 1-10 GHz; using it at 0.87 GHz is an extrapolation.
GROUND_COEFFICIENTS = {
    "very_dry": (3.0, 0.0, 0.00015, 2.52),
    "medium_dry": (15.0, -0.1, 0.035, 1.63),
    "wet": (30.0, -0.4, 0.15, 1.30),
}


def ground_preset(name: str, frequency_hz: float, roughness_m: float = 0.0) -> Ground:
    try:
        a, b, c, d = GROUND_COEFFICIENTS[name]
    except KeyError:
        raise ValueError(
            f"unknown ground preset {name!r}; choose {sorted(GROUND_COEFFICIENTS)}"
        ) from None
    f_ghz = frequency_hz / 1e9
    return Ground(a * f_ghz**b, c * f_ghz**d, roughness_m)


def reflection_coefficient_vertical(grazing_rad: float, eps_c: complex) -> complex:
    """Fresnel coefficient for vertical polarisation over a lossy half space."""
    s, c = math.sin(grazing_rad), math.cos(grazing_rad)
    root = cmath.sqrt(eps_c - c * c)
    return (eps_c * s - root) / (eps_c * s + root)


def reflection_coefficient_horizontal(grazing_rad: float, eps_c: complex) -> complex:
    s, c = math.sin(grazing_rad), math.cos(grazing_rad)
    root = cmath.sqrt(eps_c - c * c)
    return (s - root) / (s + root)


def roughness_factor(grazing_rad: float, rms_height_m: float, lam: float) -> float:
    """Ament's specular-reflection reduction factor for a rough surface."""
    if rms_height_m <= 0:
        return 1.0
    g = math.pi * rms_height_m * math.sin(grazing_rad) / lam
    return math.exp(-8 * g * g)


# ---------------------------------------------------------------------------
# Antennas
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Antenna:
    """Linear antenna: peak gain, element pattern and array size.

    ``elements`` = 1 is a single element.  More elements model a collinear as
    an in-phase array of half-wave dipoles along the axis, spaced half a
    wavelength (array factor times the element pattern).  ``element`` is
    ``"half_wave"`` (dipole, whip with ground plane, collinear element) or
    ``"short"`` (electrically short dipole such as a small FPC strip:
    ``sin`` pattern, 1.76 dBi directivity).  The peak gain is given
    separately; the pattern is normalised to 1 broadside to the axis.  This is
    an idealised pattern, not a measurement of any product.  Mounted
    vertically unless an axis is passed to :func:`two_ray_loss_db`.
    """

    gain_dbi: float = DIPOLE_GAIN_DBI
    elements: int = 1
    #: Feed cable and connector loss between radio and antenna, dB.
    cable_loss_db: float = 0.0
    element: str = "half_wave"

    def __post_init__(self) -> None:
        if self.element not in ("half_wave", "short"):
            raise ValueError(f"unknown antenna element {self.element!r}")

    def field_from_axis(self, angle_rad: float) -> float:
        """Normalised field at ``angle_rad`` from the antenna axis."""
        s, c = math.sin(angle_rad), math.cos(angle_rad)
        if abs(s) < 1e-9:
            return 0.0
        if self.element == "short":
            element = abs(s)
        else:
            element = abs(math.cos(math.pi / 2 * c) / s)
        if self.elements <= 1:
            return element
        psi = math.pi / 2 * c
        denom = self.elements * math.sin(psi)
        array = (
            1.0 if abs(denom) < 1e-12 else abs(math.sin(self.elements * psi) / denom)
        )
        return element * array

    def field(self, elevation_rad: float) -> float:
        """Normalised field of the vertically mounted antenna."""
        return self.field_from_axis(math.pi / 2 - abs(elevation_rad))

    def gain_toward_dbi(self, elevation_rad: float) -> float:
        f = self.field(elevation_rad)
        return self.gain_dbi + (20 * math.log10(f) if f > 1e-12 else -240.0)


def collinear_elements(gain_dbi: float) -> int:
    """Element count whose idealised array gain is closest to ``gain_dbi``."""
    return max(1, round(10 ** ((gain_dbi - DIPOLE_GAIN_DBI) / 10)))


Vector = tuple[float, float, float]

#: Antenna axes in the link frame: x along the ground from transmitter to
#: receiver, y horizontal across the link, z up.
VERTICAL: Vector = (0.0, 0.0, 1.0)


def horizontal_axis(angle_rad: float) -> Vector:
    """Horizontal axis at ``angle_rad`` from the link direction (0 = end-on)."""
    return (math.cos(angle_rad), math.sin(angle_rad), 0.0)


def _dot(a, b) -> complex:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _radiated(antenna: Antenna | None, axis: Vector, k: Vector) -> Vector:
    """Field vector an antenna along ``axis`` radiates (or receives) along ``k``.

    Its direction is the part of the axis perpendicular to the ray, its length
    the normalised element pattern (1 for ``antenna=None``).
    """
    along = _dot(axis, k)
    t = (axis[0] - along * k[0], axis[1] - along * k[1], axis[2] - along * k[2])
    n = math.sqrt(_dot(t, t).real)
    if n < 1e-12:
        return (0.0, 0.0, 0.0)
    angle = math.acos(max(-1.0, min(1.0, along.real)))
    f = antenna.field_from_axis(angle) if antenna else 1.0
    return (t[0] * f / n, t[1] * f / n, t[2] * f / n)


# ---------------------------------------------------------------------------
# Two-ray
# ---------------------------------------------------------------------------


def _two_ray_couplings(
    distance_m, h_tx_m, h_rx_m, tx_antenna, rx_antenna, tx_axis, rx_axis, gammas
) -> tuple[complex, complex]:
    """Direct and ground-ray couplings (pattern times polarisation match)."""
    dh = h_rx_m - h_tx_m
    r1 = math.hypot(distance_m, dh)
    grazing = math.atan2(h_tx_m + h_rx_m, distance_m)
    sg, cg = math.sin(grazing), math.cos(grazing)
    k1 = (distance_m / r1, 0.0, dh / r1)
    direct = _dot(
        _radiated(tx_antenna, tx_axis, k1), _radiated(rx_antenna, rx_axis, k1)
    )
    gamma_h, gamma_v = gammas
    down = (cg, 0.0, -sg)  # leaving the transmitter toward the ground
    up = (cg, 0.0, sg)  # arriving at the receiver
    incident = _radiated(tx_antenna, tx_axis, down)
    te = gamma_h * incident[1]  # along y, the same before and after
    tm = gamma_v * _dot(incident, (-sg, 0.0, -cg))
    reflected = (tm * sg, te, -tm * cg)
    ground = _dot(reflected, _radiated(rx_antenna, rx_axis, up))
    return direct, ground


def two_ray_loss_db(
    distance_m: float,
    h_tx_m: float,
    h_rx_m: float,
    frequency_hz: float,
    ground: Ground | None,
    tx_antenna: Antenna | None = None,
    rx_antenna: Antenna | None = None,
    reflection: complex | None = None,
    tx_axis: Vector = VERTICAL,
    rx_axis: Vector = VERTICAL,
    xpd_db: float | None = None,
) -> float:
    """Exact flat-earth two-ray loss, relative to the antennas' peak gains.

    ``distance_m`` is the horizontal distance.  The two rays leave and arrive
    at different angles, so each is weighted by both antennas' patterns and
    polarisations; the peak gains are added by the caller.  ``reflection``
    overrides both ground coefficients (``-1`` gives the textbook asymptote).
    ``tx_axis`` and ``rx_axis`` are unit vectors in the link frame (see
    :data:`VERTICAL`); ``xpd_db`` adds the depolarised floor described in the
    module notes when an antenna is not vertical.
    """
    if distance_m <= 0 or h_tx_m <= 0 or h_rx_m <= 0:
        raise ValueError("distance and heights must be positive")
    lam = wavelength_m(frequency_hz)
    k = 2 * math.pi / lam
    r1 = math.hypot(distance_m, h_tx_m - h_rx_m)
    r2 = math.hypot(distance_m, h_tx_m + h_rx_m)
    grazing = math.atan2(h_tx_m + h_rx_m, distance_m)
    if reflection is None:
        if ground is None:
            raise ValueError("ground or reflection is required")
        eps = ground.complex_permittivity(frequency_hz)
        rough = roughness_factor(grazing, ground.roughness_m, lam)
        gammas = (
            reflection_coefficient_horizontal(grazing, eps) * rough,
            reflection_coefficient_vertical(grazing, eps) * rough,
        )
    else:
        gammas = (reflection, reflection)

    def power(tx_ax, rx_ax) -> tuple[float, complex]:
        c1, c2 = _two_ray_couplings(
            distance_m, h_tx_m, h_rx_m, tx_antenna, rx_antenna, tx_ax, rx_ax, gammas
        )
        field = c1 * cmath.exp(-1j * k * r1) / r1 + c2 * cmath.exp(-1j * k * r2) / r2
        return abs(field) ** 2, c1

    total, direct = power(tx_axis, rx_axis)
    if xpd_db is not None and (tx_axis != VERTICAL or rx_axis != VERTICAL):
        reference, direct_ref = power(VERTICAL, VERTICAL)
        if abs(direct_ref) > 1e-12:
            deficit = max(0.0, 1.0 - abs(direct) ** 2 / abs(direct_ref) ** 2)
            total += deficit * 10 ** (-xpd_db / 10) * reference
    magnitude = math.sqrt(total) * lam / (4 * math.pi)
    return -20 * math.log10(max(magnitude, 1e-30))


def orientation_loss_db(
    distance_m: float,
    h_tx_m: float,
    h_rx_m: float,
    tx_antenna: Antenna | None,
    rx_antenna: Antenna | None,
    tx_axis: Vector,
    rx_axis: Vector,
    xpd_db: float,
) -> float:
    """Direct-ray loss of an orientation against both antennas vertical.

    For propagation models without a ground ray (free space, log-distance).
    """
    no_ground = (0.0, 0.0)
    c, _ = _two_ray_couplings(
        distance_m, h_tx_m, h_rx_m, tx_antenna, rx_antenna, tx_axis, rx_axis, no_ground
    )
    ref, _ = _two_ray_couplings(
        distance_m,
        h_tx_m,
        h_rx_m,
        tx_antenna,
        rx_antenna,
        VERTICAL,
        VERTICAL,
        no_ground,
    )
    if abs(ref) < 1e-12:
        return 0.0
    match = abs(c) ** 2 / abs(ref) ** 2
    floor = max(0.0, 1.0 - match) * 10 ** (-xpd_db / 10)
    return -10 * math.log10(max(match + floor, 1e-30))


def two_ray_asymptote_db(distance_m: float, h_tx_m: float, h_rx_m: float) -> float:
    """``40 log10 d - 20 log10(h1 h2)``, the far-field limit with Gamma = -1."""
    return 40 * math.log10(distance_m) - 20 * math.log10(h_tx_m * h_rx_m)


def log_distance_loss_db(
    distance_m: float, exponent: float, loss_at_d0_db: float, d0_m: float = 1.0
) -> float:
    """Empirical ``L(d0) + 10 n log10(d / d0)``, for fitted field data."""
    return loss_at_d0_db + 10 * exponent * math.log10(max(distance_m, 1e-3) / d0_m)


# ---------------------------------------------------------------------------
# Diffraction
# ---------------------------------------------------------------------------


def knife_edge_loss_db(nu: float) -> float:
    """ITU-R P.526 eq. (31) single knife-edge loss J(nu); 0 for nu <= -0.78."""
    if nu <= -0.78:
        return 0.0
    t = nu - 0.1
    return 6.9 + 20 * math.log10(math.sqrt(t * t + 1) + t)


def fresnel_nu(height_m: float, d1_m: float, d2_m: float, lam: float) -> float:
    """Diffraction parameter for an edge ``height_m`` above the path line."""
    if d1_m <= 0 or d2_m <= 0:
        return -math.inf
    return height_m * math.sqrt(2 / lam * (1 / d1_m + 1 / d2_m))


def _nu_between(edge, start, end, lam: float) -> float:
    s, z = edge
    s0, z0 = start
    s1, z1 = end
    d1, d2 = s - s0, s1 - s
    if d1 <= 0 or d2 <= 0:
        return -math.inf
    line = z0 + (z1 - z0) * d1 / (s1 - s0)
    return fresnel_nu(z - line, d1, d2, lam)


def deygout_loss_db(edges, start, end, lam: float, depth: int = 1) -> float:
    """Deygout multiple-edge loss for ``edges`` = [(s, z), ...] between the
    terminals ``start`` = (s0, z0) and ``end`` = (s1, z1).

    The principal edge is the one with the largest nu over the whole path;
    edges on each side are then treated against the principal edge's top.
    ``depth`` = 1 limits the method to three edges.
    """
    inside = [e for e in edges if start[0] < e[0] < end[0]]
    if not inside:
        return 0.0
    nus = [_nu_between(e, start, end, lam) for e in inside]
    index = max(range(len(inside)), key=nus.__getitem__)
    loss = knife_edge_loss_db(nus[index])
    if loss <= 0 or depth <= 0:
        return loss
    main = inside[index]
    left = [e for e in inside if e[0] < main[0]]
    right = [e for e in inside if e[0] > main[0]]
    loss += deygout_loss_db(left, start, main, lam, depth - 1)
    loss += deygout_loss_db(right, main, end, lam, depth - 1)
    return loss


# ---------------------------------------------------------------------------
# Vegetation
# ---------------------------------------------------------------------------

#: P.833-10 eq. (2) fit from the St Petersburg campaign (105.9-2117.5 MHz),
#: the only one of its three fits whose frequency range includes 869 MHz.
P833_A1_DB = 1.37
P833_ALPHA = 0.42


def p833_specific_attenuation_db_m(frequency_hz: float) -> float:
    """Typical woodland specific attenuation, vertical polarisation.

    Power-law reading of P.833-10 Figure 2 below 1 GHz (0.2 dB/m at 1 GHz,
    slope 0.657 in log-log).  It gives 0.18 dB/m at 869 MHz; P.833 reports
    0.17 dB/m measured at 949 MHz.  P.833 calls these values only typical.
    """
    f_ghz = frequency_hz / 1e9
    return 0.2 * f_ghz ** (0.657 if f_ghz < 1 else 1.0)


def p833_max_attenuation_db(
    frequency_hz: float, a1_db: float = P833_A1_DB, alpha: float = P833_ALPHA
) -> float:
    return a1_db * (frequency_hz / 1e6) ** alpha


def p833_loss_db(
    depth_m: float,
    specific_db_m: float,
    max_attenuation_db: float,
    terminal_inside: bool,
) -> float:
    """P.833 excess loss: eq. (1) with a terminal in woodland, else ``d gamma``."""
    if depth_m <= 0:
        return 0.0
    if not terminal_inside:
        return depth_m * specific_db_m
    return max_attenuation_db * (
        1 - math.exp(-depth_m * specific_db_m / max_attenuation_db)
    )


def weissberger_loss_db(depth_m: float, frequency_hz: float) -> float:
    """Weissberger (1982) modified exponential decay, f in GHz, d <= 400 m."""
    if depth_m <= 0:
        return 0.0
    f = (frequency_hz / 1e9) ** 0.284
    d = min(depth_m, 400.0)
    if d <= 14:
        return 0.45 * f * d
    return 1.33 * f * d**0.588


def power_sum_loss_db(losses_db) -> float:
    """Loss of several incoherent parallel paths: ``-10 log10 sum 10^(-L/10)``."""
    total = sum(10 ** (-loss / 10) for loss in losses_db)
    return math.inf if total <= 0 else -10 * math.log10(total)
