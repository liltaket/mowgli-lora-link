import contextlib
import copy
import csv
import io
import math
import random
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from .cli import main
from .fit import FitError, Sample, fit, load_samples
from .options import OPTIONS, derive
from .receiver import RECEIVERS, friis_noise_figure_db
from .scenario import ScenarioError, load_scenario, parse_scenario
from .simulate import AgeStats, age_segments, simulate

SCENARIOS = Path(__file__).with_name("scenarios")

SMALL = {
    "name": "small",
    "base": {"position_m": [0, 0], "antenna_height_m": 3.0},
    "robot": {"antenna_height_m": 0.3, "points": [[40, 0], [3000, 0]]},
    "environment": {"shadowing": {"sigma_db": 4, "decorrelation_m": 10}},
    "obstacles": [
        {
            "type": "building",
            "footprint": [[10, -5], [20, -5], [20, 5], [10, 5]],
            "height_m": 6,
            "wall_loss_db": 10,
        }
    ],
    "options": ["p-today", "o141-d2-5s"],
    "simulation": {"runs": 2, "dwell_s": 40, "warmup_s": 10, "seed": 3},
}


def parse(changes=None, deletions=()):
    data = copy.deepcopy(SMALL)
    for path, value in (changes or {}).items():
        node = data
        keys = path.split(".")
        for key in keys[:-1]:
            node = node[int(key)] if isinstance(node, list) else node[key]
        node[keys[-1]] = value
    for path in deletions:
        node = data
        keys = path.split(".")
        for key in keys[:-1]:
            node = node[key]
        del node[keys[-1]]
    return parse_scenario(data, "test.yaml")


class ScenarioParsing(unittest.TestCase):
    def test_examples_parse(self):
        files = sorted(SCENARIOS.glob("*.yaml"))
        self.assertGreaterEqual(len(files), 3)
        for path in files:
            scenario = load_scenario(path)
            self.assertTrue(scenario.options)

    def assertError(self, pattern, **kw):
        with self.assertRaises(ScenarioError) as ctx:
            parse(**kw)
        self.assertIn(pattern, str(ctx.exception))
        self.assertTrue(str(ctx.exception).startswith("test.yaml: "))

    def test_errors_name_the_key(self):
        self.assertError(
            "base.antenna_height_m: must be a positive number",
            changes={"base.antenna_height_m": -1},
        )
        self.assertError(
            "base.antenna_height_m: must be a number, got 'high'",
            changes={"base.antenna_height_m": "high"},
        )
        self.assertError(
            "robot.antenna_height_m: is required", deletions=["robot.antenna_height_m"]
        )
        self.assertError(
            "obstacles[0].type: must be one of building, vegetation",
            changes={"obstacles.0.type": "tree"},
        )
        self.assertError(
            "obstacles[0].footprint: needs at least 3 points",
            changes={"obstacles.0.footprint": [[0, 0], [1, 1]]},
        )
        self.assertError(
            "obstacles[0].footprint[1]: must be an [x, y] pair",
            changes={"obstacles.0.footprint": [[0, 0], [1], [2, 2]]},
        )

    def test_unknown_keys_and_values(self):
        self.assertError("unknown key(s) colour", changes={"colour": "red"})
        self.assertError(
            "options[0]: unknown option 'p-tomorrow'",
            changes={"options": ["p-tomorrow"]},
        )
        self.assertError(
            "robot: needs exactly one of path, stripes, points, grid, radial",
            changes={"robot.grid": {"x": [0, 10], "y": [0, 10], "step_m": 5}},
        )
        self.assertError(
            "receivers[0]: unknown receiver 'fast'", changes={"receivers": ["fast"]}
        )

    def test_unlawful_override_is_refused(self):
        self.assertError(
            "does not fit band O",
            changes={
                "options": [
                    {"use": "o141-d2-5s", "name": "wide", "bandwidth_hz": 250000}
                ]
            },
        )
        self.assertError(
            "exceeds band P's 5 mW",
            changes={
                "options": [{"use": "p-today", "name": "loud", "base_erp_dbm": 10}]
            },
        )

    def test_invalid_yaml_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.yaml"
            path.write_text("base: [1, 2\n")
            with self.assertRaises(ScenarioError) as ctx:
                load_scenario(path)
            self.assertIn("bad.yaml: invalid YAML", str(ctx.exception))


class Simulation(unittest.TestCase):
    def test_deterministic_with_seed(self):
        scenario = parse()
        a = simulate(scenario, scenario.options[0], RECEIVERS["boosted"], seed=9)
        b = simulate(scenario, scenario.options[0], RECEIVERS["boosted"], seed=9)
        c = simulate(scenario, scenario.options[0], RECEIVERS["boosted"], seed=10)
        self.assertEqual(a.totals, b.totals)
        self.assertEqual(a.positions, b.positions)
        self.assertNotEqual(
            a.positions[1]["mean_snr_db"], c.positions[1]["mean_snr_db"]
        )

    def test_near_point_works_and_far_point_fails(self):
        scenario = parse()
        result = simulate(scenario, OPTIONS["p-today"], RECEIVERS["boosted"])
        near, far = result.positions
        self.assertGreater(near["epoch_delivery"], 0.99)
        self.assertEqual(far["epoch_delivery"], 0.0)
        self.assertEqual(far["p_age_gt_10s"], 1.0)
        self.assertEqual(result.totals["reach_m"], 40.0)

    def test_moving_path_runs(self):
        scenario = parse(
            {
                "robot": {
                    "antenna_height_m": 0.3,
                    "path": [[30, 0], [60, 0]],
                    "speed_m_s": 0.5,
                }
            },
        )
        result = simulate(
            scenario, OPTIONS["o141-d3-3s"], RECEIVERS["boosted_lna"], runs=1
        )
        self.assertGreater(result.totals["epochs"], 0)
        self.assertGreater(result.totals["uplink_success"], 0.9)

    def test_power_saving_and_lna_noise_figures(self):
        boosted = RECEIVERS["boosted"].system_noise_figure_db(0.0, True)
        saving = RECEIVERS["power_saving"].system_noise_figure_db(0.0, True)
        lna = RECEIVERS["boosted_lna"].system_noise_figure_db(0.0, True)
        self.assertAlmostEqual(boosted, 6.5)
        self.assertAlmostEqual(saving, 9.5)
        self.assertLess(lna, 4.0)
        self.assertAlmostEqual(friis_noise_figure_db([(3.0, -3.0), (6.5, 0)]), 9.5)

    def test_2g4_option_uses_its_own_radio(self):
        option = OPTIONS["g25-d3-1s"]
        chip = replace(option, radio="sx1280", base_erp_dbm=9.0, robot_erp_dbm=9.0)
        self.assertLess(option.radio_noise_figure_db, chip.radio_noise_figure_db - 2.0)
        with self.assertRaisesRegex(ValueError, "2G4's"):
            replace(option, robot_erp_dbm=option.robot_erp_dbm + 0.1)
        # The chip alone stops at 12.5 dBm; the front end reaches further.
        with self.assertRaisesRegex(ValueError, "delivers at most"):
            replace(
                option,
                radio="sx1280",
                base_antenna=replace(option.base_antenna, cable_loss_db=2.0),
            )

    def test_age_segments(self):
        stats = AgeStats()
        arrivals = [(1.5, 1.0), (4.5, 4.0)]
        for a, b, e in age_segments(arrivals, 0.0, 10.0, 0.0):
            stats.add_segment(a, b, e)
        self.assertAlmostEqual(stats.total_s, 10.0)
        self.assertAlmostEqual(stats.max_age_s, 6.0)
        self.assertAlmostEqual(stats.above_s[2.0], 0.0 + 1.5 + 4.0)
        self.assertAlmostEqual(stats.above_s[5.0], 1.0)

    def test_option_override(self):
        option = derive(OPTIONS["p-today"], {"name": "p-sf6", "spreading_factor": 6})
        self.assertEqual(option.phy.spreading_factor, 6)


class Fit(unittest.TestCase):
    def synthetic(self, n=2.8, sigma=4.0, count=3000):
        rng = random.Random(1)
        samples = []
        lat0 = 59.0
        for i in range(count):
            d = 10 + i * 0.2
            loss = 40 + 10 * n * math.log10(d) + rng.gauss(0, sigma)
            signal = 6.99 + 2.15 + 2.15 - loss
            snr = signal + 113.5
            rssi = signal + 10 * math.log10(1 + 10 ** (-snr / 10))
            samples.append(Sample(i + 1, d, rssi, snr, lat0 + d / 111_000, 18.0))
        return samples

    def test_recovers_exponent_and_sigma(self):
        result = fit(self.synthetic(), tx_erp_dbm=6.99, local_mean_m=0.1)
        self.assertAlmostEqual(result["path_loss_exponent"], 2.8, delta=0.1)
        self.assertAlmostEqual(result["shadowing_sigma_db"], 4.0, delta=0.4)
        self.assertAlmostEqual(result["loss_at_d0_db"], 40.0, delta=2.0)

    def test_reads_range_probe_csv_and_rejects_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "walk.csv"
            fields = ["time_utc", "elapsed_s", "sequence", "rssi_dbm", "snr_db", "size"]
            fields += [
                "latitude",
                "longitude",
                "fix_quality",
                "position_age_s",
                "distance_m",
            ]
            with good.open("w", newline="") as sink:
                writer = csv.DictWriter(sink, fields)
                writer.writeheader()
                for s in self.synthetic(count=200):
                    writer.writerow(
                        {
                            "sequence": s.sequence,
                            "rssi_dbm": s.rssi_dbm,
                            "snr_db": s.snr_db,
                            "latitude": s.latitude,
                            "longitude": s.longitude,
                            "distance_m": s.distance_m,
                        }
                    )
            self.assertEqual(len(load_samples(good)), 200)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["fit", str(good)]), 0)
            self.assertIn("path-loss exponent", out.getvalue())
            bad = Path(tmp) / "other.csv"
            bad.write_text("a,b\n1,2\n")
            with self.assertRaises(FitError):
                load_samples(bad)


class Cli(unittest.TestCase):
    def test_run_writes_outputs(self):
        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "small.yaml"
            path.write_text(yaml.safe_dump(SMALL))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(
                    [
                        "run",
                        str(path),
                        "--option",
                        "o141-d2-5s",
                        "--runs",
                        "1",
                        "--csv",
                        str(Path(tmp) / "out.csv"),
                        "--json",
                        str(Path(tmp) / "out.json"),
                        "--svg",
                        str(Path(tmp) / "maps"),
                    ]
                )
            self.assertEqual(code, 0)
            self.assertIn("SIMULATION", out.getvalue())
            rows = list(csv.DictReader((Path(tmp) / "out.csv").open()))
            self.assertEqual(len(rows), 2)
            svg = (Path(tmp) / "maps" / "small_o141-d2-5s_boosted.svg").read_text()
            self.assertTrue(svg.startswith("<svg"))

    def test_bad_scenario_exits_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(main(["run", "/nonexistent/scenario.yaml"]), 2)
        self.assertIn("cannot read", err.getvalue())


if __name__ == "__main__":
    unittest.main()
