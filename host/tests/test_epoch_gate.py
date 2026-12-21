"""Robot-side epoch gate: only complete MSM epochs reach the output."""

import random
import unittest
from unittest import mock

from host.mowgli_lora import service as service_module
from host.mowgli_lora.config import ModemConfig, ServiceConfig
from host.mowgli_lora.epoch_gate import (
    BLOCKING_AFTER_EPOCHS,
    REMOVE_AFTER_EPOCHS,
    TTL_S,
    EpochGate,
)
from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.msm import empty_msm
from host.mowgli_lora.robot_control import UplinkWindow
from host.mowgli_lora.rtcm import RtcmFrame, gps_time_of_day_ms, parse_msm_header
from host.mowgli_lora.rtcm_filter import FilterConfig, RtcmFilter
from host.mowgli_lora.service import BaseService, RobotService
from tools.lora_usb import application

from .rtcm_builders import epoch_field, msm_frame, plain_frame
from .test_rtcm_thinning import burst
from .test_service_integration import CaptureOutput, SimulatedRadio, SimulatedTransport

FOUR = (1074, 1084, 1094, 1124)
CONSTELLATIONS = {"GPS", "GLONASS", "Galileo", "BeiDou"}
START = 100_000_000  # GPS time of week in ms, a multiple of 2, 3, 5 and 10 s
SESSION = 100


def epoch_frames(tow, types=FOUR, *, station=7, empty=()):
    """One receiver epoch; only the last MSM clears the multiple-message bit."""
    frames = []
    for index, typ in enumerate(types):
        raw = msm_frame(
            typ,
            station_id=station,
            epoch_raw=epoch_field(typ, tow),
            multiple_message=index < len(types) - 1,
        )
        frames.append(empty_msm(raw) if typ in empty else raw)
    return frames


def key(raw):
    header = parse_msm_header(raw)
    return None if header is None else (header.station_id, gps_time_of_day_ms(header))


def msm_groups(frames):
    """Consecutive MSMs grouped by epoch; other frames are left out."""
    groups = []
    for raw in frames:
        epoch = key(raw)
        if epoch is None:
            continue
        if groups and groups[-1][0] == epoch:
            groups[-1][1].append(raw)
        else:
            groups.append((epoch, [raw]))
    return groups


class Downlink:
    """The base's message numbering in front of a gate, with injected loss.

    ``lost`` frames are numbered and then lost on air; ``skipped`` frames are
    dropped by the base before they are numbered, so they leave no hole.
    """

    def __init__(self, gate, session=SESSION):
        self.gate, self.session = gate, session
        self.message_id = 0
        self.output = []

    def send(self, raw, now, *, lost=False, age_ms=40):
        self.message_id += 1
        if not lost:
            self.output += self.gate.push(
                raw,
                now,
                source_age_ms=age_ms,
                session=self.session,
                message_id=self.message_id,
            )

    def command(self, *, lost=False):
        self.message_id += 1
        if not lost:
            self.gate.note_frame(self.session, self.message_id)

    def epoch(self, tow, now, *, lost=(), skipped=(), spacing=0.05, **options):
        frames = epoch_frames(tow, **options)
        for index, raw in enumerate(frames):
            if index not in skipped:
                self.send(raw, now + index * spacing, lost=index in lost)
        return frames


def established(metrics=None):
    """A gate that has seen one whole four-constellation epoch."""
    metrics = metrics or Metrics()
    link = Downlink(EpochGate(metrics))
    link.send(plain_frame(1005, 25), 9.9)
    link.epoch(START, 10.0)
    link.output.clear()
    return link, metrics


class ReleaseTest(unittest.TestCase):
    def test_complete_epoch_is_released_intact_and_in_order(self):
        metrics = Metrics()
        gate = EpochGate(metrics)
        static = plain_frame(1005, 25)
        frames = [static, *epoch_frames(START)]
        out = [
            gate.push(raw, 10 + i * 0.05, source_age_ms=40, session=1, message_id=i + 1)
            for i, raw in enumerate(frames)
        ]
        # The 1005 at once, nothing before the end mark, then all four MSMs,
        # byte-exact and in order.
        self.assertEqual([[static], [], [], []], out[:4])
        self.assertEqual(frames[1:], out[4])
        values = metrics.snapshot()
        self.assertEqual(1, values["rtcm_epoch_gate_epochs_released"])
        self.assertEqual(4, values["rtcm_epoch_gate_frames_released"])
        self.assertEqual(150, values["rtcm_epoch_gate_hold_last_ms"])
        self.assertEqual(0, values["rtcm_epoch_gate_held_frames"])

    def test_many_epochs_with_one_constellation_pass_without_delay(self):
        link, metrics = established()
        link.gate.expected.clear()
        for n in range(1, 4):
            frames = link.epoch(START + 1000 * n, 10.0 + n, types=(1074,))
            self.assertEqual(frames, link.output[-1:])
        self.assertEqual(0, metrics.snapshot()["rtcm_epoch_gate_hold_last_ms"])

    def test_non_msm_frames_pass_at_once_and_are_not_held(self):
        link, metrics = established()
        frames = epoch_frames(START + 1000)
        link.send(frames[0], 11.0)
        link.send(frames[1], 11.05)
        static = plain_frame(1230, 18)
        link.send(static, 11.06)
        self.assertEqual([static], link.output)
        self.assertEqual(2, metrics.snapshot()["rtcm_epoch_gate_held_frames"])
        link.send(frames[2], 11.1)
        link.send(frames[3], 11.15)
        self.assertEqual([static, *frames], link.output)

    def test_msm_without_a_parseable_header_passes_unchanged(self):
        link, metrics = established()
        short = plain_frame(1077, 20)  # too short for the 169-bit header
        self.assertIsNone(parse_msm_header(short))
        frames = epoch_frames(START + 1000)
        link.send(frames[0], 11.0)
        link.send(short, 11.02)
        self.assertEqual([short], link.output)
        for index, raw in enumerate(frames[1:], 1):
            link.send(raw, 11.0 + index * 0.05)
        self.assertEqual([short, *frames], link.output)
        self.assertEqual(1, metrics.snapshot()["rtcm_epoch_gate_frames_unparsed"])

    def test_msm_of_a_finished_epoch_is_dropped(self):
        link, metrics = established()
        frames = link.epoch(START + 1000, 11.0)
        link.send(frames[2], 11.2)
        self.assertEqual(frames, link.output)
        values = metrics.snapshot()
        self.assertEqual(1, values["rtcm_epoch_gate_frames_late"])
        self.assertEqual(1, values["rtcm_epoch_gate_frames_dropped"])


class IncompleteEpochTest(unittest.TestCase):
    def assert_dropped(self, metrics, reason, epochs=1):
        values = metrics.snapshot()
        self.assertEqual(epochs, values.get(f"rtcm_epoch_gate_epochs_dropped_{reason}"))

    def test_lost_middle_constellation_drops_the_epoch(self):
        link, metrics = established()
        link.epoch(START + 1000, 11.0, lost={1})
        self.assertEqual([], link.output)
        self.assert_dropped(metrics, "gap")
        self.assertEqual(3, metrics.snapshot()["rtcm_epoch_gate_frames_dropped"])
        # The next whole epoch goes through.
        frames = link.epoch(START + 2000, 12.0)
        self.assertEqual(frames, link.output)

    def test_lost_second_msm_of_a_constellation_is_a_gap(self):
        # With MSM4 and MSM7 both sent, losing GPS MSM7 leaves GPS present:
        # only the hole in the IDs shows that the epoch is short.
        link, metrics = established()
        both = (1074, 1077, 1084, 1094, 1124)
        link.epoch(START + 1000, 11.0, types=both, lost={1})
        self.assertEqual([], link.output)
        self.assert_dropped(metrics, "gap")
        frames = link.epoch(START + 2000, 12.0, types=both)
        self.assertEqual(frames, link.output)

    def test_missing_constellation_without_a_hole_in_the_ids(self):
        # Dropped by the base before numbering: only the expected set sees it.
        link, metrics = established()
        link.epoch(START + 1000, 11.0, skipped={1})
        self.assertEqual([], link.output)
        self.assert_dropped(metrics, "missing_constellation")

    def test_lost_first_msm_is_caught_by_the_expected_set(self):
        link, metrics = established()
        link.epoch(START + 1000, 11.0, lost={0})
        self.assertEqual([], link.output)
        self.assert_dropped(metrics, "missing_constellation")

    def test_hole_before_a_whole_epoch_does_not_drop_it(self):
        link, _ = established()
        link.send(plain_frame(1005, 25), 10.9, lost=True)
        frames = link.epoch(START + 1000, 11.0)
        self.assertEqual(frames, link.output)

    def test_lost_end_mark_then_a_newer_epoch(self):
        link, metrics = established()
        link.epoch(START + 1000, 11.0, lost={3})
        self.assertEqual(3, metrics.snapshot()["rtcm_epoch_gate_held_frames"])
        frames = link.epoch(START + 2000, 12.0)
        self.assertEqual(frames, link.output)
        self.assert_dropped(metrics, "next_epoch")

    def test_lost_end_mark_times_out_at_the_link_ttl(self):
        link, metrics = established()
        frames = link.epoch(START + 1000, 11.0, lost={3})
        source_at = 11.0 - 0.040  # received at 11.0 with a source age of 40 ms
        link.gate.poll(source_at + TTL_S - 0.001)
        self.assertEqual(3, metrics.snapshot()["rtcm_epoch_gate_held_frames"])
        link.gate.poll(source_at + TTL_S)
        self.assertEqual(0, metrics.snapshot()["rtcm_epoch_gate_held_frames"])
        self.assert_dropped(metrics, "timeout")
        # An end mark that arrives after all is not released on its own.
        link.gate.push(
            frames[3],
            11.2,
            source_age_ms=40,
            session=SESSION,
            message_id=link.message_id,
        )
        self.assertEqual([], link.output)
        self.assertEqual(1, metrics.snapshot()["rtcm_epoch_gate_frames_late"])

    def test_end_mark_too_late_for_the_oldest_frame_is_stale(self):
        link, metrics = established()
        frames = epoch_frames(START + 1000)
        link.send(frames[0], 11.0, age_ms=900)
        link.send(frames[1], 11.05)
        link.send(frames[2], 11.08)
        self.assertEqual([], link.output)
        # 900 ms + 100 ms after its receipt the first frame is 1 s old.
        link.send(frames[3], 11.1, age_ms=10)
        self.assertEqual([], link.output)
        self.assert_dropped(metrics, "stale")

    def test_frame_just_inside_the_ttl_is_released(self):
        link, _ = established()
        frames = epoch_frames(START + 1000)
        link.send(frames[0], 11.0, age_ms=900)
        for index, raw in enumerate(frames[1:], 1):
            link.send(raw, 11.0 + index * 0.033)
        self.assertEqual(frames, link.output)

    def test_station_change_ends_the_held_epoch(self):
        link, metrics = established()
        link.epoch(START + 1000, 11.0, lost={3})
        frames = link.epoch(START + 1000, 11.3, station=8)
        self.assertEqual(frames, link.output)
        self.assert_dropped(metrics, "next_epoch")

    def test_base_session_change_inside_an_epoch_is_a_gap(self):
        link, metrics = established()
        frames = epoch_frames(START + 1000)
        link.send(frames[0], 11.0)
        link.send(frames[1], 11.05)
        link.session, link.message_id = SESSION + 1, 0
        link.send(frames[2], 11.1)
        link.send(frames[3], 11.15)
        self.assertEqual([], link.output)
        self.assert_dropped(metrics, "gap")

    def test_command_sent_between_fragments_is_not_a_gap(self):
        # The base may send a command between two fragments of a frame: the
        # command's (higher) ID then arrives before the frame completes.
        link, _ = established()
        frames = epoch_frames(START + 1000)
        link.send(frames[0], 11.0)
        link.message_id += 1
        command_id = link.message_id + 1
        link.gate.note_frame(SESSION, command_id)
        link.gate.push(
            frames[1],
            11.05,
            source_age_ms=40,
            session=SESSION,
            message_id=link.message_id,
        )
        link.message_id += 1
        link.send(frames[2], 11.1)
        link.send(frames[3], 11.15)
        self.assertEqual(frames, link.output)

    def test_lost_command_inside_an_epoch_drops_it(self):
        # A hole cannot say what was lost; the gate errs towards dropping.
        link, metrics = established()
        frames = epoch_frames(START + 1000)
        link.send(frames[0], 11.0)
        link.command(lost=True)
        for index, raw in enumerate(frames[1:], 1):
            link.send(raw, 11.0 + index * 0.05)
        self.assertEqual([], link.output)
        self.assert_dropped(metrics, "gap")


class ExpectedConstellationsTest(unittest.TestCase):
    def test_bootstrap_from_the_first_whole_epoch(self):
        metrics = Metrics()
        link = Downlink(EpochGate(metrics))
        link.send(plain_frame(1005, 25), 9.9)
        frames = link.epoch(START, 10.0)
        self.assertEqual([plain_frame(1005, 25), *frames], link.output)
        self.assertEqual(CONSTELLATIONS, link.gate.expected)
        self.assertTrue(link.gate.established)

    def test_without_history_a_possible_leading_loss_waits(self):
        metrics = Metrics()
        link = Downlink(EpochGate(metrics))
        # Nothing received before the first MSM: a lost leading GPS frame
        # cannot be ruled out, so the first epoch is not released.
        link.message_id = 40
        link.epoch(START, 10.0)
        self.assertEqual([], link.output)
        self.assertEqual(
            1, metrics.snapshot()["rtcm_epoch_gate_epochs_dropped_startup"]
        )
        self.assertFalse(link.gate.established)
        frames = link.epoch(START + 1000, 11.0)
        self.assertEqual(frames, link.output)
        self.assertTrue(link.gate.established)

    def test_without_history_the_first_epoch_seen_short_waits(self):
        metrics = Metrics()
        link = Downlink(EpochGate(metrics))
        link.message_id = 40
        link.epoch(START, 10.0, lost={0})  # GPS lost: not yet known
        self.assertEqual({"GLONASS", "Galileo", "BeiDou"}, link.gate.expected)
        self.assertEqual([], link.output)
        frames = link.epoch(START + 1000, 11.0)
        self.assertEqual(frames, link.output)
        self.assertEqual(CONSTELLATIONS, link.gate.expected)

    def test_adapts_when_the_base_stops_sending_a_constellation(self):
        link, metrics = established()
        three = (1074, 1094, 1124)
        released = []
        for n in range(1, 9):
            before = len(link.output)
            link.epoch(START + 1000 * n, 10.0 + n, types=three)
            released.append(len(link.output) > before)
        dropped = REMOVE_AFTER_EPOCHS - 1
        self.assertEqual([False] * dropped + [True] * (8 - dropped), released)
        self.assertEqual({"GPS", "Galileo", "BeiDou"}, link.gate.expected)
        values = metrics.snapshot()
        self.assertEqual(1, values["rtcm_epoch_gate_constellations_removed"])
        self.assertEqual(
            dropped, values["rtcm_epoch_gate_epochs_dropped_missing_constellation"]
        )

    def test_epochs_with_a_hole_are_no_evidence_of_absence(self):
        link, _ = established()
        three = (1074, 1094, 1124)
        for n in range(1, 30):
            link.send(plain_frame(1005, 25), 9.9 + n, lost=True)
            link.epoch(START + 1000 * n, 10.0 + n, types=three)
        self.assertEqual(CONSTELLATIONS, link.gate.expected)
        self.assertEqual([], link.output)

    def test_a_constellation_the_base_adds_is_expected_at_once(self):
        link, _ = established()
        five = (1074, 1084, 1094, 1114, 1124)
        frames = link.epoch(START + 1000, 11.0, types=five)
        self.assertEqual(frames, link.output)
        self.assertIn("QZSS", link.gate.expected)
        link.output.clear()
        link.epoch(START + 2000, 12.0, skipped={3}, types=five)
        self.assertEqual([], link.output)

    def test_an_empty_msm_does_not_count_as_a_constellation(self):
        # The base filter's end mark replaces a dropped BeiDou MSM with an
        # empty one in some epochs and clears Galileo's bit in others.
        link, metrics = established()
        link.gate.expected = {"GPS", "Galileo"}
        for n in range(1, 11):
            if n % 2:
                frames = link.epoch(
                    START + 1000 * n, 10 + n, types=(1074, 1094, 1124), empty={1124}
                )
            else:
                frames = link.epoch(START + 1000 * n, 10 + n, types=(1074, 1094))
            self.assertEqual(frames, link.output[-len(frames) :])
        self.assertEqual({"GPS", "Galileo"}, link.gate.expected)
        self.assertNotIn("rtcm_epoch_gate_epochs_dropped", metrics.snapshot())

    def test_random_link_loss_never_removes_a_constellation(self):
        rng = random.Random(30)
        link, metrics = established()
        complete_sent = 0
        heard = 1  # the whole epoch established() sent
        for n in range(1, 3001):
            if n % 10 == 0:
                link.send(plain_frame(1005, 25), 9.9 + n, lost=rng.random() < 0.3)
            lost = {i for i in range(4) if rng.random() < 0.3}
            link.epoch(START + 1000 * n, 10.0 + n, lost=lost)
            complete_sent += not lost
            heard += len(lost) < 4
            self.assertEqual(CONSTELLATIONS, link.gate.expected, n)
        link.gate.poll(3100.0)
        values = metrics.snapshot()
        self.assertNotIn("rtcm_epoch_gate_constellations_removed", values)
        groups = msm_groups(link.output)
        self.assertEqual(complete_sent, len(groups))
        for epoch, frames in groups:
            tow = START + 1000 * round((epoch[1] - START % 86_400_000) / 1000)
            self.assertEqual(epoch_frames(tow), frames)
        self.assertEqual(
            heard,
            values["rtcm_epoch_gate_epochs_released"]
            + values["rtcm_epoch_gate_epochs_dropped"],
        )

    def test_loss_invisible_to_the_ids_rarely_removes_a_constellation(self):
        # 30 % of each MSM dropped by the base before it is numbered: no hole
        # shows, so only the expected set protects the output.
        rng = random.Random(31)
        link, metrics = established()
        partial = released = 0
        epochs = 3000
        for n in range(1, epochs + 1):
            skipped = {i for i in range(4) if rng.random() < 0.3}
            before = len(link.output)
            link.epoch(START + 1000 * n, 10.0 + n, skipped=skipped)
            if len(link.output) > before:
                released += 1
                partial += len(link.output) - before < 4
        removed = metrics.snapshot().get("rtcm_epoch_gate_constellations_removed", 0)
        # About 0.7 x 0.3^5 per gap-free epoch and constellation (three can
        # be removed): of the order of ten in 3000 epochs.
        self.assertLess(removed, 0.01 * epochs)
        self.assertLess(partial, 0.01 * released)
        self.assertGreater(released, 0.15 * epochs)


class ThinnedStreamTest(unittest.TestCase):
    def run_filtered(self, config, epochs=60):
        flt = RtcmFilter(config)
        link = Downlink(EpochGate(Metrics()))
        sent = []
        for n in range(epochs):
            tow = START + 1000 * n
            source = [RtcmFrame(f.raw, f.message_type, 10.0 + n) for f in burst(tow)]
            for index, frame in enumerate(flt.apply(source)):
                sent.append(frame.raw)
                link.send(frame.raw, 10.0 + n + 0.05 * index)
        return sent, link

    def test_thinned_base_streams_pass_whole(self):
        cases = {
            "every 3rd epoch": {"epoch_interval_s": 3},
            "every 5th epoch": {"epoch_interval_s": 5},
            "GPS + Galileo": {"constellations": frozenset({"GPS", "Galileo"})},
            "GPS + Galileo every 5th": {
                "epoch_interval_s": 5,
                "constellations": frozenset({"GPS", "Galileo"}),
            },
        }
        for name, options in cases.items():
            with self.subTest(name):
                sent, link = self.run_filtered(FilterConfig("msm4", **options))
                self.assertTrue(sent)
                # The first epoch has no frame before it to rule out a loss.
                first = len(msm_groups(sent)[0][1])
                self.assertEqual(sent[first:], link.output)
                values = link.gate.metrics.snapshot()
                self.assertEqual(1, values["rtcm_epoch_gate_epochs_dropped"])
                self.assertEqual(1, values["rtcm_epoch_gate_epochs_dropped_startup"])


class MetricsTest(unittest.TestCase):
    def test_counters_gauges_detail_and_hold_latency(self):
        link, metrics = established()
        link.epoch(START + 1000, 11.0, spacing=0.1)
        link.epoch(START + 2000, 12.0, lost={2})
        link.epoch(START + 3000, 13.0, lost={3})
        link.gate.poll(14.5)
        values = metrics.snapshot()
        self.assertEqual(2, values["rtcm_epoch_gate_epochs_released"])
        self.assertEqual(8, values["rtcm_epoch_gate_frames_released"])
        self.assertEqual(2, values["rtcm_epoch_gate_epochs_dropped"])
        self.assertEqual(1, values["rtcm_epoch_gate_epochs_dropped_gap"])
        self.assertEqual(1, values["rtcm_epoch_gate_epochs_dropped_timeout"])
        self.assertEqual(6, values["rtcm_epoch_gate_frames_dropped"])
        self.assertEqual(150 + 300, values["rtcm_epoch_gate_hold_ms_total"])
        self.assertEqual(300, values["rtcm_epoch_gate_hold_last_ms"])
        self.assertEqual(300, values["rtcm_epoch_gate_hold_max_ms"])
        self.assertEqual(4, values["rtcm_epoch_gate_expected_constellations"])
        self.assertEqual(4, values["rtcm_epoch_gate_constellations_added"])
        self.assertEqual(0, values["rtcm_epoch_gate_held_frames"])
        detail = metrics.health_extras()[0]["rtcm_epoch_gate"]
        self.assertEqual(
            {
                "expected_constellations": ["BeiDou", "GLONASS", "GPS", "Galileo"],
                "established": True,
            },
            detail,
        )

    def test_blocking_warning_after_a_run_of_drops(self):
        link, metrics = established()
        for n in range(1, BLOCKING_AFTER_EPOCHS + 1):
            self.assertNotIn("rtcm_epoch_gate_blocking", metrics.health_extras()[1])
            link.epoch(START + 1000 * n, 10.0 + n, lost={1})
        warning = metrics.health_extras()[1]["rtcm_epoch_gate_blocking"]
        self.assertIn(f"last {BLOCKING_AFTER_EPOCHS} MSM epochs", warning)
        self.assertIn(f"gap {BLOCKING_AFTER_EPOCHS}", warning)
        link.epoch(START + 1000 * (BLOCKING_AFTER_EPOCHS + 1), 40.0)
        self.assertNotIn("rtcm_epoch_gate_blocking", metrics.health_extras()[1])


class FakeTransport:
    session = 200
    connected = True

    def __init__(self, events=()):
        self.events = list(events)

    def tick(self, **_):
        events, self.events = self.events, []
        return events


class WindowControl:
    """The parts of ``RobotControl`` the robot service calls, with a real window."""

    idle = True

    def __init__(self):
        self.window = UplinkWindow()
        self.frames = []

    def on_radio_packet(self, now, size):
        self.window.on_base_packet(now, size)

    def on_frame(self, frame, now):
        return False

    def on_rtcm_frame(self, raw, now):
        self.frames.append(raw)
        self.window.on_rtcm_frame(raw, now)

    def poll(self, now):
        return None


def fragments(frames, session=SESSION, first_id=1):
    return [
        application.encode(fragment)
        for index, raw in enumerate(frames)
        for fragment in application.fragment(raw, session, first_id + index, 40)
    ]


class RobotServiceGateTest(unittest.TestCase):
    def run_steps(self, payload_steps, gate, control=None):
        metrics, output = Metrics(), CaptureOutput()
        transport = FakeTransport()
        robot = RobotService(
            transport,
            output,
            metrics,
            control=control,
            epoch_gate=EpochGate(metrics) if gate else None,
        )
        published = []
        for step, payloads in enumerate(payload_steps):
            transport.events = list(payloads)
            robot.step(now=10.0 + 0.01 * step)
            published.append(list(output.frames))
            output.frames.clear()
        return published, metrics.snapshot()

    def test_disabled_gate_publishes_every_frame_as_it_completes(self):
        rng = random.Random(5)
        frames = [plain_frame(1005, 25)]
        for n in range(20):
            frames += [
                raw
                for raw in epoch_frames(START + 1000 * n)
                + [application.synthetic_rtcm(1077, 300, n)]
            ]
        payloads = [p for p in fragments(frames) if rng.random() > 0.2]
        steps = [[p] for p in payloads]
        published, values = self.run_steps(steps, gate=False)
        reassembler = application.Reassembler()
        expected = []
        for step, payload in enumerate(payloads):
            raw = reassembler.add(application.decode(payload), 10.0 + 0.01 * step)
            expected.append([] if raw is None else [raw])
        self.assertEqual(expected, published)
        self.assertEqual(0, values["rtcm_epoch_gate_enabled"])
        self.assertFalse(
            [
                k
                for k in values
                if k.startswith("rtcm_epoch_gate_") and k != "rtcm_epoch_gate_enabled"
            ]
        )

    def test_enabled_gate_holds_until_the_end_mark(self):
        frames = [plain_frame(1005, 25), *epoch_frames(START)]
        published, values = self.run_steps([[p] for p in fragments(frames)], gate=True)
        self.assertEqual([[frames[0]], [], [], [], frames[1:]], published)
        self.assertEqual(1, values["rtcm_epoch_gate_enabled"])
        self.assertEqual(5, values["rtcm_frames_delivered"])
        self.assertEqual(sum(map(len, frames)), values["rtcm_output_bytes"])

    def test_uplink_window_sees_every_frame_on_arrival(self):
        # The window follows the base's bursts on air: it opens on the end
        # mark whether the gate releases the epoch or drops it.
        frames = [plain_frame(1005, 25), *epoch_frames(START)]
        payloads = fragments(frames)
        del payloads[2]  # GLONASS lost: the gate drops the epoch
        control = WindowControl()
        published, values = self.run_steps(
            [[p] for p in payloads], gate=True, control=control
        )
        self.assertEqual([frames[0]], [raw for step in published for raw in step])
        self.assertEqual([frames[0], frames[1], frames[3], frames[4]], control.frames)
        self.assertEqual(10.0 + 0.01 * (len(payloads) - 1), control.window.burst_end_at)
        self.assertTrue(control.window.is_open(control.window.burst_end_at, 60))
        self.assertEqual(1, values["rtcm_epoch_gate_epochs_dropped_gap"])


class RobotWiringTest(unittest.TestCase):
    def built_gate(self, enabled):
        config = ServiceConfig(
            "robot",
            ModemConfig("/dev/serial/by-id/test"),
            rtcm_output={"type": "tcp", "bind": "127.0.0.1", "port": 2233},
            epoch_gate=enabled,
        )
        with (
            mock.patch.object(service_module, "TcpRtcmOutput"),
            mock.patch.object(service_module, "ModemTransport"),
            mock.patch.object(service_module, "RobotService") as robot,
        ):
            service_module._run_robot(config, Metrics(), [True])
        return robot.call_args.kwargs["epoch_gate"]

    def test_the_robot_service_gates_unless_configured_off(self):
        self.assertTrue(ServiceConfig("robot", ModemConfig("x")).epoch_gate)
        self.assertIsInstance(self.built_gate(True), EpochGate)
        with self.assertLogs(service_module.LOG, "WARNING"):
            self.assertIsNone(self.built_gate(False))


class LossyRadio(SimulatedRadio):
    """``SimulatedRadio`` that loses each packet with a seeded probability."""

    def __init__(self, loss, seed):
        super().__init__()
        self.loss, self.rng = loss, random.Random(seed)

    def transmit(self, sender, sequence, payload):
        if self.rng.random() < self.loss:
            sender.outcomes.append((sequence, True))
            return
        super().transmit(sender, sequence, payload)


#: Twelve satellites on two signals: about 200-byte MSM4s, two fragments each.
CELLS12 = tuple((sat, sig) for sat in range(1, 13) for sig in (2, 10))


class EndToEndTest(unittest.TestCase):
    """Real base and robot services over a simulated lossy radio."""

    def run_link(
        self, *, gate, loss, seed=7, epochs=150, config=None, one_by_one=False
    ):
        radio = LossyRadio(loss, seed)
        base_transport = SimulatedTransport(radio, SESSION)
        robot_transport = SimulatedTransport(radio, 200)
        radio.connect(base_transport, robot_transport)
        base = BaseService(
            ServiceConfig(
                "base",
                ModemConfig("/dev/serial/by-id/test"),
                rtcm_filter=config or FilterConfig("msm4"),
            ),
            base_transport,
            Metrics(),
        )
        metrics, output = Metrics(), CaptureOutput()
        robot = RobotService(
            robot_transport,
            output,
            metrics,
            epoch_gate=EpochGate(metrics) if gate else None,
        )

        def drain(now):
            for _ in range(20000):
                base.step(now)
                robot.step(now)
                now += 0.0005
                if base.idle and not robot_transport.events:
                    return now
            self.fail("pipeline did not drain")

        now = 10.0
        for n in range(epochs):
            frames = [f.raw for f in burst(START + 1000 * n, cells=CELLS12)]
            if n % 10 == 0:
                frames.insert(0, plain_frame(1005, 25, n))
            for raw in frames:
                base.ingest(raw, now=now)
                if one_by_one:
                    now = drain(now)
            now = drain(now) + 1.0
        robot.step(now + 2.0)
        return output.frames, metrics.snapshot()

    def test_only_complete_epochs_reach_the_output_under_fragment_loss(self):
        ungated, _ = self.run_link(gate=False, loss=0.15)
        gated, values = self.run_link(gate=True, loss=0.15)
        source = {
            n: [f.raw for f in burst(START + 1000 * n, cells=CELLS12)]
            for n in range(150)
        }
        by_key = {key(frames[0]): frames for frames in source.values()}
        ungated_groups = msm_groups(ungated)
        whole = [k for k, frames in ungated_groups if frames == by_key[k]]
        partial = [k for k, frames in ungated_groups if frames != by_key[k]]
        # The loss was real: some epochs arrived whole, many did not.
        self.assertGreater(len(whole), 20)
        self.assertGreater(len(partial), 50)
        gated_groups = msm_groups(gated)
        for epoch, frames in gated_groups:
            self.assertEqual(by_key[epoch], frames)
        startup = values.get("rtcm_epoch_gate_epochs_dropped_startup", 0)
        self.assertEqual(
            whole[startup:] if startup else whole, [k for k, _ in gated_groups]
        )
        self.assertLessEqual(startup, 1)
        # Other messages pass the gate exactly as before.
        self.assertEqual(
            [raw for raw in ungated if key(raw) is None],
            [raw for raw in gated if key(raw) is None],
        )
        self.assertEqual(
            len(whole) - startup, values["rtcm_epoch_gate_epochs_released"]
        )
        self.assertNotIn("rtcm_epoch_gate_constellations_removed", values)

    def test_thinned_streams_pass_whole_without_loss(self):
        configs = {
            "every 3rd epoch": FilterConfig("msm4", epoch_interval_s=3),
            "every 5th, GPS + Galileo": FilterConfig(
                "msm4", epoch_interval_s=5, constellations=frozenset({"GPS", "Galileo"})
            ),
        }
        for name, config in configs.items():
            for one_by_one in (False, True):
                with self.subTest(name, one_by_one=one_by_one):
                    ungated, _ = self.run_link(
                        gate=False,
                        loss=0.0,
                        epochs=40,
                        config=config,
                        one_by_one=one_by_one,
                    )
                    gated, values = self.run_link(
                        gate=True,
                        loss=0.0,
                        epochs=40,
                        config=config,
                        one_by_one=one_by_one,
                    )
                    self.assertEqual(ungated, gated)
                    self.assertNotIn("rtcm_epoch_gate_epochs_dropped", values)
                    self.assertGreater(values["rtcm_epoch_gate_epochs_released"], 7)


if __name__ == "__main__":
    unittest.main()
