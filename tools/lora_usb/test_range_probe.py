import csv
import io
import json
import struct
import tempfile
import unittest
from pathlib import Path

from . import profiles
from .protocol import RADIO_RX, Frame
from .range_probe import (
    CSV_FIELDS,
    LEGACY_MAX_DURATION_S,
    NmeaLines,
    Probe,
    ProbeError,
    ProbeStats,
    RxRecord,
    TrackPoint,
    check_legacy_airtime,
    check_transmit_allowed,
    csv_rows,
    decode_probe,
    distance_bins,
    encode_probe,
    haversine_m,
    main,
    nmea_checksum_ok,
    parse_nmea,
    percentile,
    plan_tx,
    run_probe,
)


def nmea(body: str) -> str:
    value = 0
    for char in body:
        value ^= ord(char)
    return f"${body}*{value:02X}"


GGA = nmea("GPGGA,123519,5916.000,N,01803.000,E,4,12,0.8,25.0,M,0.0,M,,")
RMC = nmea("GPRMC,123519,A,5916.000,N,01803.000,E,0.5,0.0,010125,,,A")


def rx_event(sequence, rssi=-90.0, snr=5.0, run_id=9, planned=0, size=200):
    probe = encode_probe(run_id, sequence, planned, 500, size)
    payload = struct.pack(">IIhhI", 1, sequence, round(rssi * 100), round(snr * 100), 0)
    return Frame(RADIO_RX, 1, 0, payload + probe)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeModem:
    """Stands in for ModemClient; never opens a serial port."""

    def __init__(self, clock, deliver=None, script=None):
        self.clock = clock
        self.sent = []
        self.deliver = deliver
        self.script = script or {}
        self.pending = []
        self.closed = False
        self.info = struct.pack(">6sIIHBBI", b"\1" * 6, 1, 7, 200, 1, 2, 0)

    def send(self, payload):
        self.sent.append((self.clock(), payload))
        if self.deliver:
            self.deliver(payload)
        return None, 0.06

    def events(self):
        events, self.pending = self.pending, []
        return events

    def close(self):
        self.closed = True


class ProbePayloadTests(unittest.TestCase):
    def test_round_trip_and_size(self):
        for size in (20, 64, 200):
            raw = encode_probe(77, 5, 100, 500, size)
            self.assertEqual(size, len(raw))
            self.assertEqual(Probe(77, 5, 100, 500, size), decode_probe(raw))

    def test_rejects_corruption_and_foreign_payloads(self):
        raw = bytearray(encode_probe(1, 1, 10, 500, 100))
        raw[40] ^= 1
        self.assertIsNone(decode_probe(bytes(raw)))
        self.assertIsNone(decode_probe(b"MA" + bytes(40)))
        self.assertIsNone(decode_probe(b""))
        with self.assertRaises(ProbeError):
            encode_probe(1, 1, 10, 500, 10)
        with self.assertRaises(ProbeError):
            encode_probe(1, 1, 10, 500, 201)

    def test_default_size_is_a_full_rtcm_fragment_on_air(self):
        phy = profiles.PROFILE_PHY[2]
        # 200 application bytes + 18 radio bytes = 218 bytes, 59.7 ms.
        plan = plan_tx(2, 60, 2.0, 200)
        self.assertAlmostEqual(plan["airtime_ms"], phy.time_on_air_s(218) * 1000)
        self.assertAlmostEqual(plan["airtime_ms"], 59.7, delta=0.1)
        self.assertEqual(120, plan["planned"])


class StatsTests(unittest.TestCase):
    def feed(self, sequences, **kwargs):
        stats = ProbeStats(**kwargs)
        for index, sequence in enumerate(sequences):
            probe = Probe(9, sequence, 20, 500, 200)
            stats.add(probe, float(index), -80.0 - sequence, 10.0 - sequence / 10)
        return stats

    def test_per_and_longest_burst(self):
        stats = self.feed([1, 2, 3, 7, 8, 12])
        self.assertEqual(12, stats.expected())
        self.assertEqual(6, stats.received)
        self.assertAlmostEqual(0.5, stats.per())
        self.assertEqual(3, stats.longest_loss_burst())
        self.assertEqual([4, 5, 6, 9, 10, 11], stats.missing_sequences())

    def test_rolling_per_uses_only_the_latest_window(self):
        stats = self.feed(list(range(1, 11)) + [16, 17, 18, 19, 20], window=5)
        self.assertEqual(0.0, stats.rolling_per())
        stats = self.feed([1, 2, 3, 4, 5, 6, 10], window=5)
        # window covers 6..10: received 6 and 10.
        self.assertAlmostEqual(0.6, stats.rolling_per())
        self.assertAlmostEqual(0.6, stats.rolling_per(5))

    def test_trailing_losses_need_the_planned_count_and_origin(self):
        stats = self.feed([3, 4, 5])
        self.assertEqual(3, stats.expected())
        self.assertEqual(18, stats.expected(final=True))
        stats = self.feed([3, 4, 5])
        stats.first_sequence = 1
        self.assertEqual(20, stats.expected(final=True))
        self.assertEqual(15, stats.longest_loss_burst(final=True))

    def test_duplicates_foreign_and_other_runs_are_not_counted(self):
        stats = self.feed([1, 2])
        self.assertFalse(stats.add(Probe(9, 2, 20, 500, 200), 5.0, -80, 5))
        self.assertFalse(stats.add(Probe(10, 3, 20, 500, 200), 5.0, -80, 5))
        stats.add_foreign()
        summary = stats.summary()
        self.assertEqual(
            (2, 1, 1, 0.0),
            (
                summary["received"],
                summary["duplicates"],
                summary["other_run_packets"],
                summary["per"],
            ),
        )
        self.assertEqual(1, summary["foreign_packets"])

    def test_percentiles_are_deterministic(self):
        self.assertIsNone(percentile([], 50))
        self.assertEqual(5, percentile([5], 95))
        values = [float(v) for v in range(1, 101)]
        self.assertAlmostEqual(50.5, percentile(values, 50))
        self.assertAlmostEqual(5.95, percentile(values, 5))
        self.assertAlmostEqual(95.05, percentile(values, 95))
        summary = self.feed([1, 2, 3, 4, 5]).summary()
        self.assertEqual(-85.0, summary["rssi_dbm"]["min"])
        self.assertEqual(-81.0, summary["rssi_dbm"]["max"])
        self.assertEqual(-83.0, summary["rssi_dbm"]["p50"])
        self.assertIn("noise_floor_dbm", summary)


class NmeaTests(unittest.TestCase):
    def test_checksum(self):
        self.assertTrue(nmea_checksum_ok(GGA))
        self.assertFalse(nmea_checksum_ok(GGA[:-2] + "00"))
        self.assertFalse(nmea_checksum_ok("GPGGA,1"))

    def test_gga_and_rmc(self):
        position = parse_nmea(GGA)
        self.assertAlmostEqual(59.26666667, position.latitude, places=6)
        self.assertAlmostEqual(18.05, position.longitude, places=6)
        self.assertEqual(
            (4, 12, 0.8, 25.0),
            (
                position.fix_quality,
                position.satellites,
                position.hdop,
                position.altitude_m,
            ),
        )
        rmc = parse_nmea(RMC)
        self.assertAlmostEqual(59.26666667, rmc.latitude, places=6)
        self.assertIsNone(parse_nmea(nmea("GPRMC,123519,V,,,,,,,010125,,,N")))
        self.assertIsNone(parse_nmea(nmea("GPGGA,123519,,,,,0,00,,,M,,M,,")))
        self.assertIsNone(parse_nmea(nmea("GPGSV,1,1,00")))
        south_west = parse_nmea(
            nmea("GPGGA,1,3351.000,S,15112.000,W,1,08,1.0,5.0,M,0.0,M,,")
        )
        self.assertLess(south_west.latitude, 0)
        self.assertLess(south_west.longitude, 0)

    def test_line_buffer_across_chunks_and_staleness(self):
        lines = NmeaLines()
        raw = (GGA + "\r\n").encode()
        lines.feed(raw[:20], 1.0)
        self.assertIsNone(lines.latest)
        lines.feed(raw[20:], 2.0)
        self.assertIsNotNone(lines.position_at(3.0, 2.0))
        self.assertIsNone(lines.position_at(5.0, 2.0))
        lines.feed(b"garbage\n$GPGGA,broken*00\n", 6.0)
        self.assertEqual(2.0, lines.latest_at)

    def test_haversine(self):
        self.assertAlmostEqual(0.0, haversine_m(59, 18, 59, 18))
        # One degree of latitude is about 111.2 km.
        self.assertAlmostEqual(111_195, haversine_m(59, 18, 60, 18), delta=100)


class TrackTests(unittest.TestCase):
    def points(self):
        out = []
        for sequence, distance in ((1, 10.0), (2, 20.0), (5, 60.0), (6, 70.0)):
            out.append(
                TrackPoint(
                    RxRecord(float(sequence), sequence, -80.0 - distance / 2, 8.0, 200),
                    None,
                    None,
                    distance,
                )
            )
        return out

    def test_distance_bins_attribute_losses_to_the_last_known_position(self):
        rows = distance_bins(self.points(), [3, 4], bin_m=25.0)
        by_start = {row["distance_from_m"]: row for row in rows}
        self.assertEqual(2, by_start[0.0]["received"])
        self.assertEqual(2, by_start[0.0]["lost_attributed"])
        self.assertAlmostEqual(0.5, by_start[0.0]["per"])
        self.assertEqual(2, by_start[50.0]["received"])
        self.assertEqual(0.0, by_start[50.0]["per"])

    def test_csv_rows_have_the_documented_columns(self):
        rows = csv_rows(self.points(), start_wall=1_700_000_000.0, start_s=0.0)
        self.assertEqual(set(CSV_FIELDS), set(rows[0]))
        self.assertEqual("2023-11-14T22:13:21.000+00:00", rows[0]["time_utc"])
        self.assertIsNone(rows[0]["latitude"])


class SafetyGateTests(unittest.TestCase):
    def test_profiles_without_airtime_budget_may_transmit(self):
        for profile in (2, 3, 5):
            check_transmit_allowed(profile, 3600.0, False)

    def test_legacy_profile_needs_the_flag_and_is_short(self):
        with self.assertRaises(ProbeError):
            check_transmit_allowed(1, 10.0, False)
        check_transmit_allowed(1, 10.0, True)
        with self.assertRaises(ProbeError):
            check_transmit_allowed(1, LEGACY_MAX_DURATION_S + 1, True)

    def test_unknown_profile_and_missing_duration_are_refused(self):
        for profile in (0, 4, 255):
            with self.assertRaises(ProbeError):
                check_transmit_allowed(profile, 10.0, True)
        for duration in (0.0, -1.0, float("nan"), float("inf")):
            with self.assertRaises(ProbeError):
                check_transmit_allowed(2, duration, False)


class RunnerTests(unittest.TestCase):
    def test_tx_sends_on_a_fixed_schedule_and_stops(self):
        clock = FakeClock()
        tx = FakeModem(clock)
        report = run_probe(
            tx=tx,
            duration_s=5.0,
            rate_hz=2.0,
            run_id=3,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(10, len(tx.sent))
        times = [t for t, _ in tx.sent]
        self.assertAlmostEqual(0.5, times[1] - times[0], delta=0.01)
        sequences = [decode_probe(p).sequence for _, p in tx.sent]
        self.assertEqual(list(range(1, 11)), sequences)
        self.assertEqual(10, report["tx"]["sent"])
        self.assertEqual(10, decode_probe(tx.sent[0][1]).planned)

    def test_both_mode_with_a_lossy_link_reports_per_and_burst(self):
        clock = FakeClock()
        rx = FakeModem(clock)
        lost = {4, 5, 6, 12}
        tx = None

        def deliver(payload):
            probe = decode_probe(payload)
            if probe.sequence not in lost:
                rx.pending.append(
                    rx_event(
                        probe.sequence,
                        rssi=-90 - probe.sequence,
                        snr=6.0,
                        run_id=probe.run_id,
                        planned=probe.planned,
                    )
                )

        tx = FakeModem(clock, deliver=deliver)
        report = run_probe(
            tx=tx,
            rx=rx,
            duration_s=10.0,
            rate_hz=2.0,
            run_id=9,
            clock=clock,
            sleep=clock.sleep,
            window=10,
        )
        summary = report["rx"]
        self.assertEqual(20, summary["expected"])
        self.assertEqual(16, summary["received"])
        self.assertAlmostEqual(0.2, summary["per"])
        self.assertEqual(3, summary["longest_loss_burst"])
        self.assertEqual("both", report["mode"])

    def test_rx_with_nmea_builds_a_positioned_track(self):
        clock = FakeClock()
        rx = FakeModem(clock)
        feed = NmeaLines()

        class Source:
            def poll(self_inner):
                feed.feed((GGA + "\r\n").encode(), clock())

            def position(self_inner, max_age):
                return feed.position_at(clock(), max_age)

        for sequence in (1, 2, 4):
            rx.pending.append(rx_event(sequence, planned=5))
        report = run_probe(
            rx=rx,
            duration_s=2.0,
            nmea=Source(),
            reference=(59.266667, 18.05),
            clock=clock,
            sleep=clock.sleep,
            settle_s=0.0,
        )
        self.assertEqual(3, report["positioned_packets"])
        self.assertEqual(3, len(report["track"]))
        self.assertLess(report["track"][0]["distance_m"], 5.0)
        self.assertEqual(1, report["rx"]["longest_loss_burst"])

    def test_foreign_packets_are_counted_not_crashed_on(self):
        clock = FakeClock()
        rx = FakeModem(clock)
        junk = struct.pack(">IIhhI", 1, 1, -9000, 500, 0) + b"not a probe"
        rx.pending.append(Frame(RADIO_RX, 1, 0, junk))
        rx.pending.append(Frame(RADIO_RX, 1, 0, b"short"))
        report = run_probe(
            rx=rx, duration_s=1.0, clock=clock, sleep=clock.sleep, settle_s=0.0
        )
        self.assertEqual(2, report["rx"]["foreign_packets"])
        self.assertEqual(0, report["rx"]["received"])


class CliTests(unittest.TestCase):
    def run_main(self, argv, modems):
        from . import range_probe

        original = range_probe._open_client
        range_probe._open_client = lambda port: modems[port]
        stderr, stdout = io.StringIO(), io.StringIO()
        try:
            import contextlib

            with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
                try:
                    code = main(argv)
                except SystemExit as exc:
                    code = exc.code
        finally:
            range_probe._open_client = original
        return code, stdout.getvalue(), stderr.getvalue()

    def test_tx_requires_an_explicit_duration(self):
        code, _, err = self.run_main(["tx", "--port", "A"], {})
        self.assertEqual(2, code)
        self.assertIn("--duration-s is required", err)

    def test_legacy_modem_is_refused_without_the_flag_and_sends_nothing(self):
        clock = FakeClock()
        modem = FakeModem(clock)
        modem.info = struct.pack(">6sIIHBBI", b"\1" * 6, 1, 7, 200, 1, 1, 0)
        code, _, err = self.run_main(
            ["tx", "--port", "A", "--duration-s", "5"], {"A": modem}
        )
        self.assertEqual(2, code)
        self.assertIn("refusing to transmit", err)
        self.assertEqual([], modem.sent)
        self.assertTrue(modem.closed)

    def test_unknown_profile_is_refused_even_with_the_legacy_flag(self):
        modem = FakeModem(FakeClock())
        modem.info = struct.pack(">6sIIHBBI", b"\1" * 6, 1, 7, 200, 1, 9, 0)
        code, _, _ = self.run_main(
            ["tx", "--port", "A", "--duration-s", "5", "--allow-legacy-profile"],
            {"A": modem},
        )
        self.assertEqual(2, code)
        self.assertEqual([], modem.sent)

    def test_rx_writes_csv_and_json(self):
        clock = FakeClock()
        modem = FakeModem(clock)
        for sequence in (1, 2, 3):
            modem.pending.append(rx_event(sequence, planned=3))
        with tempfile.TemporaryDirectory() as directory:
            csv_path, json_path = Path(directory) / "a.csv", Path(directory) / "a.json"
            from . import range_probe

            original = (range_probe.time.monotonic, range_probe.time.sleep)
            # Real clock, tiny duration: only the file plumbing is under test.
            code, out, _ = self.run_main(
                [
                    "rx",
                    "--port",
                    "B",
                    "--duration-s",
                    "0.05",
                    "--csv",
                    str(csv_path),
                    "--report",
                    str(json_path),
                ],
                {"B": modem},
            )
            self.assertEqual(
                original, (range_probe.time.monotonic, range_probe.time.sleep)
            )
            self.assertEqual(0, code)
            with csv_path.open() as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(3, len(rows))
            self.assertEqual(set(CSV_FIELDS), set(rows[0]))
            report = json.loads(json_path.read_text())
            self.assertEqual(3, report["rx"]["received"])
            self.assertEqual(report["rx"]["per"], 0.0)
            self.assertNotIn("_points", report)
            self.assertIn("rx", json.loads(out))


class LegacyAirtimeTest(unittest.TestCase):
    def test_legacy_runs_are_bounded_by_total_airtime(self):
        # 60 s at 20 Hz of 218-byte packets would be ~36 s on air at 868.3 MHz.
        with self.assertRaises(ProbeError):
            check_legacy_airtime(1, plan_tx(1, 60.0, 20.0, 200))
        check_legacy_airtime(1, plan_tx(1, 60.0, 1.0, 200))
        # Band P has no duty-cycle limit; the airtime bound does not apply.
        check_legacy_airtime(2, plan_tx(2, 3600.0, 20.0, 200))


if __name__ == "__main__":
    unittest.main()
