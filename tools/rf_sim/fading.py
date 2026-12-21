"""Random channel components: correlated shadowing and per-packet fast fading.

* **Shadowing** is log-normal (Gaussian in dB) with the exponential spatial
  autocorrelation of Gudmundson, "Correlation model for shadow fading in
  mobile radio systems", Electronics Letters 27(23), 1991:
  ``R(dx) = sigma^2 exp(-|dx| / d_corr)``.  The field is a sum of random
  plane waves (sum of sinusoids).  Drawing their wave vectors from a
  bivariate Cauchy distribution with scale ``1/d_corr`` gives exactly that
  covariance, because the Cauchy characteristic function is
  ``exp(-|x| / d_corr)``.  One field serves a whole path or grid, so the
  correlation holds in two dimensions, and downlink and uplink share it
  (reciprocity).
* **Fast fading** is Rician with factor K (LOS) or Rayleigh (NLOS, K = 0),
  constant during a packet.  The diffuse part follows a first-order
  Gauss-Markov process whose step correlation is the Clarke/Jakes value
  ``J0(2 pi f_d dt)``; this is the usual AR(1) approximation of the Jakes
  spectrum, not an exact one.  ``f_d`` is the robot's Doppler ``v/lambda``,
  never less than a floor that stands for moving foliage and people.
"""

from __future__ import annotations

import math
import random


def bessel_j0(x: float) -> float:
    """J0 by its power series (|x| <= 8) or the two-term asymptotic form."""
    x = abs(x)
    if x <= 8.0:
        term, total, half_sq, m = 1.0, 1.0, (x / 2) ** 2, 0
        while abs(term) > 1e-15:
            m += 1
            term *= -half_sq / (m * m)
            total += term
        return total
    chi = x - math.pi / 4
    return math.sqrt(2 / (math.pi * x)) * (math.cos(chi) + math.sin(chi) / (8 * x))


class ShadowField:
    """Zero-mean Gaussian field (dB) with exponential spatial correlation."""

    def __init__(
        self,
        sigma_db: float,
        decorrelation_m: float,
        rng: random.Random,
        terms: int = 96,
    ) -> None:
        self.sigma_db = sigma_db
        self.waves: list[tuple[float, float, float]] = []
        if sigma_db <= 0:
            return
        if decorrelation_m <= 0:
            raise ValueError("decorrelation distance must be positive")
        for _ in range(terms):
            scale = 1.0 / (decorrelation_m * max(abs(rng.gauss(0, 1)), 1e-9))
            kx, ky = rng.gauss(0, 1) * scale, rng.gauss(0, 1) * scale
            self.waves.append((kx, ky, rng.uniform(0, 2 * math.pi)))
        self.amplitude = sigma_db * math.sqrt(2.0 / terms)

    def __call__(self, x: float, y: float) -> float:
        if not self.waves:
            return 0.0
        return self.amplitude * sum(
            math.cos(kx * x + ky * y + phase) for kx, ky, phase in self.waves
        )


class FadingProcess:
    """Time-correlated Rician/Rayleigh power gain, one value per packet."""

    def __init__(
        self, rng: random.Random, wavelength_m: float, doppler_floor_hz: float
    ) -> None:
        self.rng = rng
        self.wavelength_m = wavelength_m
        self.doppler_floor_hz = doppler_floor_hz
        self.re = rng.gauss(0, math.sqrt(0.5))
        self.im = rng.gauss(0, math.sqrt(0.5))
        self.t: float | None = None

    def power_gain(self, t: float, k_linear: float, speed_m_s: float = 0.0) -> float:
        if self.t is not None:
            fd = max(speed_m_s / self.wavelength_m, self.doppler_floor_hz)
            rho = bessel_j0(2 * math.pi * fd * max(t - self.t, 0.0))
            rho = max(min(rho, 1.0), -1.0)
            innovation = math.sqrt(max(0.0, 1 - rho * rho) * 0.5)
            self.re = rho * self.re + innovation * self.rng.gauss(0, 1)
            self.im = rho * self.im + innovation * self.rng.gauss(0, 1)
        self.t = t
        los = math.sqrt(k_linear / (k_linear + 1))
        diffuse = math.sqrt(1 / (k_linear + 1))
        re = los + diffuse * self.re
        im = diffuse * self.im
        return re * re + im * im
