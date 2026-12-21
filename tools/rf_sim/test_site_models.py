"""Antenna orientation, terrain, indoor base and the site study."""

import cmath
import copy
import math
import unittest

from . import propagation as prop
from .geometry import Obstacle, obstruction
from .options import ANTENNAS, OPTIONS, derive
from .scenario import ScenarioError, parse_scenario
from .simulate import headings, link_table
from .site_study import RADIOS, conducted_dbm, erp_dbm, radio_option
from .terrain import Terrain, terrain_path

F = 869.85e6
LAM = prop.wavelength_m(F)
GROUND = prop.ground_preset("medium_dry", F, 0.02)
FPC = ANTENNAS["kit_fpc"]
H = prop.horizontal_axis


def scalar_two_ray(d, ht, hr, antenna):
    """The vertical-only two-ray formula, written out independently."""
    k = 2 * math.pi / LAM
    r1, r2 = math.hypot(d, ht - hr), math.hypot(d, ht + hr)
    g = math.atan2(ht + hr, d)
    gamma = prop.reflection_coefficient_vertical(g, GROUND.complex_permittivity(F))
    gamma *= prop.roughness_factor(g, GROUND.roughness_m, LAM)
    e1, e2 = math.atan2(ht - hr, d), g
    f = antenna.field(e1) ** 2 * cmath.exp(-1j * k * r1) / r1
    f += gamma * antenna.field(e2) ** 2 * cmath.exp(-1j * k * r2) / r2
    return -20 * math.log10(abs(f) * LAM / (4 * math.pi))


class Orientation(unittest.TestCase):
    def test_vertical_pair_matches_the_scalar_formula(self):
        for antenna in (prop.Antenna(), FPC, prop.Antenna(8.05, 4)):
            for d, ht, hr in ((5, 1, 0.3), (60, 4.5, 0.35), (900, 8, 0.3)):
                a = prop.two_ray_loss_db(d, ht, hr, F, GROUND, antenna, antenna)
                self.assertAlmostEqual(a, scalar_two_ray(d, ht, hr, antenna), places=9)

    def test_element_patterns(self):
        self.assertAlmostEqual(FPC.field_from_axis(math.pi / 6), 0.5, places=12)
        self.assertAlmostEqual(prop.Antenna().field_from_axis(math.pi / 2), 1.0)
        self.assertEqual(FPC.field_from_axis(0.0), 0.0)
        with self.assertRaises(ValueError):
            prop.Antenna(element="patch")

    def test_crossed_antennas_lose_about_the_xpd(self):
        for xpd in (6.0, 10.0, 20.0):
            ref = prop.two_ray_loss_db(100, 4.5, 0.35, F, GROUND, FPC, FPC)
            crossed = prop.two_ray_loss_db(
                100,
                4.5,
                0.35,
                F,
                GROUND,
                FPC,
                FPC,
                None,
                prop.VERTICAL,
                H(math.pi / 2),
                xpd,
            )
            self.assertAlmostEqual(crossed - ref, xpd, delta=0.1)

    def test_without_scatter_crossed_antennas_couple_nothing(self):
        loss = prop.two_ray_loss_db(
            100, 4.5, 0.35, F, GROUND, FPC, FPC, None, prop.VERTICAL, H(math.pi / 2)
        )
        self.assertGreater(loss, 200)

    def test_parallel_horizontal_broadside_is_co_polarised(self):
        ref = prop.two_ray_loss_db(400, 3.0, 0.35, F, GROUND, FPC, FPC)
        flat = prop.two_ray_loss_db(
            400,
            3.0,
            0.35,
            F,
            GROUND,
            FPC,
            FPC,
            None,
            H(math.pi / 2),
            H(math.pi / 2),
            15,
        )
        self.assertLess(abs(flat - ref), 3.0)

    def test_orientation_loss_for_free_space(self):
        self.assertAlmostEqual(
            prop.orientation_loss_db(
                50, 2, 2, FPC, FPC, prop.VERTICAL, H(math.pi / 2), 12.0
            ),
            12.0,
            places=6,
        )
        self.assertAlmostEqual(
            prop.orientation_loss_db(
                50, 2, 2, FPC, FPC, H(math.pi / 2), H(math.pi / 2), 12.0
            ),
            0.0,
            places=6,
        )


class Terrain_(unittest.TestCase):
    @staticmethod
    def grid(fn, step=10.0, n=41):
        return Terrain(
            -200,
            -200,
            step,
            tuple(
                tuple(fn(-200 + i * step, -200 + j * step) for i in range(n))
                for j in range(n)
            ),
        )

    def test_flat_and_sloped_ground_change_nothing(self):
        for fn in (lambda x, y: 30.0, lambda x, y: 30 + 0.05 * x - 0.02 * y):
            p = terrain_path(self.grid(fn), (0, 0), 1.5, (150, 40), 0.35, LAM)
            self.assertAlmostEqual(p.base_height_m, 1.5, places=6)
            self.assertAlmostEqual(p.robot_height_m, 0.35, places=6)
            self.assertAlmostEqual(p.diffraction_db, 0.0, places=6)

    def test_valley_raises_effective_heights(self):
        p = terrain_path(
            self.grid(lambda x, y: 1e-4 * (x - 100) ** 2),
            (0, 0),
            1.0,
            (200, 0),
            0.35,
            LAM,
        )
        self.assertGreater(p.base_height_m, 1.5)
        self.assertGreater(p.robot_height_m, 0.9)  # from 0.35 m
        self.assertEqual(p.diffraction_db, 0.0)

    def test_ridge_adds_diffraction(self):
        ridge = self.grid(lambda x, y: 8.0 if 90 <= x <= 110 else 0.0)
        p = terrain_path(ridge, (0, 0), 2.0, (200, 0), 0.35, LAM)
        self.assertGreater(p.diffraction_db, 10.0)

    def test_interpolation_and_clamping(self):
        t = Terrain(0, 0, 10, ((0.0, 10.0), (20.0, 30.0)))
        self.assertAlmostEqual(t.height(5, 5), 15.0)
        self.assertAlmostEqual(t.height(-50, 99), 20.0)
        with self.assertRaises(ValueError):
            Terrain(0, 0, 10, ((0.0, 1.0), (2.0,)))


class IndoorBase(unittest.TestCase):
    HOUSE = Obstacle(
        "house", "building", ((-6, -5), (6, -5), (6, 5), (-6, 5)), 7.0, 12.0, 1.0
    )

    def test_indoor_base_only_goes_through_the_walls(self):
        out = obstruction((0, -4), 4.5, (0, 60), 0.35, [self.HOUSE], F)
        self.assertAlmostEqual(out.excess_db, 12.0 + 9.0, places=6)
        front = obstruction((0, -4), 4.5, (0, -30), 0.35, [self.HOUSE], F)
        self.assertAlmostEqual(front.excess_db, 12.0 + 1.0, places=6)

    def test_mast_above_the_roof_is_not_indoor(self):
        out = obstruction((0, 0), 9.0, (0, 60), 0.35, [self.HOUSE], F)
        self.assertLess(out.excess_db, 12.0)


BASE = {
    "name": "orient",
    "base": {"position_m": [0, 0], "antenna_height_m": 3.0},
    "robot": {"antenna_height_m": 0.35, "path": [[50, -20], [50, 20]]},
    "environment": {"xpd_db": 10},
    "options": [
        {"use": "p-today", "base_antenna": "kit_fpc", "robot_antenna": "kit_fpc"}
    ],
}


class ScenarioKeys(unittest.TestCase):
    def test_flat_robot_antenna_costs_about_the_xpd(self):
        upright = parse_scenario(BASE)
        flat = parse_scenario(
            BASE | {"robot": BASE["robot"] | {"antenna_axis": "horizontal"}}
        )
        a = link_table(upright, upright.options[0]).downlink_dbm
        b = link_table(flat, flat.options[0]).downlink_dbm
        # The robot drives across the link: broadside, crossed polarisation.
        self.assertAlmostEqual(a[20] - b[20], 10.0, delta=0.3)

    def test_mount_angle_along_the_link_points_it_at_the_base(self):
        robot = BASE["robot"] | {"antenna_axis": "horizontal", "antenna_mount_deg": 90}
        sc = parse_scenario(BASE | {"robot": robot})
        upright = parse_scenario(BASE)
        a = link_table(upright, upright.options[0]).downlink_dbm[20]
        b = link_table(sc, sc.options[0]).downlink_dbm[20]
        self.assertGreater(a - b, 8.0)

    def test_keys_are_checked(self):
        bad = copy.deepcopy(BASE)
        bad["base"]["antenna_bearing_deg"] = 90
        with self.assertRaisesRegex(ScenarioError, "antenna_bearing_deg"):
            parse_scenario(bad)
        bad = copy.deepcopy(BASE)
        bad["robot"]["heading_deg"] = 10
        with self.assertRaisesRegex(ScenarioError, "heading_deg"):
            parse_scenario(bad)
        bad = copy.deepcopy(BASE)
        bad["options"][0]["base_antenna"] = "patch"
        with self.assertRaisesRegex(ScenarioError, "base_antenna"):
            parse_scenario(bad)

    def test_terrain_section(self):
        sc = parse_scenario(
            BASE | {"terrain": {"origin_m": [-100, -100], "step_m": 50,
                                "heights_m": [[0, 0, 0, 0, 0]] * 5}}
        )  # fmt: skip
        flat = parse_scenario(BASE)
        a = link_table(sc, sc.options[0]).downlink_dbm
        b = link_table(flat, flat.options[0]).downlink_dbm
        self.assertEqual([round(x, 9) for x in a], [round(x, 9) for x in b])

    def test_headings_skip_repeated_points(self):
        sc = parse_scenario(BASE)
        out = headings(sc, [(0, 0), (0, 0), (10, 0), (10, 0)])
        self.assertEqual(out, [(1.0, 0.0)] * 4)

    def test_preset_keeps_short_element(self):
        option = derive(OPTIONS["p-today"], {"robot_antenna": "kit_fpc"})
        self.assertEqual(option.robot_antenna.element, "short")
        self.assertEqual(option.base_antenna, OPTIONS["p-today"].base_antenna)


class SiteStudy(unittest.TestCase):
    def test_band_p_keeps_the_firmware_margin(self):
        self.assertEqual(conducted_dbm("P", FPC), 6.0)
        self.assertAlmostEqual(erp_dbm("P", FPC), 3.89, places=2)
        self.assertAlmostEqual(erp_dbm("P", FPC, today_flags=True), 1.89, places=2)
        self.assertLessEqual(erp_dbm("P", ANTENNAS["rod_2dbi"]), 10 * math.log10(5) - 3)
        self.assertAlmostEqual(erp_dbm("O", FPC), 19.89, places=2)

    def test_every_radio_option_is_lawful(self):
        for radio in RADIOS:
            for antenna in ("kit_fpc", "rod_2dbi"):
                option = radio_option(radio, ANTENNAS[antenna], ANTENNAS[antenna])
                self.assertLess(option.base_airtime_fraction, 0.65)


if __name__ == "__main__":
    unittest.main()
