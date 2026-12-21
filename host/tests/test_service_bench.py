import unittest

from host.mowgli_lora.service_bench import _error_counts
from tools.lora_usb.protocol import ProtocolError, check_bench_profile


class ServiceBenchTest(unittest.TestCase):
    def test_acceptance_errors_include_uncertain_timeout_and_all_stale_drops(self):
        errors = _error_counts(
            {
                "rtcm_fragments_tx_uncertain": 1,
                "rtcm_fragments_dropped_stale": 2,
                "rtcm_frames_dropped_stale": 3,
                "usb_response_timeouts": 1,
            },
            {},
        )

        self.assertEqual(1, errors["base_tx_uncertain"])
        self.assertEqual(5, errors["base_stale"])
        self.assertEqual(1, errors["base_response_timeouts"])

    def test_bench_profile_guard_refuses_legacy_profile_without_override(self):
        self.assertIn("P_SF5_BW250", check_bench_profile("base", 2))
        self.assertIn("P_SF6_BW250", check_bench_profile("base", 3))
        with self.assertRaisesRegex(ProtocolError, "--allow-legacy-profile"):
            check_bench_profile("base", 1)
        self.assertIn("legacy override", check_bench_profile("base", 1, True))
        for allow in (False, True):
            with self.assertRaisesRegex(ProtocolError, "unknown radio profile"):
                check_bench_profile("robot", 9, allow)


if __name__ == "__main__":
    unittest.main()
