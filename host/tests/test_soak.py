import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from host.mowgli_lora import soak
from host.mowgli_lora.config import ModemConfig, ServiceConfig
from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.rtcm_filter import FilterConfig
from host.mowgli_lora.service import BaseService, RobotService
from host.tests.rtcm_builders import msm_frame, plain_frame
from host.tests.test_service_integration import SimulatedRadio, SimulatedTransport
from tools.lora_usb import application


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class HistogramTest(unittest.TestCase):
    def test_nearest_rank_percentiles_and_bounds(self):
        hist = soak.Histogram(0.001, 1.0)
        self.assertIsNone(hist.percentile(50))
        for ms in range(1, 101):
            hist.add(ms / 1000 + 0.0001)
        self.assertAlmostEqual(0.0505, hist.percentile(50), places=4)
        self.assertAlmostEqual(0.0995, hist.percentile(99), places=4)
        hist.add(50.0)
        self.assertEqual(50.0, hist.maximum)
        self.assertEqual(101, hist.summary_ms()["samples"])


class RecorderTest(unittest.TestCase):
    def frames(self):
        return {
            "a": msm_frame(1074, epoch_raw=1),
            "b": msm_frame(1084, epoch_raw=1),
            "c": plain_frame(1005, 25),
        }

    def test_delivery_latency_losses_and_epoch_completeness(self):
        rec = soak.SoakRecorder(match_age_s=2.0, epoch_gap_s=0.5)
        f = self.frames()
        # Epoch 1: both delivered.  Epoch 2: second frame lost.  Epoch 3: all
        # delivered.  A third type is filtered out on the way in.
        for index, epoch_t in enumerate((10.0, 11.0, 12.0)):
            rec.on_source(f["a"], epoch_t, True)
            rec.on_source(f["b"], epoch_t + 0.01, True)
            rec.on_source(f["c"], epoch_t + 0.02, False)
            rec.on_output(f["a"], epoch_t + 0.1)
            if index != 1:
                rec.on_output(f["b"], epoch_t + 0.15)
            rec.tick(epoch_t + 0.2)
        rec.finish(13.0)
        report = rec.report()
        self.assertEqual(9, report["source"]["frames"])
        self.assertEqual(3, report["source"]["filtered_out_frames"])
        self.assertEqual(5, report["delivery"]["delivered"])
        self.assertEqual(1, report["delivery"]["lost"])
        self.assertAlmostEqual(5 / 6, report["delivery"]["delivery_ratio"])
        self.assertEqual({"1": 1}, report["loss_bursts"]["histogram"])
        self.assertEqual(3, report["epochs"]["total"])
        self.assertEqual(2, report["epochs"]["complete"])
        per_type = report["per_type"]
        self.assertEqual(1.0, per_type["1074"]["epoch_completeness"])
        self.assertAlmostEqual(2 / 3, per_type["1084"]["epoch_completeness"])
        self.assertEqual(3, per_type["1005"]["filtered_out"])
        self.assertEqual(0, per_type["1005"]["admitted"])
        self.assertAlmostEqual(0.1, rec.latency.percentile(50), delta=0.001)
        self.assertEqual(0, report["delivery"]["unresolved"])

    def test_consecutive_losses_form_one_burst(self):
        rec = soak.SoakRecorder(match_age_s=1.0)
        for index in range(10):
            raw = plain_frame(1005 + index, 25 + index)
            rec.on_source(raw, 10.0 + index * 0.1, True)
            if index not in (3, 4, 5, 8):
                rec.on_output(raw, 10.0 + index * 0.1 + 0.05)
        rec.finish(20.0)
        report = rec.report()
        self.assertEqual({"1": 1, "3": 1}, report["loss_bursts"]["histogram"])
        self.assertEqual(3, report["loss_bursts"]["longest_frames"])
        self.assertEqual(4, report["delivery"]["lost"])

    def test_looped_identical_frames_do_not_cross_match(self):
        rec = soak.SoakRecorder(match_age_s=2.0)
        raw = plain_frame(1005, 30)
        rec.on_source(raw, 10.0, True)  # loop 1: lost
        rec.on_source(raw, 20.0, True)  # loop 2
        rec.on_output(raw, 20.1)
        rec.finish(30.0)
        self.assertEqual(1, rec.lost[1005])
        self.assertAlmostEqual(0.1, rec.latency.percentile(50), delta=0.001)

    def test_unexpected_output_and_correction_age_samples(self):
        rec = soak.SoakRecorder()
        rec.on_output(plain_frame(1005, 30), 1.0)
        self.assertEqual(1, rec.unexpected_outputs)
        msm = msm_frame(1074)
        rec.tick(10.0)
        self.assertEqual(0, rec.correction_age.count)  # nothing delivered yet
        rec.on_source(msm, 10.0, True)
        rec.on_output(msm, 10.2)
        for tick in (10.5, 11.0, 12.0, 13.0):
            rec.tick(tick)
        self.assertEqual(3, rec.correction_age.count)
        self.assertAlmostEqual(3.0, rec.correction_age.maximum)

    def test_report_is_deterministic(self):
        def build():
            rec = soak.SoakRecorder()
            for i in range(30):
                raw = msm_frame(1074 + 10 * (i % 4), epoch_raw=i)
                rec.on_source(raw, i * 0.3, True)
                if i % 7:
                    rec.on_output(raw, i * 0.3 + 0.08)
                rec.tick(i * 0.3 + 0.1)
            rec.finish(50.0)
            return json.dumps(rec.report(), sort_keys=True)

        self.assertEqual(build(), build())


class LimitsTest(unittest.TestCase):
    def test_legacy_profile_keeps_the_30_second_one_hertz_limits(self):
        soak.check_limits(1, 30.0, 1.0, 1.0, True)
        for args in ((1, 31.0, 1.0, 1.0), (1, 20.0, 2.0, 1.0), (1, 20.0, None, 2.0)):
            with self.subTest(args=args), self.assertRaises(soak.SoakError):
                soak.check_limits(*args, True)

    def test_legacy_profile_needs_the_explicit_override(self):
        with self.assertRaises(soak.SoakError):
            soak.check_limits(1, 10.0, 1.0, 1.0)

    def test_profiles_without_airtime_budget_lift_the_limits(self):
        for profile in (2, 3, 5):
            soak.check_limits(profile, 24 * 3600.0, 5.0, 10.0)

    def test_unknown_profile_and_bad_duration_are_refused(self):
        for args in ((0, 10.0, 1.0, 1.0), (7, 10.0, 1.0, 1.0), (2, 0.0, 1.0, 1.0)):
            with self.subTest(args=args), self.assertRaises(soak.SoakError):
                soak.check_limits(*args)

    def test_main_refuses_before_opening_transports(self):
        opened = []
        original = (soak.probe_profile_id,)
        soak.probe_profile_id = lambda port: opened.append(port) or 1
        try:
            with (
                tempfile.TemporaryDirectory() as directory,
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as raised,
            ):
                soak.main(
                    [
                        "--base-port",
                        "A",
                        "--robot-port",
                        "B",
                        "--duration-s",
                        "3600",
                        "--synthetic",
                        "--report",
                        str(Path(directory) / "r.json"),
                    ]
                )
        finally:
            (soak.probe_profile_id,) = original
        self.assertEqual(2, raised.exception.code)
        self.assertEqual(["A", "B"], opened)


class ScheduleTest(unittest.TestCase):
    def test_replay_loops_at_recorded_timing(self):
        frames = [plain_frame(1005, 25, i) for i in range(4)]
        records = [(int(t * 1e9), f) for t, f in zip((0, 0.01, 1.0, 1.01), frames)]
        schedule = soak.ReplaySchedule(records)
        self.assertEqual(frames[:2], schedule.due(0.5))
        self.assertEqual(frames[2:], schedule.due(1.5))
        # The median epoch gap is 0.99 s, so the second loop starts at 2.0 s.
        self.assertEqual([], schedule.due(1.99))
        self.assertEqual(frames[:1], schedule.due(2.001))
        scaled = soak.ReplaySchedule(records, speed=10.0)
        self.assertEqual(4, len(scaled.due(0.19)))

    def test_synthetic_matches_the_repository_generator(self):
        schedule = soak.SyntheticSchedule(1.0)
        self.assertEqual(application.synthetic_epoch(1), schedule.due(0.0))
        self.assertEqual(application.synthetic_epoch(2), schedule.due(1.0))
        self.assertEqual([], schedule.due(1.5))


class SimulatedRunTest(unittest.TestCase):
    def build(self, filter_name="none"):
        link = SimulatedRadio()
        base_t, robot_t = SimulatedTransport(link, 100), SimulatedTransport(link, 200)
        link.connect(base_t, robot_t)
        base_m, robot_m = Metrics(), Metrics()
        clock = FakeClock()
        rec = soak.SoakRecorder(match_age_s=2.0)
        base = BaseService(
            ServiceConfig(
                "base",
                ModemConfig("/dev/serial/by-id/x"),
                rtcm_filter=FilterConfig(filter_name),
            ),
            base_t,
            base_m,
        )
        robot = RobotService(robot_t, soak.RecordingOutput(rec, clock), robot_m)
        return link, base, robot, rec, base_m, robot_m, clock

    def test_end_to_end_with_filter_and_injected_loss(self):
        link, base, robot, rec, base_m, robot_m, clock = self.build("msm4")
        records = []
        for second in range(30):
            t = second * 1_000_000_000
            records += [
                (t, msm_frame(1074, epoch_raw=second, multiple_message=True)),
                (t + 5_000_000, msm_frame(1084, epoch_raw=second)),
                (t + 8_000_000, plain_frame(1019, 67, second)),
                (t + 9_000_000, plain_frame(1005, 25, 0)),
            ]
        schedule = soak.ReplaySchedule(records)
        link.drop_next = 0
        report = soak.run_soak(
            base,
            robot,
            rec,
            schedule,
            30.0,
            base_metrics=base_m,
            robot_metrics=robot_m,
            clock=clock,
            sleep=clock.sleep,
            meta={"mode": "test"},
        )
        self.assertEqual(1.0, report["delivery"]["delivery_ratio"])
        self.assertEqual(30, report["per_type"]["1019"]["filtered_out"])
        self.assertEqual(30, report["per_type"]["1074"]["delivered"])
        # 1005 every second from the source, every 2 s on air.
        self.assertEqual(15, report["per_type"]["1005"]["delivered"])
        self.assertTrue(report["pass"])
        self.assertTrue(report["final"])
        self.assertEqual(0, report["errors"]["hard_error_total"])
        self.assertLess(report["latency_ms"]["p99"], 200)
        self.assertEqual(report["epochs"]["completeness"], 1.0)
        json.dumps(report)

    def test_air_loss_is_reported_and_fails_the_criteria(self):
        link, base, robot, rec, base_m, robot_m, clock = self.build()
        link.drop_next = 3
        records = [
            (i * 1_000_000_000, msm_frame(1074, epoch_raw=i, total_size=60))
            for i in range(10)
        ]
        report = soak.run_soak(
            base,
            robot,
            rec,
            soak.ReplaySchedule(records),
            10.0,
            base_metrics=base_m,
            robot_metrics=robot_m,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(3, report["delivery"]["lost"])
        self.assertEqual(3, report["loss_bursts"]["longest_frames"])
        self.assertFalse(report["pass"])
        self.assertFalse(report["evaluation"]["checks"]["delivery_ratio"])
        self.assertTrue(report["evaluation"]["checks"]["loss_burst"])

    def test_checkpoints_are_partial_reports(self):
        _link, base, robot, rec, base_m, robot_m, clock = self.build()
        partial = []
        records = [(i * 1_000_000_000, msm_frame(1074, epoch_raw=i)) for i in range(20)]
        soak.run_soak(
            base,
            robot,
            rec,
            soak.ReplaySchedule(records),
            20.0,
            base_metrics=base_m,
            robot_metrics=robot_m,
            clock=clock,
            sleep=clock.sleep,
            checkpoint=partial.append,
            checkpoint_s=5.0,
        )
        self.assertGreaterEqual(len(partial), 3)
        self.assertFalse(partial[0]["final"])
        self.assertFalse(partial[0]["pass"])

    def test_error_report_counts_modem_problems(self):
        errors = soak.error_report(
            {"modem_errors": 1, "rtcm_frames_dropped_queue_full": 4},
            {"modem_event_drops": 2, "rtcm_reassembly_timeouts": 3},
        )
        self.assertEqual(3, errors["hard_error_total"])
        self.assertEqual(4, errors["queue_drops"]["rtcm_frames_dropped_queue_full"])
        self.assertEqual(3, errors["robot_reassembly_timeouts"])

    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sub" / "r.json"
            soak.write_atomic(path, {"a": 1})
            self.assertEqual({"a": 1}, json.loads(path.read_text()))
            self.assertFalse(path.with_name("r.json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
