import unittest

from host.mowgli_lora.robot_control import msm_multiple_message_bit
from host.mowgli_lora.uplink_sim import msm_epoch, simulate


class UplinkSimulationTest(unittest.TestCase):
    def test_only_the_last_msm_frame_clears_the_multiple_message_bit(self):
        for profile in ("msm4-4c", "msm7-4c"):
            frames = msm_epoch(3, profile=profile)
            bits = [msm_multiple_message_bit(raw) for raw in frames]
            self.assertEqual([1, 1, 1, 0], bits, profile)
            with_static = msm_epoch(10, profile=profile, static_first=True)
            static_bits = [msm_multiple_message_bit(raw) for raw in with_static]
            self.assertEqual(
                [1, 1, 1, 0], [bit for bit in static_bits if bit is not None]
            )
            self.assertIsNone(static_bits[0])

    def test_deterministic_and_window_reduces_missed_fragments(self):
        first = simulate(epochs=300, seed=4, window=False)
        self.assertEqual(first, simulate(epochs=300, seed=4, window=False))
        windowed = simulate(epochs=300, seed=4, window=True)
        self.assertAlmostEqual(0.359, first["base_airtime_fraction"], places=2)
        self.assertEqual(first["base_fragments"], windowed["base_fragments"])
        self.assertEqual(first["robot_packets"], windowed["robot_packets"])
        self.assertLess(
            windowed["base_fragments_missed"] * 3, first["base_fragments_missed"]
        )
        self.assertLess(windowed["robot_wait_ms_max"], 1000)


if __name__ == "__main__":
    unittest.main()
