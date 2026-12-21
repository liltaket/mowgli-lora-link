import random
import unittest
from itertools import pairwise

from tools.lora_usb.airtime import LoRaPhy
from tools.lora_usb.duty_cycle import max_window_usage
from tools.lora_usb.rf_budget import LORA_SNR_LIMIT_DB

from .lora_per import (
    CALIBRATION_PAYLOAD_BYTES,
    PerTable,
    calibrated_per,
    packet_error_rate_awgn,
)
from .traffic import (
    DIETS,
    DutyCycleGovernor,
    build_schedule,
    epoch_packets,
    max_window_airtime,
)

O_PHY = LoRaPhy(5, 125_000)


class PacketErrorRate(unittest.TestCase):
    def test_monotonic_in_snr(self):
        for sf in range(5, 13):
            phy = LoRaPhy(sf, 125_000)
            pers = [calibrated_per(s / 4, phy, 100) for s in range(-120, 40)]
            for a, b in pairwise(pers):
                self.assertGreaterEqual(a + 1e-15, b)
            self.assertGreater(pers[0], 0.999)
            self.assertLess(pers[-1], 1e-6)

    def test_monotonic_in_spreading_factor(self):
        for snr in (-15.0, -10.0, -5.0, -2.0):
            pers = [
                calibrated_per(snr, LoRaPhy(sf, 125_000), 100) for sf in range(5, 13)
            ]
            for a, b in pairwise(pers):
                self.assertGreaterEqual(a + 1e-12, b)

    def test_calibrated_to_datasheet_limits(self):
        for sf, limit in LORA_SNR_LIMIT_DB.items():
            per = calibrated_per(limit, LoRaPhy(sf, 125_000), CALIBRATION_PAYLOAD_BYTES)
            self.assertAlmostEqual(per, 0.5, delta=1e-6)

    def test_longer_packets_fail_more(self):
        phy = LoRaPhy(7, 125_000)
        self.assertLess(calibrated_per(-7.5, phy, 30), calibrated_per(-7.5, phy, 218))

    def test_hamming_correction_helps(self):
        self.assertLess(
            packet_error_rate_awgn(-6.0, 7, 8, 200),
            packet_error_rate_awgn(-6.0, 7, 5, 200),
        )

    def test_table_matches_direct_evaluation(self):
        table = PerTable()
        phy = LoRaPhy(5, 250_000)
        for snr in (-4.0, -2.51, -1.0):
            self.assertAlmostEqual(
                table.per(snr, phy, 218), calibrated_per(snr, phy, 218), delta=2e-3
            )


class Diets(unittest.TestCase):
    def test_epoch_sizes_match_range_options(self):
        expected = {"D0": 605, "D1": 519, "D2": 432, "D3": 346, "D4": 288}
        for name, total in expected.items():
            self.assertEqual(sum(f.size for f in DIETS[name][0]), total)

    def test_frames_over_174_bytes_take_two_fragments(self):
        # D0: GPS 187 B and BeiDou 245 B need two fragments, Galileo 173 B one.
        packets = epoch_packets(0.0, O_PHY, DIETS["D0"][0], ())
        self.assertEqual([p.frame_index for p in packets], [0, 0, 1, 2, 2])
        for a, b in pairwise(packets):
            self.assertGreater(b.start, a.end)


class Governor(unittest.TestCase):
    def test_max_window_matches_reference(self):
        rng = random.Random(11)
        for _ in range(30):
            t, items = 0.0, []
            for _ in range(rng.randint(1, 40)):
                t += rng.uniform(0.0, 50.0)
                d = rng.uniform(0.01, 4.0)
                items.append((t, d))
                t += d
            self.assertAlmostEqual(
                max_window_airtime(items, 100.0), max_window_usage(items, 100.0), 9
            )

    def test_never_exceeds_ten_percent_under_adversarial_load(self):
        rng = random.Random(5)
        gov = DutyCycleGovernor(0.10)
        sent = []
        t = 0.0
        while t < 4 * 3600:
            # Bursty offers: big epochs, irregular gaps, sometimes back to back.
            count = rng.choice((1, 3, 6, 12))
            group, cursor = [], t
            for _ in range(count):
                d = rng.uniform(0.02, 0.4)
                group.append((cursor, d))
                cursor += d + 0.013
            if gov.offer(group):
                sent += group
            t = cursor + rng.choice((0.0, 0.05, 0.5, 2.0, 30.0))
        worst = max_window_airtime(sent, 3600.0)
        self.assertLessEqual(worst, 360.0 + 1e-6)
        self.assertGreater(worst, 300.0)  # the load really pushed the limit
        self.assertGreater(gov.refused, 0)

    def test_schedule_skips_whole_epochs_when_over_budget(self):
        # D0 every 2 s at SF5/BW125 needs ~24 % airtime: most epochs are skipped.
        gov = DutyCycleGovernor(0.09)
        epochs = build_schedule(O_PHY, "D0", 2.0, 10.0, 0.0, 7200.0, gov, 3600.0)
        sent = [(p.start, p.duration) for e in epochs if e.sent for p in e.packets]
        self.assertLessEqual(max_window_airtime(sent, 3600.0), 0.09 * 3600 + 1e-6)
        skipped = [e for e in epochs if not e.sent]
        self.assertGreater(len(skipped), len(epochs) / 2)

    def test_schedule_within_budget_skips_nothing(self):
        gov = DutyCycleGovernor(0.09)
        epochs = build_schedule(O_PHY, "D2", 5.0, 10.0, 0.0, 7200.0, gov, 3600.0)
        self.assertTrue(all(e.sent for e in epochs))


if __name__ == "__main__":
    unittest.main()
