import contextlib
import io
import json
import math
import random
import re
import struct
import tempfile
import unittest
from pathlib import Path

from .airtime import (
    FIRMWARE_PHY,
    FIRMWARE_PHY_2G4,
    FIRMWARE_PHY_BAND_O,
    FIRMWARE_PHY_RANGE,
    LEGACY_BENCH_PHY,
    LEGACY_BW250_PHY,
    LoRaPhy,
    application_airtime_s,
    rtcm_fragment_sizes,
)
from .application import (
    RTCM_FRAGMENT_DATA_SIZE,
    SYNTHETIC_RTCM_SIZES,
    encode,
    fragment,
    synthetic_rtcm,
)
from .duty_cycle import AirtimeBudget, max_window_usage
from .mixed_bench import lora_airtime_s
from .rf_budget import (
    BAND_2G4_DEFAULT_CONNECTOR_DBM,
    BAND_O_DEFAULT_CONDUCTED_DBM,
    BAND_O_PHY,
    BAND_P_PHY,
    BAND_P_SF6_PHY,
    BANDS_SE,
    DEFAULT_PLAN,
    DIPOLE_GAIN_DBI,
    HOST_OVERHEAD_S,
    PLANS,
    RTCM_SCENARIOS,
    TRANSACTION_CEILING,
    Emission,
    RtcmMessage,
    afa_channels,
    assess,
    bands_for,
    cca_threshold_dbm,
    erp_dbm,
    load_recording,
    main,
    max_conducted_dbm,
    max_path_loss_db,
    msm_frame_bytes,
    mw_to_dbm,
    polite_access_plan,
    range_table,
    recording_messages,
    rtcm_bytes_per_second,
    rtcm_traffic,
    sensitivity_dbm,
    sx1280_sensitivity_dbm,
    telemetry_traffic,
)

FIRMWARE = Path(__file__).resolve().parents[2] / "firmware/lora_radio/src/main.cpp"


class AirtimeTests(unittest.TestCase):
    def test_matches_published_lorawan_reference_values(self):
        # 23-byte PHY payload, CR4/5, 8-symbol preamble, explicit header, CRC.
        sf7 = LoRaPhy(7, 125_000, preamble_symbols=8)
        sf12 = LoRaPhy(12, 125_000, preamble_symbols=8)
        self.assertAlmostEqual(sf7.time_on_air_s(23) * 1000, 61.696, places=3)
        self.assertTrue(sf12.ldro)
        self.assertAlmostEqual(sf12.time_on_air_s(23) * 1000, 1482.752, places=3)

    def test_legacy_estimator_was_the_bw250_formula(self):
        for size in range(1, 201):
            legacy = 0.000128 * (26.25 + 5 * math.ceil((8 * (size + 18) + 16) / 20))
            self.assertAlmostEqual(
                application_airtime_s(size, LEGACY_BW250_PHY), legacy
            )

    def test_mixed_bench_uses_the_compiled_firmware_phy(self):
        source = FIRMWARE.read_text()
        self.assertIn(
            "constexpr uint32_t FREQ_HZ = 869850000UL, BW_HZ = 250000UL;", source
        )
        self.assertEqual(250_000, FIRMWARE_PHY.bandwidth_hz)
        self.assertEqual(250_000, FIRMWARE_PHY_RANGE.bandwidth_hz)
        self.assertIn("constexpr uint8_t CR = 5;", source)
        self.assertIn("constexpr uint16_t PREAMBLE_SYMBOLS = 12;", source)
        # Profile 2 is SF5 and profile 3 is SF6 in the firmware profile table.
        self.assertRegex(
            source, r"MOWGLI_LORA_PROFILE_ID == 2\n[^\n]*\nconstexpr uint8_t SF = 5;"
        )
        self.assertRegex(
            source, r"MOWGLI_LORA_PROFILE_ID == 3\n[^\n]*\nconstexpr uint8_t SF = 6;"
        )
        self.assertEqual(5, FIRMWARE_PHY.spreading_factor)
        self.assertEqual(6, FIRMWARE_PHY_RANGE.spreading_factor)
        self.assertEqual(lora_airtime_s(200), application_airtime_s(200, FIRMWARE_PHY))
        # The retired BW500 profile halves the symbol time exactly.
        self.assertAlmostEqual(
            application_airtime_s(200, LEGACY_BENCH_PHY) * 2,
            application_airtime_s(200, FIRMWARE_PHY),
        )

    def test_longest_packet_stays_well_inside_the_tx_watchdog(self):
        source = FIRMWARE.read_text()
        watchdog_s = int(re.search(r"TX_WATCHDOG_MS = (\d+);", source).group(1)) / 1000
        for phy in (FIRMWARE_PHY, FIRMWARE_PHY_RANGE, FIRMWARE_PHY_BAND_O):
            self.assertLess(phy.time_on_air_s(218), watchdog_s / 10)

    def test_fragment_sizes_match_the_real_fragmenter(self):
        for length in (18, 25, 173, 174, 175, 348, 446, 586, 1029):
            raw = synthetic_rtcm(1077, length, 1)
            expected = [len(encode(frame)) + 18 for frame in fragment(raw, 1, 1)]
            self.assertEqual(rtcm_fragment_sizes(length), expected)
        self.assertEqual(rtcm_fragment_sizes(RTCM_FRAGMENT_DATA_SIZE), [218])


class RtcmModelTests(unittest.TestCase):
    def test_msm_sizes_reproduce_the_synthetic_fixtures(self):
        self.assertEqual(msm_frame_bytes(7, 12, 3), SYNTHETIC_RTCM_SIZES[1077])
        self.assertEqual(msm_frame_bytes(7, 8, 2), SYNTHETIC_RTCM_SIZES[1087])
        self.assertEqual(msm_frame_bytes(7, 16, 3), SYNTHETIC_RTCM_SIZES[1127])
        self.assertLess(msm_frame_bytes(4, 12, 3), msm_frame_bytes(7, 12, 3))
        with self.assertRaises(ValueError):
            msm_frame_bytes(7, 22, 3)

    def test_live_model_matches_the_measured_rate(self):
        live = next(s for s in RTCM_SCENARIOS if s.key == "live")
        self.assertEqual(len({m.message_type for m in live.messages}), 14)
        self.assertAlmostEqual(rtcm_bytes_per_second(live.messages), 2139, delta=25)

    def test_synthetic_profile_reproduces_documented_airtime(self):
        messages = [RtcmMessage(t, n) for t, n in SYNTHETIC_RTCM_SIZES.items()]
        messages = [m for m in messages if m.message_type not in (1005, 1230)]
        messages += [RtcmMessage(1005, 25, 10.0), RtcmMessage(1230, 18, 10.0)]
        traffic = rtcm_traffic(messages).merged(telemetry_traffic(2.0))
        # docs: about 33 % at the retired BW500 and about 66 % at BW250.
        self.assertAlmostEqual(
            traffic.airtime_fraction(LEGACY_BENCH_PHY), 0.33, delta=0.01
        )
        self.assertAlmostEqual(
            traffic.airtime_fraction(LEGACY_BW250_PHY), 0.66, delta=0.01
        )


class RegulatoryArithmeticTests(unittest.TestCase):
    def plan(self, key):
        return next(plan for plan in PLANS if plan.key == key)

    def test_erp_reference_and_limits(self):
        self.assertEqual(erp_dbm(10, 2.15), 10)
        self.assertAlmostEqual(max_conducted_dbm(BANDS_SE[2], 2.15), 13.98, places=2)
        band_p = next(band for band in BANDS_SE if band.key == "P")
        self.assertAlmostEqual(max_conducted_dbm(band_p, 2.15), 6.99, places=2)
        self.assertAlmostEqual(cca_threshold_dbm(200_000, 10), -79.0, places=1)

    def test_current_profile_fits_only_band_m(self):
        self.assertEqual(
            [b.key for b in bands_for(self.plan("current").emission)], ["M"]
        )

    def test_500khz_never_fits_the_869_mhz_bands(self):
        for center in (869.525e6, 869.85e6):
            self.assertEqual(bands_for(Emission(center, LEGACY_BENCH_PHY, 0)), [])

    def test_firmware_profiles_fit_band_p_at_default_power(self):
        for key, margin_db in (("p-bw250", 2.9), ("p-sf6-bw250", 2.9)):
            plan = self.plan(key)
            self.assertIn("P", [b.key for b in bands_for(plan.emission)])
            self.assertLessEqual(plan.emission.erp_mw, 5.0)
            # +4 dBm into a 2.15 dBi antenna is about 3 dB below 5 mW e.r.p.
            self.assertAlmostEqual(6.99 - plan.emission.erp_dbm, margin_db, delta=0.1)

    def test_band_o_firmware_profile_fits_band_o_at_default_power(self):
        plan = self.plan("o-bw125")
        self.assertEqual(BAND_O_PHY, plan.emission.phy)
        self.assertEqual(FIRMWARE_PHY_BAND_O, BAND_O_PHY)
        self.assertEqual((5, 125_000), (BAND_O_PHY.spreading_factor, 125_000))
        self.assertEqual(["O"], [b.key for b in bands_for(plan.emission)])
        # +22 dBm into a 2.15 dBi antenna: about 158 mW, 5 dB below 500 mW.
        self.assertEqual(22, BAND_O_DEFAULT_CONDUCTED_DBM)
        self.assertAlmostEqual(plan.emission.erp_mw, 158.5, delta=0.1)
        self.assertAlmostEqual(26.99 - plan.emission.erp_dbm, 4.99, delta=0.01)
        band_o = next(band for band in BANDS_SE if band.key == "O")
        self.assertAlmostEqual(max_conducted_dbm(band_o, 2.15), 26.99, places=2)
        # BW250 does not fit band O at the same centre frequency.
        wide = Emission(869.525e6, LoRaPhy(5, 250_000), 22)
        self.assertNotIn("O", [b.key for b in bands_for(wide)])

    def test_band_o_plan_matches_the_firmware_profile(self):
        source = FIRMWARE.read_text()
        self.assertRegex(
            source,
            r"MOWGLI_LORA_PROFILE_ID == 4\n[^\n]*\nconstexpr uint8_t SF = 5;\n"
            r"constexpr uint32_t FREQ_HZ = 869525000UL, BW_HZ = 125000UL;",
        )
        band_o = source[source.index("#ifdef MOWGLI_LORA_BAND_O") :]
        band_o = band_o[: band_o.index("#else")]
        self.assertIn("ERP_LIMIT_CDBM = 2699;", band_o)
        self.assertIn("DUTY_CYCLE_PERMILLE = 100;", band_o)
        self.assertIn(
            f"#define MOWGLI_LORA_DEFAULT_TX_POWER_DBM {BAND_O_DEFAULT_CONDUCTED_DBM}",
            band_o,
        )
        plan = self.plan("o-bw125")
        self.assertEqual(869_525_000, plan.emission.center_hz)
        self.assertEqual(BAND_O_DEFAULT_CONDUCTED_DBM, plan.emission.conducted_dbm)

    def test_2g4_plan_matches_the_firmware_profile(self):
        source = FIRMWARE.read_text()
        self.assertRegex(
            source,
            r"MOWGLI_LORA_PROFILE_ID == 5\n(//[^\n]*\n)+constexpr uint8_t SF = 9;\n"
            r"constexpr uint32_t FREQ_HZ = 2482300000UL, BW_HZ = 812500UL;",
        )
        block = source[source.index("#elif defined(MOWGLI_LORA_BAND_2G4)") :]
        block = block[: block.index("#else")]
        self.assertIn("DUTY_CYCLE_PERMILLE = 0;", block)
        self.assertIn(
            f"#define MOWGLI_LORA_DEFAULT_TX_POWER_DBM {BAND_2G4_DEFAULT_CONNECTOR_DBM}",
            block,
        )
        limit_dbm = int(re.search(r"ERP_LIMIT_CDBM = (\d+);", block)[1]) / 100
        self.assertAlmostEqual(limit_dbm + DIPOLE_GAIN_DBI, mw_to_dbm(25), delta=0.01)
        self.assertLess(limit_dbm + DIPOLE_GAIN_DBI, mw_to_dbm(25))
        emission = self.plan("g-sf9-bw812").emission
        self.assertEqual(2_482_300_000, emission.center_hz)
        self.assertEqual(FIRMWARE_PHY_2G4, emission.phy)
        self.assertEqual(["2G4"], [b.key for b in bands_for(emission)])

    def test_2g4_lane_carries_the_thinned_corrections_every_second(self):
        plan = self.plan("g-sf9-bw812")
        thinned = next(s for s in RTCM_SCENARIOS if s.key == "msm4-2c-2f")
        report = assess(plan, rtcm_traffic(thinned.messages), telemetry_traffic(0.5))
        self.assertTrue(report["lawful"])
        self.assertTrue(report["capacity_ok"])
        self.assertIsNone(report["base"]["bands"][0]["duty_limit"])
        self.assertAlmostEqual(0.352, report["base"]["airtime_fraction"], places=2)
        # Lawful but impossible: the full set needs more than the channel has.
        full = next(s for s in RTCM_SCENARIOS if s.key == "msm4-4c")
        report = assess(plan, rtcm_traffic(full.messages), telemetry_traffic(0.5))
        self.assertTrue(report["lawful"])
        self.assertFalse(report["capacity_ok"])

    def test_sx1280_sensitivity_follows_the_datasheet_table(self):
        # Table 6-1 low power mode, less 2 dB for high sensitivity mode.
        self.assertEqual(-119, sx1280_sensitivity_dbm(FIRMWARE_PHY_2G4))
        self.assertEqual(-132, sx1280_sensitivity_dbm(LoRaPhy(12, 203_125)))
        with self.assertRaises(ValueError):
            sx1280_sensitivity_dbm(LoRaPhy(9, 250_000))

    def test_band_o_lane_needs_the_rtcm_diet(self):
        plan = self.plan("o-bw125")
        light = next(s for s in RTCM_SCENARIOS if s.key == "msm4-3c-2f-5s")
        report = assess(plan, rtcm_traffic(light.messages), telemetry_traffic(0.2))
        self.assertTrue(report["base"]["bands"][0]["duty_ok"])
        # Within the 10 % band limit but above the modem's default 9 % budget:
        # the governor would refuse part of this stream.
        self.assertGreater(report["base"]["airtime_fraction"], 0.09)
        self.assertLess(report["base"]["airtime_fraction"], 0.10)
        heavy = next(s for s in RTCM_SCENARIOS if s.key == "msm4-4c")
        report = assess(plan, rtcm_traffic(heavy.messages), telemetry_traffic(0.2))
        self.assertFalse(report["base"]["bands"][0]["duty_ok"])

    def test_current_live_traffic_exceeds_band_m(self):
        live = next(s for s in RTCM_SCENARIOS if s.key == "live")
        report = assess(
            self.plan("current"), rtcm_traffic(live.messages), telemetry_traffic(2)
        )
        self.assertFalse(report["lawful"])
        self.assertGreater(report["base"]["bands"][0]["duty_overrun_factor"], 40)
        self.assertFalse(report["robot"]["bands"][0]["duty_ok"])

    def test_lab_17dbm_build_exceeds_25mw_with_a_dipole(self):
        report = assess(
            self.plan("current-lab17"), telemetry_traffic(0.001), telemetry_traffic(0)
        )
        self.assertFalse(report["base"]["bands"][0]["erp_ok"])

    def test_band_p_candidate_with_reduced_rtcm(self):
        mix = next(s for s in RTCM_SCENARIOS if s.key == "msm4-4c")
        report = assess(
            self.plan("p-bw250"), rtcm_traffic(mix.messages), telemetry_traffic(2)
        )
        self.assertTrue(report["lawful"])
        self.assertTrue(report["capacity_ok"])
        self.assertIn("P", [row["band"] for row in report["base"]["bands"]])

    def test_recording_uses_exact_frame_sizes_and_span(self):
        frames = [synthetic_rtcm(1077, 446, 1), synthetic_rtcm(1005, 25, 2)] * 3
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "base.mlr"
            with path.open("wb") as sink:
                sink.write(b"MLR1")
                for index, raw in enumerate(frames):
                    sink.write(struct.pack(">QH", index * 500_000_000, len(raw)) + raw)
            messages, duration = recording_messages(path)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    main(["--rtcm-recording", str(path), "--plan", "current"]), 0
                )
        self.assertEqual(duration, 2.5)
        self.assertAlmostEqual(rtcm_bytes_per_second(messages), 3 * (446 + 25) / 2.5)
        self.assertIn("RTCM source rate 565 B/s", output.getvalue())

    def test_cli_report(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["--plan", "current"]), 0)
        self.assertIn("NOT OK", output.getvalue())


class PoliteAccessAndRangeTests(unittest.TestCase):
    def scenario(self, key):
        return rtcm_traffic(next(s for s in RTCM_SCENARIOS if s.key == key).messages)

    def test_channels_never_share_a_200khz_portion(self):
        widths = (500e3, 250e3, 125e3)
        counts = {b.key: [afa_channels(b, bw) for bw in widths] for b in BANDS_SE[:3]}
        self.assertEqual(counts["K"], [3, 5, 10])
        self.assertEqual(counts["L"], [5, 7, 15])
        self.assertEqual(counts["M"], [1, 1, 3])

    def test_msm4_fits_multichannel_lbt_but_live_does_not(self):
        reduced = polite_access_plan(LoRaPhy(5, 500_000), self.scenario("msm4-4c"))
        self.assertTrue(reduced["fits_conservative"])
        self.assertEqual(
            (reduced["channels_needed"], reduced["channels_available"]), (7, 9)
        )
        live = polite_access_plan(LoRaPhy(5, 500_000), self.scenario("live"))
        self.assertFalse(live["fits_conservative"])
        self.assertTrue(live["single_transmission_ok"])
        self.assertAlmostEqual(reduced["cca_threshold_dbm"], -75.0)

    def test_band_p_link_budget_equals_today(self):
        self.assertAlmostEqual(sensitivity_dbm(LoRaPhy(7, 125_000)), -124.0, delta=0.1)
        today = max_path_loss_db(10.0, LoRaPhy(5, 500_000))
        band_p = max_path_loss_db(mw_to_dbm(5), LoRaPhy(5, 250_000))
        self.assertAlmostEqual(today, band_p, delta=0.05)
        rows = {row["case"]: row for row in range_table(1.5, 0.3)}
        self.assertLess(
            rows["band P, 5 mW, SF5/BW250"]["range_m"]["25.0"],
            rows["LBT+AFA K/L/M, 25 mW, SF5/BW500"]["range_m"]["25.0"],
        )

    def test_cli_polite_access_and_range(self):
        for argv, text in (
            (["--polite-access", "--scenario", "msm4-4c"], "7 channels of  9"),
            (["--range"], "band P, 5 mW"),
        ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(argv), 0)
            self.assertIn(text, output.getvalue())


def write_recording(path, per_second_types, seconds, sizes=None):
    sizes = sizes or {}
    with path.open("wb") as sink:
        sink.write(b"MLR1")
        for second in range(seconds):
            for index, typ in enumerate(per_second_types(second)):
                raw = synthetic_rtcm(typ, sizes.get(typ, 100), second)
                stamp = second * 1_000_000_000 + index * 1_000_000
                sink.write(struct.pack(">QH", stamp, len(raw)) + raw)


LIVE_TYPES = (1077, 1087, 1097, 1127, 1107, 1117, 1019, 1020, 1042, 1005, 1230)
LIVE_SIZES = {1077: 446, 1087: 226, 1097: 446, 1127: 586, 1107: 120, 1117: 80}


class BandPDefaultAndTransactionTests(unittest.TestCase):
    def test_band_p_firmware_profiles_are_the_default_plans(self):
        self.assertEqual(DEFAULT_PLAN, PLANS[0].key)
        self.assertEqual(BAND_P_PHY, PLANS[0].emission.phy)
        self.assertEqual(
            (5, 250_000), (BAND_P_PHY.spreading_factor, BAND_P_PHY.bandwidth_hz)
        )
        sf6 = next(p for p in PLANS if p.key == "p-sf6-bw250")
        self.assertEqual(BAND_P_SF6_PHY, sf6.emission.phy)
        self.assertEqual(6, sf6.emission.phy.spreading_factor)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, main([]))
        text = output.getvalue()
        self.assertIn("[p-bw250]", text)
        self.assertNotIn("[current]", text)
        self.assertIn("transactions", text)

    def test_all_plans_flag_lists_every_plan(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["--all-plans"])
        for plan in PLANS:
            self.assertIn(f"[{plan.key}]", output.getvalue())

    def test_documented_full_packet_airtime_and_overhead(self):
        self.assertAlmostEqual(BAND_P_PHY.time_on_air_s(218) * 1000, 59.7, delta=0.1)
        # 72.7 ms transaction p95 minus the airtime of a full packet.
        self.assertAlmostEqual(HOST_OVERHEAD_S * 1000, 72.7 - 59.7, delta=0.05)

    def test_transaction_utilisation_exceeds_airtime_and_is_flagged(self):
        live = next(s for s in RTCM_SCENARIOS if s.key == "live")
        plan = next(p for p in PLANS if p.key == "p-bw250")
        report = assess(plan, rtcm_traffic(live.messages), telemetry_traffic(2))
        base = report["base"]
        self.assertGreater(base["transaction_fraction"], base["airtime_fraction"])
        self.assertFalse(base["transaction_ok"])
        self.assertFalse(report["transaction_ok"])
        diet = next(s for s in RTCM_SCENARIOS if s.key == "msm4-4c")
        report = assess(plan, rtcm_traffic(diet.messages), telemetry_traffic(2))
        self.assertLess(report["base"]["transaction_fraction"], TRANSACTION_CEILING)
        self.assertTrue(report["transaction_ok"])
        zero = assess(plan, rtcm_traffic(diet.messages), telemetry_traffic(2), 0.0)
        self.assertAlmostEqual(
            zero["base"]["transaction_fraction"], zero["base"]["airtime_fraction"], 4
        )

    def test_transaction_arithmetic_for_one_full_packet_per_second(self):
        traffic = rtcm_traffic([RtcmMessage(0, 174 - 0)])
        self.assertEqual([218], list(traffic.packets))
        self.assertAlmostEqual(
            traffic.transaction_fraction(BAND_P_PHY), 0.0597 + 0.013, delta=0.0002
        )


class FilteredRecordingTests(unittest.TestCase):
    def test_msm4_filter_cuts_a_live_style_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "live.mlr"
            # MSM7 only (the receiver emits no MSM4): fallback after 5 s.
            write_recording(path, lambda s: LIVE_TYPES, 40, LIVE_SIZES)
            plain, duration, summary = load_recording(path)
            self.assertIsNone(summary["filter"])
            from host.mowgli_lora.rtcm_filter import FilterConfig

            kept, kept_duration, summary = load_recording(path, FilterConfig("msm4"))
            self.assertEqual(duration, kept_duration)
            self.assertLess(len(kept), len(plain))
            self.assertEqual(
                ["BeiDou", "GLONASS", "GPS", "Galileo"],
                sorted(summary["msm7_fallback_constellations"]),
            )
            self.assertNotIn(1019, summary["forwarded_by_type"])
            self.assertEqual(40, summary["dropped_by_type"][1019])
            self.assertNotIn(1107, summary["forwarded_by_type"])
            # 1005/1230 limited to every 2 s over 40 s of data.
            self.assertEqual(20, summary["forwarded_by_type"][1005])
            self.assertLess(rtcm_bytes_per_second(kept), rtcm_bytes_per_second(plain))
            self.assertEqual(
                {1077: 35, 1087: 35, 1097: 35, 1127: 35},
                {
                    t: n
                    for t, n in summary["forwarded_by_type"].items()
                    if 1077 <= t <= 1127
                },
            )

    def test_msm4_recording_with_msm7_extras_keeps_only_msm4(self):
        types = (1074, 1084, 1094, 1124, 1077, 1087, 1019, 1005)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mixed.mlr"
            write_recording(path, lambda s: types, 30, {1074: 150, 1084: 90})
            from host.mowgli_lora.rtcm_filter import FilterConfig

            _, _, summary = load_recording(path, FilterConfig("msm4"))
            self.assertEqual([], summary["msm7_fallback_constellations"])
            self.assertEqual(30, summary["forwarded_by_type"][1074])
            self.assertNotIn(1077, summary["forwarded_by_type"])

    def test_cli_filter_reports_before_and_after(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "live.mlr"
            write_recording(path, lambda s: LIVE_TYPES, 40, LIVE_SIZES)
            outputs = {}
            for name in ("none", "msm4"):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(
                        0,
                        main(
                            ["--rtcm-recording", str(path), "--filter", name, "--json"]
                        ),
                    )
                outputs[name] = json.loads(output.getvalue())
            self.assertLess(
                outputs["msm4"][0]["base"]["airtime_fraction"],
                outputs["none"][0]["base"]["airtime_fraction"],
            )
            text = io.StringIO()
            with contextlib.redirect_stdout(text):
                main(["--rtcm-recording", str(path), "--filter", "msm4"])
            self.assertIn("filter msm4: recording", text.getvalue())
            self.assertIn("MSM7 fallback active", text.getvalue())

    def test_filter_requires_a_recording(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, main(["--filter", "msm4"]))

    def test_filter_config_sizes_the_thinned_and_rewritten_frames(self):
        from host.tests.rtcm_builders import epoch_field, observation_frame

        cells = [
            (satellite, signal) for satellite in range(1, 11) for signal in (2, 10)
        ]
        types = (1074, 1124)
        with tempfile.TemporaryDirectory() as directory:
            recording = Path(directory) / "base.mlr"
            with recording.open("wb") as output:
                output.write(b"MLR1")
                for second in range(20):
                    for index, message_type in enumerate(types):
                        raw = observation_frame(
                            message_type,
                            cells,
                            epoch_raw=epoch_field(message_type, second * 1000),
                            multiple_message=int(index == 0),
                        )
                        stamp = second * 1_000_000_000 + index
                        output.write(struct.pack(">QH", stamp, len(raw)) + raw)
            config = Path(directory) / "base.yaml"
            config.write_text(
                "role: base\nmodem: {device: /dev/serial/by-id/usb-test}\n"
                "rtcm:\n  input: {type: stdin}\n"
                "  filter: {preset: msm4, epoch_interval_s: 2, max_satellites: 4}\n"
            )
            from host.mowgli_lora.config import load

            kept, _, summary = load_recording(recording, load(config).rtcm_filter)
            self.assertEqual({1074: 10, 1124: 10}, summary["forwarded_by_type"])
            # 4 of 10 satellites, 8 of 20 cells: header, mask, data and CRC.
            size = 3 + (169 + 8 + 4 * 18 + 8 * 48 + 7) // 8 + 3
            self.assertEqual({size}, {message.frame_bytes for message in kept})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                arguments = ["--rtcm-recording", str(recording), "--json"]
                self.assertEqual(0, main([*arguments, "--filter-config", str(config)]))
            self.assertTrue(json.loads(output.getvalue()))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(2, main(["--filter-config", str(config)]))
                for extra in (
                    ["--filter-config", str(config), "--filter", "msm4"],
                    ["--filter-config", str(config), "--no-msm7-fallback"],
                    ["--filter-config", str(Path(directory) / "missing.yaml")],
                ):
                    self.assertEqual(2, main([*arguments, *extra]), extra)


class RangeOptionTests(unittest.TestCase):
    def test_receive_gain_adds_range_and_transmit_gain_does_not(self):
        base = range_table(1.5, 0.3)
        better_rx = range_table(1.5, 0.3, rx_gain_dbi=5.15)
        for low, high in zip(base, better_rx, strict=True):
            self.assertAlmostEqual(
                high["max_path_loss_db"] - low["max_path_loss_db"], 3.0, delta=0.06
            )
            self.assertGreater(high["range_m"]["25.0"], low["range_m"]["25.0"])
        # e.r.p. is fixed by the band; antenna gain only moves conducted power.
        band_p = next(b for b in BANDS_SE if b.key == "P")
        self.assertAlmostEqual(
            erp_dbm(max_conducted_dbm(band_p, 5.15, 1.0), 5.15, 1.0), 6.99, places=2
        )

    def test_sf6_range_row_exists_and_cli_options(self):
        rows = {r["case"]: r for r in range_table(1.5, 0.3)}
        self.assertGreater(
            rows["band P, 5 mW, SF6/BW250"]["max_path_loss_db"],
            rows["band P, 5 mW, SF5/BW250"]["max_path_loss_db"],
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["--range", "--rx-gain-dbi", "5", "--margin-db", "15", "--json"])
        self.assertIn("15.0", json.loads(output.getvalue())[0]["range_m"])


class AirtimeBudgetTests(unittest.TestCase):
    def run_traffic(self, budget, start, stop, rng, sent):
        t = start
        while t < stop:
            duration = rng.choice((0.01, 0.03, 0.2))
            if budget.try_transmit(t, duration):
                sent.append((t, duration))
            t += rng.expovariate(4.0) + duration

    def test_never_exceeds_any_window_across_restarts(self):
        for prior in ("full", "snapshot"):
            for seed in range(6):
                with self.subTest(prior=prior, seed=seed):
                    rng = random.Random(seed)
                    sent: list[tuple[float, float]] = []
                    window, limit = 600.0, 6.0
                    first = AirtimeBudget(limit, window, 15.0, now=0.0, prior="none")
                    self.run_traffic(first, 0.0, 900.0, rng, sent)
                    snapshot = first.snapshot(900.0)
                    reboot = 900.0 + rng.choice((0.0, 3.0, 40.0))
                    second = AirtimeBudget(
                        limit, window, 15.0, now=reboot, prior=prior, snapshot=snapshot
                    )
                    self.run_traffic(second, reboot, reboot + 1500.0, rng, sent)
                    self.assertLessEqual(max_window_usage(sent, window), limit + 1e-9)
                    self.assertGreater(len(sent), 100)

    def test_full_prior_blocks_until_the_window_has_passed(self):
        budget = AirtimeBudget(36.0, now=0.0)
        self.assertFalse(budget.try_transmit(1.0, 0.03))
        self.assertTrue(budget.try_transmit(3600.0 + 60.0 + 4.0, 0.03))

    def test_rejects_invalid_configuration(self):
        with self.assertRaises(ValueError):
            AirtimeBudget(0.0)
        with self.assertRaises(ValueError):
            AirtimeBudget(1.0, prior="snapshot")


if __name__ == "__main__":
    unittest.main()
