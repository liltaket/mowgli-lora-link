import unittest

from tools.rf_sim import trade_study as ts


class LocationReachTest(unittest.TestCase):
    def test_stops_where_too_few_locations_pass(self):
        distances = [100 * 1.06**i for i in range(60)]
        samples = []
        for d in distances:
            # Four realisations: all pass to 1 km, one fails to 2 km, then all fail.
            failing = 0 if d <= 1000 else 1 if d <= 2000 else 4
            samples += [(d, k >= failing) for k in range(4)]
        # 75 % pass beyond 1 km: enough at 50 %, not at 90 %; the window
        # (a factor 1.15 either side) pulls the 90 % reach below 1 km.
        self.assertLess(ts.location_reach(samples, 0.9), 1000)
        self.assertGreater(ts.location_reach(samples, 0.9), 1000 / 1.15 / 1.06)
        self.assertGreater(ts.location_reach(samples, 0.5), 1500)
        self.assertLess(ts.location_reach(samples, 0.5), 2000)

    def test_failing_first_point_gives_zero(self):
        self.assertEqual(ts.location_reach([(25.0, False), (30.0, True)]), 0.0)


class ExchangeTest(unittest.TestCase):
    def test_tiers(self):
        self.assertEqual(ts.tier("D1", 2), "A")
        self.assertEqual(ts.tier("D2", 5), "B")
        self.assertEqual(ts.tier("D4", 3), "B")
        self.assertEqual(ts.tier("D4", 5), "C")
        self.assertIsNone(ts.tier("full", 15))

    def test_slower_modulation_buys_about_3_db_per_doubling(self):
        rates = [rate for *_, rate in ts.exchange_rate()[1:]]
        for rate in rates:
            self.assertGreater(rate, 2.9)
            self.assertLess(rate, 3.2)

    def test_band_o_beats_band_p_with_a_fraction_of_the_airtime(self):
        rows = {(r[0], r[1]): r for r in ts.best_per_tier()}
        band_p = rows[("B", "band P, 5 mW, dipoles")]
        band_o = rows[("B", "band O, 141 mW, dipoles")]
        self.assertGreater(band_o[2] - band_p[2], 6.0)
        self.assertLess(band_o[6], 0.09)
        self.assertGreater(band_p[6], 0.4)
        # Band O cannot carry tier A within its 9 % budget.
        self.assertNotIn(("A", "band O, 141 mW, dipoles"), rows)


if __name__ == "__main__":
    unittest.main()
