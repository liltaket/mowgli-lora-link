import random
import unittest

from host.mowgli_lora.config import ModemConfig, ServiceConfig
from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.rtcm import (
    EpochTracker,
    RtcmFrame,
    msm_constellation_level,
    parse_msm_header,
)
from host.mowgli_lora.rtcm_filter import (
    FilterConfig,
    IngressProcessor,
    RtcmFilter,
    TypeOverride,
)
from host.mowgli_lora.service import BaseService

from .rtcm_builders import msm_frame, plain_frame


def frame(raw: bytes, at: float) -> RtcmFrame:
    return RtcmFrame(raw, int.from_bytes(raw[3:5], "big") >> 4, at)


MSM4 = (1074, 1084, 1094, 1124)
MSM7 = (1077, 1087, 1097, 1127)
DROPPED = (1019, 1020, 1042, 1044, 1045, 1046, 1104, 1107, 1114, 1117, 1134, 1137)


def msm4_filter(**kwargs) -> RtcmFilter:
    return RtcmFilter(FilterConfig("msm4", **kwargs))


class MsmHeaderTest(unittest.TestCase):
    def test_fields_round_trip(self):
        raw = msm_frame(
            1094,
            station_id=4001,
            epoch_raw=987654321 & 0x3FFFFFFF,
            multiple_message=True,
            satellites=9,
            signals=3,
            iods=5,
        )
        header = parse_msm_header(raw)
        self.assertEqual("Galileo", header.constellation)
        self.assertEqual(4, header.level)
        self.assertEqual(4001, header.station_id)
        self.assertEqual(987654321 & 0x3FFFFFFF, header.epoch_ms)
        self.assertTrue(header.multiple_message)
        self.assertEqual(5, header.iods)
        self.assertEqual((9, 3), (header.satellites, header.signals))
        self.assertFalse(parse_msm_header(msm_frame(1094)).multiple_message)

    def test_glonass_epoch_splits_day_and_time_of_day(self):
        raw = msm_frame(1084, epoch_raw=(3 << 27) | 45_000_000)
        header = parse_msm_header(raw)
        self.assertEqual(3, header.glonass_day_of_week)
        self.assertEqual(45_000_000, header.epoch_ms)

    def test_non_msm_and_short_frames_are_not_headers(self):
        self.assertIsNone(parse_msm_header(plain_frame(1005, 25)))
        self.assertIsNone(parse_msm_header(plain_frame(1019, 67)))
        self.assertIsNone(parse_msm_header(plain_frame(1077, 20)))
        self.assertIsNone(msm_constellation_level(1078))
        self.assertEqual(("NavIC", 7), msm_constellation_level(1137))

    def test_header_size_matches_the_live_receiver_size_model(self):
        from tools.lora_usb.rf_budget import msm_frame_bytes

        # 169 header bits + cell mask + satellites + cells at MSM7.
        self.assertEqual(msm_frame_bytes(7, 12, 3), 446)
        self.assertEqual(len(msm_frame(1077, total_size=446)), 446)


class EpochTrackerTest(unittest.TestCase):
    def burst(self, tracker, types, t0, last_clear=True, station=7):
        done = []
        for index, typ in enumerate(types):
            last = index == len(types) - 1
            raw = msm_frame(
                typ, station_id=station, multiple_message=not (last and last_clear)
            )
            done += tracker.observe(frame(raw, t0 + index * 0.01))
        return done

    def test_burst_ends_on_cleared_multiple_message_bit(self):
        tracker = EpochTracker()
        self.assertEqual([], self.burst(tracker, (1074, 1084, 1094)[:2], 1.0, False))
        done = self.burst(tracker, (1094, 1124), 1.02)
        # The second call repeats no constellation of the open burst except
        # none; it closes on the cleared bit.
        self.assertEqual(1, len(done))
        self.assertEqual("mmb", done[0].closed_by)
        self.assertEqual((1074, 1084, 1094, 1124), done[0].message_types)
        self.assertAlmostEqual(0.03, done[0].duration_s)
        self.assertFalse(tracker.open)

    def test_receiver_that_never_clears_the_bit_is_split_by_repetition(self):
        tracker = EpochTracker()
        done = []
        for second in range(3):
            done += self.burst(tracker, (1074, 1084), 10.0 + second, last_clear=False)
        self.assertEqual(["next_epoch", "next_epoch"], [b.closed_by for b in done])
        self.assertIsNotNone(tracker.poll(13.0))
        self.assertIsNone(tracker.poll(13.1))

    def test_idle_timeout_and_station_change(self):
        tracker = EpochTracker(idle_timeout_s=0.3)
        self.burst(tracker, (1074,), 1.0, last_clear=False)
        self.assertIsNone(tracker.poll(1.2))
        self.assertEqual("timeout", tracker.poll(1.3).closed_by)
        self.burst(tracker, (1074,), 2.0, last_clear=False, station=1)
        done = self.burst(tracker, (1084,), 2.1, last_clear=False, station=2)
        self.assertEqual("next_epoch", done[0].closed_by)

    def test_non_msm_frames_are_ignored(self):
        tracker = EpochTracker()
        self.assertEqual([], tracker.observe(frame(plain_frame(1005, 25), 1.0)))
        self.assertFalse(tracker.open)


class FilterRulesTest(unittest.TestCase):
    def test_none_preset_forwards_everything(self):
        flt = RtcmFilter(FilterConfig())
        # The processor, not the filter, short-circuits "none".
        processor = IngressProcessor(FilterConfig(), Metrics())
        self.assertTrue(processor.admit(frame(plain_frame(1019, 67), 1.0)))
        self.assertFalse(FilterConfig().enabled)
        self.assertEqual({}, flt.rules)

    def test_msm4_every_epoch(self):
        flt = msm4_filter()
        for second in range(5):
            for typ in MSM4:
                self.assertTrue(
                    flt.decide(frame(msm_frame(typ), 100.0 + second)).forward
                )

    def forwarded_seconds(self, flt, typ, seconds=35):
        raw = plain_frame(typ, 40)
        return [s for s in range(seconds) if flt.decide(frame(raw, 50.0 + s)).forward]

    def test_station_messages_go_every_two_seconds_and_1033_every_ten(self):
        for typ in (1005, 1006, 1230):
            self.assertEqual(
                list(range(0, 35, 2)), self.forwarded_seconds(msm4_filter(), typ), typ
            )
        self.assertEqual([0, 10, 20, 30], self.forwarded_seconds(msm4_filter(), 1033))

    def test_a_thinned_preset_keeps_station_messages_every_ten_seconds(self):
        for thinning in (
            {"epoch_interval_s": 5.0},
            {"constellations": frozenset({"GPS", "Galileo"})},
            {"max_satellites": {"GPS": 10}},
        ):
            for typ in (1005, 1006, 1033, 1230):
                flt = msm4_filter(**thinning)
                self.assertEqual(
                    [0, 10, 20, 30], self.forwarded_seconds(flt, typ), (thinning, typ)
                )

    def test_interval_is_measured_on_the_source_timestamp_not_arrival_order(self):
        flt = msm4_filter(epoch_interval_s=5.0)
        raw = plain_frame(1005, 25)
        self.assertTrue(flt.decide(frame(raw, 5.0)).forward)
        self.assertEqual("interval", flt.decide(frame(raw, 14.49)).reason)
        self.assertTrue(flt.decide(frame(raw, 14.5)).forward)
        # A clock regression must not silence the type until the old time.
        self.assertTrue(flt.decide(frame(raw, 1.0)).forward)

    def test_receive_jitter_does_not_halve_the_rate(self):
        # The source sends exactly every 2 s (10 s); arrival jitters by up to
        # 50 ms either way.  Without slack, every early frame would be dropped.
        offsets = (0.0, -0.05, 0.03, -0.04, 0.05, -0.05, 0.0, -0.02, 0.04, -0.05)
        for kwargs, period in (({}, 2.0), ({"epoch_interval_s": 5.0}, 10.0)):
            flt = msm4_filter(**kwargs)
            raw = plain_frame(1005, 25)
            times = [100.0 + period * n + off for n, off in enumerate(offsets)]
            sent = [t for t in times if flt.decide(frame(raw, t)).forward]
            self.assertEqual(times, sent, period)

    def test_slack_never_lets_a_one_hertz_source_through_every_second(self):
        flt = msm4_filter()
        self.assertEqual(
            list(range(0, 20, 2)), self.forwarded_seconds(flt, 1005, seconds=20)
        )
        raw = plain_frame(1005, 25)
        flt = msm4_filter()
        self.assertTrue(flt.decide(frame(raw, 0.0)).forward)
        self.assertEqual("interval", flt.decide(frame(raw, 1.79)).reason)
        self.assertTrue(flt.decide(frame(raw, 1.8)).forward)

    def test_ephemerides_sbas_qzss_navic_and_unknown_are_dropped(self):
        flt = msm4_filter()
        for typ in DROPPED + (1, 4095, 1075, 1076, 1071, 1230 + 1):
            raw = (
                msm_frame(typ) if msm_constellation_level(typ) else plain_frame(typ, 40)
            )
            decision = flt.decide(frame(raw, 1.0))
            self.assertFalse(decision.forward, typ)
            self.assertEqual("unwanted", decision.reason)

    def test_forwarded_frames_are_the_same_bytes(self):
        flt = msm4_filter()
        raw = msm_frame(1124, total_size=300)
        out = flt.apply([frame(raw, 1.0)])
        self.assertEqual(raw, out[0].raw)

    def test_overrides_change_interval_action_and_add_types(self):
        config = FilterConfig(
            "msm4",
            types={
                1005: TypeOverride(min_interval_s=2.0),
                1230: TypeOverride(action="drop"),
                1019: TypeOverride(action="forward", min_interval_s=60.0),
                1074: TypeOverride(action="drop"),
            },
        )
        flt = RtcmFilter(config)
        raw = plain_frame(1005, 25)
        self.assertEqual(
            [True, False, True],
            [flt.decide(frame(raw, t)).forward for t in (0.0, 1.0, 2.0)],
        )
        self.assertFalse(flt.decide(frame(plain_frame(1230, 18), 0.0)).forward)
        eph = plain_frame(1019, 67)
        self.assertTrue(flt.decide(frame(eph, 0.0)).forward)
        self.assertFalse(flt.decide(frame(eph, 59.0)).forward)
        self.assertFalse(flt.decide(frame(msm_frame(1074), 0.0)).forward)

    def test_none_preset_with_forward_override_acts_as_allow_list(self):
        config = FilterConfig("none", types={1005: TypeOverride(action="forward")})
        self.assertTrue(config.enabled)
        flt = RtcmFilter(config)
        self.assertTrue(flt.decide(frame(plain_frame(1005, 25), 0.0)).forward)
        self.assertFalse(flt.decide(frame(msm_frame(1074), 0.0)).forward)


class Msm7FallbackTest(unittest.TestCase):
    def test_msm7_is_held_back_while_msm4_is_live(self):
        flt = msm4_filter()
        for second in range(20):
            self.assertTrue(flt.decide(frame(msm_frame(1074), 10.0 + second)).forward)
            decision = flt.decide(frame(msm_frame(1077), 10.0 + second))
            self.assertEqual("standby", decision.reason)
        self.assertEqual([], flt.fallback_constellations(30.0))

    def test_msm7_only_receiver_switches_after_the_grace_period(self):
        flt = msm4_filter(msm7_fallback_after_s=5.0)
        results = [
            (second, flt.decide(frame(msm_frame(1097), 10.0 + second)).forward)
            for second in range(8)
        ]
        self.assertEqual([0, 0, 0, 0, 0, 1, 1, 1], [int(f) for _, f in results])
        self.assertEqual(["Galileo"], flt.fallback_constellations(17.0))

    def test_fallback_is_per_constellation(self):
        flt = msm4_filter()
        for second in range(7):
            now = 10.0 + second
            self.assertTrue(flt.decide(frame(msm_frame(1074), now)).forward)
            flt.decide(frame(msm_frame(1077), now))
            flt.decide(frame(msm_frame(1127), now))
        self.assertTrue(flt.decide(frame(msm_frame(1127), 16.5)).forward)
        self.assertFalse(flt.decide(frame(msm_frame(1077), 16.5)).forward)
        self.assertEqual(["BeiDou"], flt.fallback_constellations(16.5))

    def test_switches_both_ways(self):
        flt = msm4_filter()
        now = 0.0
        # MSM4 present, then lost for longer than the grace period.
        for _ in range(3):
            flt.decide(frame(msm_frame(1074), now))
            now += 1.0
        self.assertFalse(flt.decide(frame(msm_frame(1077), now)).forward)
        now += 5.0
        self.assertTrue(flt.decide(frame(msm_frame(1077), now)).forward)
        self.assertEqual(["GPS"], flt.fallback_constellations(now))
        now += 1.0
        self.assertTrue(flt.decide(frame(msm_frame(1077), now)).forward)
        # MSM4 reappears: switch back immediately, MSM7 held back again.
        now += 1.0
        self.assertTrue(flt.decide(frame(msm_frame(1074), now)).forward)
        self.assertEqual([], flt.fallback_constellations(now))
        self.assertFalse(flt.decide(frame(msm_frame(1077), now)).forward)
        self.assertEqual(2, flt.switches)

    def test_fallback_can_be_disabled(self):
        flt = msm4_filter(msm7_fallback=False)
        for second in range(20):
            self.assertFalse(flt.decide(frame(msm_frame(1077), second)).forward)

    def test_fallback_flag_expires_when_the_constellation_goes_silent(self):
        flt = msm4_filter()
        for second in range(7):
            flt.decide(frame(msm_frame(1087), float(second)))
        self.assertEqual(["GLONASS"], flt.fallback_constellations(6.5))
        self.assertEqual([], flt.fallback_constellations(30.0))


class IngressProcessorTest(unittest.TestCase):
    def test_metrics_health_and_warning(self):
        metrics = Metrics()
        bursts = []
        processor = IngressProcessor(
            FilterConfig("msm4"), metrics, on_burst=bursts.append
        )
        for second in range(8):
            now = 100.0 + second
            for typ in (1077, 1087, 1019):
                processor.admit(
                    frame(
                        msm_frame(typ, multiple_message=typ != 1087)
                        if typ != 1019
                        else plain_frame(1019, 67),
                        now,
                    )
                )
            processor.tick(now)
        values = metrics.snapshot()
        details, warnings = metrics.health_extras()
        self.assertEqual(8, values["rtcm_filter_dropped_type_1019"])
        self.assertGreater(values["rtcm_filter_forwarded_type_1077"], 0)
        self.assertEqual(2, values["rtcm_filter_fallback_active"])
        self.assertIn("rtcm_filter_msm7_fallback", warnings)
        self.assertEqual(
            ["GLONASS", "GPS"], details["rtcm_filter"]["fallback_constellations"]
        )
        self.assertEqual(8, values["rtcm_epoch_bursts"])
        self.assertEqual(8, len(bursts))
        self.assertGreater(values["rtcm_filter_forwarded_bytes_per_second"], 0)
        # The fallback clears when MSM4 returns.
        processor.admit(frame(msm_frame(1074), 109.0))
        processor.admit(frame(msm_frame(1084), 109.0))
        processor.tick(109.0)
        processor.tick(116.0)
        self.assertEqual(0, metrics.snapshot()["rtcm_filter_fallback_active"])
        self.assertEqual({}, metrics.health_extras()[1])

    def test_base_service_only_queues_forwarded_frames(self):
        class Transport:
            session = 1
            connected = False
            ready_for_send = False

            def tick(self, **_):
                return []

            def take_tx_outcomes(self):
                return []

        metrics = Metrics()
        config = ServiceConfig(
            "base", ModemConfig("/dev/serial/by-id/x"), rtcm_filter=FilterConfig("msm4")
        )
        base = BaseService(config, Transport(), metrics)
        stream = msm_frame(1074) + plain_frame(1019, 67) + plain_frame(1005, 25)
        self.assertEqual(3, base.ingest(stream, now=1.0))
        self.assertEqual([1074, 1005], [f.message_type for f in base.queue])
        self.assertEqual(3, metrics.snapshot()["rtcm_frames_ingested"])
        self.assertEqual(1, metrics.snapshot()["rtcm_filter_dropped_type_1019"])


class HealthzTest(unittest.TestCase):
    def test_healthz_reports_filter_state_and_fallback_warning(self):
        import json
        import urllib.error
        import urllib.request

        from host.mowgli_lora.metrics import serve_metrics

        metrics = Metrics()
        processor = IngressProcessor(FilterConfig("msm4"), metrics)
        for second in range(7):
            processor.admit(frame(msm_frame(1127), 10.0 + second))
        processor.tick(16.0)
        server = serve_metrics(metrics, "127.0.0.1", 0, role="base")
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/healthz"
            try:
                urllib.request.urlopen(url)
            except urllib.error.HTTPError as exc:
                body = json.loads(exc.read())
                exc.close()
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual("msm4", body["rtcm_filter"]["preset"])
        self.assertEqual(["BeiDou"], body["rtcm_filter"]["fallback_constellations"])
        self.assertIn("rtcm_filter_msm7_fallback", body["warnings"])


class RandomizedStreamTest(unittest.TestCase):
    def test_random_streams_obey_every_rule(self):
        types = MSM4 + MSM7 + DROPPED + (1005, 1006, 1033, 1230, 1007, 1075, 2000)
        for seed in range(25):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                flt = msm4_filter()
                now, forwarded_at = 0.0, {}
                msm4_seen = {}
                for index in range(400):
                    now += rng.choice((0.0, 0.01, 0.2, 1.0, 3.0))
                    typ = rng.choice(types)
                    kind = msm_constellation_level(typ)
                    raw = (
                        msm_frame(typ, epoch_raw=index)
                        if kind
                        else plain_frame(typ, rng.randrange(18, 120), index)
                    )
                    decision = flt.decide(frame(raw, now))
                    if kind and kind[1] == 4:
                        msm4_seen[kind[0]] = now
                    if decision.forward:
                        self.assertIn(typ, MSM4 + MSM7 + (1005, 1006, 1033, 1230), typ)
                        if typ in (1005, 1006, 1033, 1230):
                            last = forwarded_at.get(typ)
                            # 2 s or 10 s, less 10 % slack.
                            limit = 9.5 if typ == 1033 else 1.8
                            self.assertTrue(last is None or now - last >= limit - 1e-9)
                        if typ in MSM7:
                            # Never forwarded while a fresh MSM4 exists.
                            seen = msm4_seen.get(kind[0])
                            self.assertTrue(seen is None or now - seen >= 5.0 - 1e-9)
                        forwarded_at[typ] = now
                    elif typ in MSM4:
                        self.fail("MSM4 must always be forwarded")
                    elif typ in DROPPED or typ in (1007, 1075, 2000):
                        self.assertEqual("unwanted", decision.reason)


class StarvedFilterTest(unittest.TestCase):
    def test_active_source_with_nothing_forwarded_degrades_health(self):
        from host.mowgli_lora.metrics import health_for_role

        metrics = Metrics()
        metrics.set("rtcm_source_connected", 1)
        processor = IngressProcessor(FilterConfig("msm4"), metrics)
        # MSM5 only: every frame is dropped by preset msm4.
        for second in range(12):
            for typ in (1075, 1085, 1095, 1125):
                self.assertFalse(processor.admit(frame(msm_frame(typ), float(second))))
        processor.tick(11.5)
        _, checks = health_for_role(metrics, "base")
        self.assertFalse(checks["rtcm_forwarding"])
        _, warnings = metrics.health_extras()
        self.assertIn("rtcm_filter_starved", warnings)
        # Forwarding resumes: the warning and the failed check clear.
        processor.admit(frame(msm_frame(1074), 12.0))
        processor.tick(12.1)
        _, checks = health_for_role(metrics, "base")
        self.assertTrue(checks["rtcm_forwarding"])
        self.assertNotIn("rtcm_filter_starved", metrics.health_extras()[1])

    def test_idle_source_is_not_reported_as_starved(self):
        processor = IngressProcessor(FilterConfig("msm4"), Metrics())
        processor.admit(frame(msm_frame(1075), 0.0))
        self.assertFalse(processor.starved(5.0))
        self.assertFalse(processor.starved(30.0))

    def test_reset_forgets_source_state(self):
        processor = IngressProcessor(FilterConfig("msm4"), Metrics())
        processor.admit(frame(msm_frame(1074), 0.0))
        processor.admit(frame(msm_frame(1077), 0.0))
        processor.reset()
        self.assertIsNone(processor._last_admit_at)
        self.assertFalse(processor.starved(100.0))


if __name__ == "__main__":
    unittest.main()
