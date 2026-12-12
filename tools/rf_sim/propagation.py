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
    """Vertical antenna: peak gain and an elevation field pattern.

    ``elements`` = 1 is a half-wave dipole.  More elements model a collinear
    as an in-phase vertical array of half-wave dipoles spaced half a
    wavelength (array factor times the dipole element pattern).  The peak gain
    is given separately; the pattern is normalised to 1 at the horizon.  This
    is an idealised pattern, not a measurement of any product.
    """

    gain_dbi: float = DIPOLE_GAIN_DBI
    elements: int = 1
    #: Feed cable and connector loss between radio and antenna, dB.
    cable_loss_db: float = 0.0

    def field(self, elevation_rad: float) -> float:
        e = abs(elevation_rad)
        ce = math.cos(e)
        if ce < 1e-9:
            return 0.0
        element = abs(math.cos(math.pi / 2 * math.sin(e)) / ce)
        if self.elements <= 1:
            return element
        psi = math.pi / 2 * math.sin(e)
        denom = self.elements * math.sin(psi)
        array = (
            1.0 if abs(denom) < 1e-12 else abs(math.sin(self.elements * psi) / denom)
        )
        return element * array

    def gain_toward_dbi(self, elevation_rad: float) -> float:
        f = self.field(elevation_rad)
        return self.gain_dbi + (20 * math.log10(f) if f > 1e-12 else -240.0)


def collinear_elements(gain_dbi: float) -> int:
    """Element count whose idealised array gain is closest to ``gain_dbi``."""
    return max(1, round(10 ** ((gain_dbi - DIPOLE_GAIN_DBI) / 10)))


# ---------------------------------------------------------------------------
# Two-ray
# ---------------------------------------------------------------------------


def two_ray_loss_db(
    distance_m: float,
    h_tx_m: float,
    h_rx_m: float,
    frequency_hz: float,
    ground: Ground | None,
    tx_antenna: Antenna | None = None,
    rx_antenna: Antenna | None = None,
    reflection: complex | None = None,
) -> float:
    """Exact flat-earth two-ray loss, relative to the antennas' peak gains.

    ``distance_m`` is the horizontal distance.  The two rays leave and arrive
    at different elevation angles, so each is weighted by both normalised
    field patterns; the peak gains are added by the caller.  ``reflection``
    overrides the ground coefficient (``-1`` gives the textbook asymptote).
    """
    if distance_m <= 0 or h_tx_m <= 0 or h_rx_m <= 0:
        raise ValueError("distance and heights must be positive")
    lam = wavelength_m(frequency_hz)
    k = 2 * math.pi / lam
    dh = h_tx_m - h_rx_m
    sh = h_tx_m + h_rx_m
    r1 = math.hypot(distance_m, dh)
    r2 = math.hypot(distance_m, sh)
    grazing = math.atan2(sh, distance_m)
    if reflection is None:
        if ground is None:
            raise ValueError("ground or reflection is required")
        gamma = reflection_coefficient_vertical(
            grazing, ground.complex_permittivity(frequency_hz)
        )
        gamma *= roughness_factor(grazing, ground.roughness_m, lam)
    else:
        gamma = reflection
    direct_el = math.atan2(dh, distance_m)
    ft1 = tx_antenna.field(direct_el) if tx_antenna else 1.0
    fr1 = rx_antenna.field(direct_el) if rx_antenna else 1.0
    ft2 = tx_antenna.field(grazing) if tx_antenna else 1.0
    fr2 = rx_antenna.field(grazing) if rx_antenna else 1.0
    field = ft1 * fr1 * cmath.exp(-1j * k * r1) / r1
    field += gamma * ft2 * fr2 * cmath.exp(-1j * k * r2) / r2
    magnitude = abs(field) * lam / (4 * math.pi)
    return -20 * math.log10(max(magnitude, 1e-30))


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
