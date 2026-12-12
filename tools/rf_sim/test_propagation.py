import math
import random
import unittest

from . import propagation as prop
from .fading import FadingProcess, ShadowField, bessel_j0
from .geometry import Obstacle, inside_intervals, obstruction

F868 = 868e6
F869 = 869.85e6


class FreeSpace(unittest.TestCase):
    def test_one_km_at_868_mhz(self):
        self.assertAlmostEqual(prop.free_space_loss_db(1000, F868), 91.2, delta=0.05)

    def test_six_db_per_doubling(self):
        a = prop.free_space_loss_db(100, F869)
        b = prop.free_space_loss_db(200, F869)
        self.assertAlmostEqual(b - a, 20 * math.log10(2), places=9)


class TwoRay(unittest.TestCase):
    def test_tends_to_forty_log_d_with_perfect_reflection(self):
        for d in (5_000, 20_000):
            loss = prop.two_ray_loss_db(d, 4.0, 0.3, F869, None, reflection=-1)
            self.assertAlmostEqual(
                loss, prop.two_ray_asymptote_db(d, 4.0, 0.3), delta=0.1
            )

    def test_real_ground_slope_approaches_forty_db_per_decade(self):
        ground = prop.ground_preset("medium_dry", F869)
        a = prop.two_ray_loss_db(20_000, 4.0, 0.3, F869, ground)
        b = prop.two_ray_loss_db(200_000, 4.0, 0.3, F869, ground)
        self.assertAlmostEqual(b - a, 40.0, delta=0.2)
        # Vertical polarisation over real ground keeps a constant offset from
        # the Gamma = -1 asymptote (a minimum effective antenna height).
        offset = b - prop.two_ray_asymptote_db(200_000, 4.0, 0.3)
        self.assertLess(offset, 0.0)
        self.assertGreater(offset, -3.0)

    def test_short_range_stays_near_free_space(self):
        ground = prop.ground_preset("medium_dry", F869)
        for d in (2.0, 5.0, 10.0):
            loss = prop.two_ray_loss_db(d, 1.5, 0.3, F869, ground)
            free = prop.free_space_loss_db(math.hypot(d, 1.2), F869)
            # Two rays of at most equal strength: between FS - 6 dB and deep nulls.
            self.assertGreater(loss, free - 6.1)

    def test_vertical_reflection_coefficient(self):
        eps = prop.ground_preset("wet", F869).complex_permittivity(F869)
        self.assertAlmostEqual(prop.reflection_coefficient_vertical(1e-6, eps), -1, 3)
        for angle in (0.01, 0.1, 0.5, 1.2):
            self.assertLess(abs(prop.reflection_coefficient_vertical(angle, eps)), 1)

    def test_collinear_pattern_peaks_at_horizon(self):
        ant = prop.Antenna(8.05, prop.collinear_elements(8.05))
        self.assertEqual(ant.elements, 4)
        self.assertAlmostEqual(ant.field(0.0), 1.0)
        self.assertLess(ant.field(math.radians(20)), ant.field(math.radians(5)))


class Diffraction(unittest.TestCase):
    def test_knife_edge_at_grazing_is_six_db(self):
        self.assertAlmostEqual(prop.knife_edge_loss_db(0.0), 6.0, delta=0.05)

    def test_knife_edge_limits_and_monotonic(self):
        self.assertEqual(prop.knife_edge_loss_db(-0.78), 0.0)
        values = [prop.knife_edge_loss_db(v / 10) for v in range(-7, 60)]
        self.assertEqual(values, sorted(values))
        # Large nu: J ~ 13 + 20 log10(nu) (P.526 approximation).
        self.assertAlmostEqual(
            prop.knife_edge_loss_db(10), 13 + 20 * math.log10(10), delta=0.3
        )

    def test_deygout_single_edge_equals_knife_edge(self):
        lam = prop.wavelength_m(F869)
        nu = prop.fresnel_nu(2.0, 40.0, 60.0, lam)
        loss = prop.deygout_loss_db([(40.0, 3.0)], (0.0, 1.0), (100.0, 1.0), lam)
        self.assertAlmostEqual(loss, prop.knife_edge_loss_db(nu), places=9)

    def test_power_sum(self):
        self.assertAlmostEqual(prop.power_sum_loss_db([10, 10]), 10 - 3.0103, 3)


class Vegetation(unittest.TestCase):
    def test_p833_saturates_inside_and_is_linear_outside(self):
        self.assertAlmostEqual(prop.p833_loss_db(20, 0.2, 25, False), 4.0)
        deep = prop.p833_loss_db(5000, 0.2, 25, True)
        self.assertAlmostEqual(deep, 25, delta=1e-6)
        self.assertLess(prop.p833_loss_db(50, 0.2, 25, True), 50 * 0.2)

    def test_p833_defaults_at_869_mhz(self):
        self.assertAlmostEqual(prop.p833_specific_attenuation_db_m(F869), 0.18, 2)
        self.assertAlmostEqual(prop.p833_max_attenuation_db(F869), 23.5, delta=0.2)

    def test_weissberger_is_continuous_at_14_m(self):
        below = prop.weissberger_loss_db(14.0, F869)
        above = prop.weissberger_loss_db(14.0001, F869)
        self.assertAlmostEqual(below, above, delta=0.1)


class Geometry(unittest.TestCase):
    HOUSE = Obstacle(
        "house", "building", ((8, -6), (20, -6), (20, 6), (8, 6)), 6.5, 12.0, 0.5
    )

    def test_inside_intervals(self):
        self.assertEqual(
            inside_intervals((0, 0), (40, 0), self.HOUSE.footprint), [(0.2, 0.5)]
        )
        self.assertEqual(inside_intervals((0, 10), (40, 10), self.HOUSE.footprint), [])

    def test_house_between_blocks_and_adds_loss(self):
        hit = obstruction((0, 0), 3.0, (60, 0), 0.3, [self.HOUSE], F869)
        self.assertTrue(hit.nlos)
        self.assertGreater(hit.excess_db, 20)
        self.assertLess(hit.excess_db, 2 * 12 + 12 * 0.5 + 0.01)

    def test_house_far_to_the_side_costs_nothing(self):
        clear = obstruction((0, 0), 3.0, (60, 60), 0.3, [self.HOUSE], F869)
        self.assertFalse(clear.nlos)
        self.assertEqual(clear.excess_db, 0.0)

    def test_ray_above_roof_is_line_of_sight(self):
        over = obstruction((0, 0), 30.0, (60, 0), 25.0, [self.HOUSE], F869)
        self.assertFalse(over.nlos)
        self.assertLess(over.excess_db, 6.1)


class RandomComponents(unittest.TestCase):
    def test_bessel_j0(self):
        self.assertAlmostEqual(bessel_j0(0), 1.0)
        self.assertAlmostEqual(bessel_j0(2.404825557695773), 0.0, places=6)
        self.assertAlmostEqual(bessel_j0(10.0), -0.245935764, places=3)

    def test_shadow_field_statistics_and_correlation(self):
        rng = random.Random(7)
        values, near, far = [], [], []
        for _ in range(200):
            field = ShadowField(6.0, 20.0, rng)
            values.append(field(0.0, 0.0))
            near.append((field(0.0, 0.0), field(5.0, 0.0)))
            far.append((field(0.0, 0.0), field(0.0, 200.0)))
        sigma = math.sqrt(sum(v * v for v in values) / len(values))
        self.assertAlmostEqual(sigma, 6.0, delta=1.0)

        def corr(pairs):
            return sum(a * b for a, b in pairs) / len(pairs) / 36.0

        self.assertGreater(corr(near), 0.55)  # exp(-5/20) = 0.78
        self.assertLess(abs(corr(far)), 0.25)  # exp(-10) = 0

    def test_rician_mean_power_is_one(self):
        rng = random.Random(3)
        fade = FadingProcess(rng, 0.345, 0.5)
        gains = [fade.power_gain(t * 10.0, 4.0) for t in range(4000)]
        self.assertAlmostEqual(sum(gains) / len(gains), 1.0, delta=0.06)


if __name__ == "__main__":
    unittest.main()
