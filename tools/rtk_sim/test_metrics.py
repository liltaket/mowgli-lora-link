import gzip
import math
import tempfile
import unittest
from pathlib import Path

from tools.rtk_sim import metrics

TRUTH = (2998198.7601, 931449.7115, 5533392.6405)  # a point near 60.6 N, 17.3 E
WEEK = 2447


def offset(
    north: float = 0.0, east: float = 0.0, up: float = 0.0
) -> tuple[float, float, float]:
    lat, lon, _ = metrics.ecef_to_llh(TRUTH)
    sl, cl, so, co = math.sin(lat), math.cos(lat), math.sin(lon), math.cos(lon)
    dx = -so * east - sl * co * north + cl * co * up
    dy = co * east - sl * so * north + cl * so * up
    dz = cl * north + sl * up
    return TRUTH[0] + dx, TRUTH[1] + dy, TRUTH[2] + dz


def pos_line(tow: float, xyz, q: int, age: float = 0.0, ratio: float = 0.0) -> str:
    return (
        f"{WEEK} {tow:10.3f} {xyz[0]:14.4f} {xyz[1]:14.4f} {xyz[2]:14.4f} {q:3d} {20:3d}"
        f"   0.0100   0.0100   0.0100   0.0000   0.0000   0.0000 {age:6.2f} {ratio:6.1f}"
    )


def sol(tow: float, q: int, north: float = 0.0, age: float = 0.0) -> metrics.Solution:
    return metrics.Solution(
        WEEK * metrics.WEEK + tow, offset(north=north), q, 20, age, 0.0
    )


class GeometryTest(unittest.TestCase):
    def test_llh_of_truth(self):
        lat, lon, height = metrics.ecef_to_llh(TRUTH)
        self.assertAlmostEqual(60.595, math.degrees(lat), places=2)
        self.assertAlmostEqual(17.259, math.degrees(lon), places=2)
        self.assertGreater(height, 0)
        self.assertLess(height, 200)

    def test_enu_error_round_trip(self):
        east, north, up = metrics.enu_error(
            offset(north=0.03, east=-0.04, up=0.1), TRUTH
        )
        self.assertAlmostEqual(-0.04, east, places=6)
        self.assertAlmostEqual(0.03, north, places=6)
        self.assertAlmostEqual(0.1, up, places=6)

    def test_percentile(self):
        self.assertIsNone(metrics.percentile([], 50))
        self.assertEqual(3.0, metrics.percentile([3.0], 95))
        self.assertEqual(2.5, metrics.percentile([1, 2, 3, 4], 50))
        self.assertAlmostEqual(3.85, metrics.percentile([1, 2, 3, 4], 95))


class ReadPosTest(unittest.TestCase):
    def test_read_plain_and_gzip(self):
        text = (
            "% header\n% GPST x y z\n"
            + pos_line(100.0, TRUTH, 1, 2.0, 12.5)
            + "\n"
            + pos_line(101.0, TRUTH, 2, 3.0)
            + "\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "a.pos"
            plain.write_text(text)
            packed = Path(tmp) / "a.pos.gz"
            with gzip.open(packed, "wt") as handle:
                handle.write(text)
            for path in (plain, packed):
                rows = metrics.read_pos(path)
                self.assertEqual(2, len(rows))
                self.assertEqual(WEEK * metrics.WEEK + 100.0, rows[0].time)
                self.assertEqual(
                    (1, 2.0, 12.5), (rows[0].q, rows[0].age, rows[0].ratio)
                )
                self.assertEqual(2, rows[1].q)


class RunMetricsTest(unittest.TestCase):
    def test_fix_ratio_errors_and_wrong_fixes(self):
        rows = [sol(t, 1, north=0.01) for t in range(90)]
        rows += [sol(90 + t, 1, north=0.07) for t in range(5)]  # wrong by 7 cm
        rows += [sol(95 + t, 1, north=0.2) for t in range(2)]  # wrong by 20 cm
        rows += [sol(97, 2, north=0.5), sol(98, 5, north=2.0)]
        summary = metrics.run_metrics(rows, TRUTH, epochs=100).summary()
        self.assertAlmostEqual(0.97, summary["fix_ratio"])
        self.assertAlmostEqual(0.01, summary["float_ratio"])
        self.assertAlmostEqual(0.01, summary["h50_fix"], places=4)
        self.assertAlmostEqual(7 / 97, summary["wrong5"])
        self.assertAlmostEqual(2 / 97, summary["wrong10"])
        self.assertGreater(summary["h95_all"], summary["h95_fix"] - 1e-9)

    def test_merge_pools_windows(self):
        a = metrics.run_metrics([sol(0, 1), sol(1, 2)], TRUTH, 2)
        b = metrics.run_metrics([sol(0, 1)], TRUTH, 4)
        merged = a.merge(b).summary()
        self.assertEqual(6, merged["epochs"])
        self.assertAlmostEqual(2 / 6, merged["fix_ratio"])

    def test_no_fixes(self):
        summary = metrics.run_metrics([sol(0, 2)], TRUTH, 1).summary()
        self.assertEqual(0.0, summary["fix_ratio"])
        self.assertIsNone(summary["h95_fix"])
        self.assertIsNone(summary["wrong10"])


class FirstFixTest(unittest.TestCase):
    def test_first_fix_and_first_correct_fix(self):
        start = WEEK * metrics.WEEK + 1000.0
        rows = [sol(1000 + t, 2) for t in range(30)]
        rows += [sol(1030, 1, north=0.15)]  # wrong fix first
        rows += [sol(1031 + t, 1, north=0.004) for t in range(10)]
        result = metrics.first_fix(rows, start, TRUTH)
        self.assertEqual(30.0, result.ttff)
        self.assertEqual(31.0, result.ttcf)
        self.assertTrue(result.wrong)

    def test_summary_counts_censored_starts(self):
        samples = [metrics.FirstFix(t, t, False) for t in (20.0, 30.0, 40.0)] + [
            metrics.FirstFix(None, None, False)
        ]
        summary = metrics.ttff_summary(samples, 600.0)
        self.assertEqual(4, summary["starts"])
        self.assertEqual(3, summary["fixed_starts"])
        self.assertEqual(35.0, summary["ttff50"])
        self.assertIsNone(summary["ttff90"])  # lands on the start that never fixed


class PairingTest(unittest.TestCase):
    base = tuple(WEEK * metrics.WEEK + t for t in (0.0, 5.0, 10.0))

    def test_real_time_pairing_passes(self):
        rows = [sol(t, 1, age=t % 5) for t in range(14)]
        check = metrics.check_pairing(rows, self.base)
        self.assertEqual((14, 0, 0), (check.checked, check.future, check.mismatched))
        self.assertEqual(4.0, check.max_age)

    def test_future_base_epoch_detected(self):
        # nearest-in-time pairing: rover 3 s uses base 5 s (age -2)
        rows = [sol(3, 1, age=-2.0), sol(4, 2, age=-1.0), sol(6, 5, age=0.0)]
        check = metrics.check_pairing(rows, self.base)
        self.assertEqual((2, 2, 2), (check.checked, check.future, check.mismatched))

    def test_older_base_than_latest_detected(self):
        rows = [sol(7, 1, age=7.0)]  # base 0 s used although base 5 s existed
        check = metrics.check_pairing(rows, self.base)
        self.assertEqual((0, 1), (check.future, check.mismatched))


if __name__ == "__main__":
    unittest.main()
