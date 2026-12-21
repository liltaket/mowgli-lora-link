"""Epoch decimation and content thinning in the base RTCM filter."""

import json
import random
import unittest
from itertools import pairwise

from host.mowgli_lora.config import ModemConfig, ServiceConfig
from host.mowgli_lora.metrics import Metrics, health_for_role
from host.mowgli_lora.robot_control import msm_multiple_message_bit
from host.mowgli_lora.rtcm import (
    EpochTracker,
    RtcmFrame,
    gps_time_of_day_ms,
    parse_msm_header,
)
from host.mowgli_lora.rtcm_filter import (
    FilterConfig,
    IngressProcessor,
    RtcmFilter,
    TypeOverride,
)
from host.mowgli_lora.service import BaseService

from .rtcm_builders import (
    DAY_MS,
    WEEK_MS,
    decode_msm,
    epoch_field,
    msm_frame,
    observation_frame,
    plain_frame,
)

MSM4 = (1074, 1084, 1094, 1124)
MSM7 = (1077, 1087, 1097, 1127)
#: Three satellites with signals 2 and 10; satellite 3 is the weakest.
CELLS = ((1, 2), (1, 10), (2, 2), (2, 10), (3, 2), (3, 10))
VALUES = {cell: {"cnr": {1: 48, 2: 44, 3: 30}[cell[0]]} for cell in CELLS}
START = 100_000_000  # a multiple of 2 s, 5 s and 10 s within the GPS week


def make(raw: bytes, at: float) -> RtcmFrame:
    return RtcmFrame(raw, int.from_bytes(raw[3:5], "big") >> 4, at)


def burst(tow_ms, types=MSM4, *, at=None, cells=CELLS, values=VALUES, **header):
    """One receiver epoch: only the last MSM clears the multiple-message bit."""
    at = tow_ms / 1000 if at is None else at
    return [
        make(
            observation_frame(
                typ,
                cells,
                values=values,
                seed=tow_ms,
                epoch_raw=epoch_field(typ, tow_ms),
                multiple_message=int(index < len(types) - 1),
                **header,
            ),
            at,
        )
        for index, typ in enumerate(types)
    ]


def msm4(**options) -> FilterConfig:
    return FilterConfig("msm4", **options)


def types_of(frames):
    return [frame.message_type for frame in frames]


class GpsTimeTest(unittest.TestCase):
    def test_every_time_scale_gives_the_same_instant(self):
        # Tuesday 08:42:17 GPS: GLONASS time is 3 h - 18 s ahead, BeiDou 14 s
        # behind, the others equal.
        epochs = {
            1074: 204_137_000,
            1084: (2 << 27) | 42_119_000,
            1094: 204_137_000,
            1104: 204_137_000,
            1114: 204_137_000,
            1124: 204_123_000,
            1134: 204_137_000,
        }
        for message_type, field in epochs.items():
            header = parse_msm_header(msm_frame(message_type, epoch_raw=field))
            self.assertEqual(31_337_000, gps_time_of_day_ms(header), message_type)

    def test_unknown_glonass_day_still_places_the_epoch(self):
        header = parse_msm_header(msm_frame(1084, epoch_raw=(7 << 27) | 42_119_000))
        self.assertEqual(31_337_000, gps_time_of_day_ms(header))


class DecimationTest(unittest.TestCase):
    def forwarded_epochs(self, interval, tows):
        flt = RtcmFilter(msm4(epoch_interval_s=interval))
        kept = {}
        for index, tow in enumerate(tows):
            frames = burst(tow, at=float(index))
            out = flt.apply(frames)
            if out:
                # All constellations together, as the original frames.
                self.assertEqual(list(map(id, frames)), list(map(id, out)), tow)
                kept[tow] = out
        return list(kept)

    def test_whole_epochs_on_the_gnss_grid(self):
        tows = [START + 1000 * n for n in range(60)]
        for interval in (1, 2, 3, 5):
            with self.subTest(interval=interval):
                self.assertEqual(
                    [t for t in tows if t % (interval * 1000) == 0],
                    self.forwarded_epochs(interval, tows),
                )

    def test_spacing_stays_even_across_day_and_week_ends(self):
        glonass_midnight = 3 * DAY_MS - 3 * 3_600_000 + 18_000
        for name, boundary in (
            ("week", WEEK_MS),
            ("GPS day", 2 * DAY_MS),
            ("GLONASS day", glonass_midnight),
            ("BeiDou week", 14_000),
        ):
            tows = [(boundary + 1000 * n) % WEEK_MS for n in range(-20, 21)]
            for interval in (2, 3, 5):
                with self.subTest(boundary=name, interval=interval):
                    kept = self.forwarded_epochs(interval, tows)
                    self.assertGreater(len(kept), 6)
                    steps = {(b - a) % WEEK_MS for a, b in pairwise(kept)}
                    self.assertEqual({interval * 1000}, steps)

    def test_epochs_a_few_milliseconds_off_the_second_are_on_the_grid(self):
        # A receiver may stamp every epoch 1 ms after the whole second.
        for offset, kept in (
            (1, True),
            (-1, True),
            (10, True),
            (-10, True),
            (11, False),
            (-11, False),
            (500, False),
        ):
            with self.subTest(offset=offset):
                flt = RtcmFilter(msm4(epoch_interval_s=5))
                out = flt.apply(burst(START + offset))
                self.assertEqual(4 if kept else 0, len(out))

    def test_receive_time_does_not_move_the_grid(self):
        flt = RtcmFilter(msm4(epoch_interval_s=5))
        rng = random.Random(1)
        for n in range(100):
            tow = START + 1000 * n
            out = flt.apply(burst(tow, at=n + rng.uniform(-0.4, 0.4)))
            self.assertEqual(4 if n % 5 == 0 else 0, len(out), n)

    def test_random_streams_keep_exactly_the_grid_epochs(self):
        for seed in range(30):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                interval = rng.choice((0.2, 0.5, 1, 2, 3, 4, 5, 10))
                flt = RtcmFilter(msm4(epoch_interval_s=interval))
                for n in range(60):
                    tow = rng.randrange(WEEK_MS // 100) * 100
                    on_grid = tow % round(interval * 1000) == 0
                    out = flt.apply(burst(tow, at=float(n)))
                    self.assertEqual(4 if on_grid else 0, len(out), (tow, interval))

    def test_other_messages_keep_their_own_interval(self):
        flt = RtcmFilter(msm4(epoch_interval_s=3))
        raw = plain_frame(1005, 25)
        sent = [n for n in range(35) if flt.decide(make(raw, 1.0 + n)).forward]
        self.assertEqual([0, 10, 20, 30], sent)

    def test_msm_without_a_readable_header_follows_the_rules_only(self):
        flt = RtcmFilter(msm4(epoch_interval_s=5, max_satellites={"GPS": 1}))
        raw = plain_frame(1074, 20)
        decision = flt.decide(make(raw, 1.0))
        self.assertTrue(decision.forward)
        self.assertIs(raw, decision.frame.raw)

    def test_fallback_stays_in_use_between_the_epochs_of_a_sparse_grid(self):
        flt = RtcmFilter(msm4(epoch_interval_s=10))
        for n in range(40):
            flt.apply(burst(START + 1000 * n, (1077,)))
            if n >= 10:
                now = START / 1000 + n
                self.assertEqual(["GPS"], flt.fallback_constellations(now), n)
        self.assertEqual(1, flt.switches)


class ContentThinningTest(unittest.TestCase):
    def test_no_options_leaves_every_frame_alone(self):
        frames = burst(START)
        self.assertEqual(
            list(map(id, frames)), list(map(id, RtcmFilter(msm4()).apply(frames)))
        )

    def test_dropped_constellation_that_does_not_end_the_epoch(self):
        flt = RtcmFilter(msm4(constellations=frozenset({"GPS", "Galileo", "BeiDou"})))
        frames = burst(START)
        decisions = [flt.decide(frame) for frame in frames]
        self.assertEqual(
            ["forwarded", "constellation", "forwarded", "forwarded"],
            [d.reason for d in decisions],
        )
        self.assertIs(frames[3], decisions[3].frame)

    def test_dropped_constellation_that_ends_the_epoch_leaves_the_mark(self):
        flt = RtcmFilter(msm4(constellations=frozenset({"GPS", "Galileo"})))
        tracker = EpochTracker()
        for n in range(3):
            frames = burst(START + 1000 * n)
            out = flt.apply(frames)
            self.assertEqual([1074, 1094, 1124], types_of(out))
            self.assertIs(frames[0], out[0])
            self.assertIs(frames[2], out[1])
            mark = decode_msm(out[2].raw)
            self.assertEqual(decode_msm(frames[3].raw)["header"], mark["header"])
            self.assertEqual([], mark["satellites"])
            self.assertEqual(0, msm_multiple_message_bit(out[2].raw))
            closed = [burst_ for f in out for burst_ in tracker.observe(f)]
            self.assertEqual(["mmb"], [b.closed_by for b in closed])

    def test_no_mark_without_a_forwarded_frame_of_the_same_epoch(self):
        flt = RtcmFilter(msm4(constellations=frozenset({"GPS"})))
        # An epoch without GPS: nothing of it went out, so nothing to close.
        self.assertEqual([], flt.apply(burst(START, (1084, 1124))))
        # GPS alone clears its own bit; a later lone BeiDou epoch adds nothing.
        self.assertEqual([1074], types_of(flt.apply(burst(START + 1000, (1074,)))))
        self.assertEqual([], flt.apply(burst(START + 2000, (1124,))))
        # A lost end-of-epoch MSM must not give the next epoch a mark.
        flt.apply(burst(START + 3000)[:1])
        self.assertEqual([], flt.apply(burst(START + 4000, (1124,))))

    def test_signals_and_caps_rewrite_only_what_they_remove(self):
        flt = RtcmFilter(
            msm4(
                signals={"GPS": frozenset({2})},
                max_satellites={"GPS": 2, "Galileo": 2},
            )
        )
        frames = burst(START)
        decisions = [flt.decide(frame) for frame in frames]
        gps, glonass, galileo, beidou = (d.frame for d in decisions)
        self.assertIs(frames[1], glonass)
        self.assertIs(frames[3], beidou)
        for before, after, cells in (
            (frames[0], gps, [(1, 2), (2, 2)]),
            (frames[2], galileo, [(1, 2), (1, 10), (2, 2), (2, 10)]),
        ):
            old, new = decode_msm(before.raw), decode_msm(after.raw)
            self.assertEqual(old["header"], new["header"])
            self.assertEqual(cells, list(new["cells"]))
            for cell in cells:
                self.assertEqual(old["cells"][cell], new["cells"][cell])
        self.assertEqual(
            [(1, 4), (0, 0), (1, 2), (0, 0)],
            [(d.removed_satellites, d.removed_cells) for d in decisions],
        )

    def test_constellation_left_without_a_wanted_signal(self):
        flt = RtcmFilter(
            msm4(signals={"GPS": frozenset({23}), "BeiDou": frozenset({14})})
        )
        frames = burst(START)
        decisions = [flt.decide(frame) for frame in frames]
        self.assertEqual(
            ["empty", "forwarded", "forwarded", "epoch_end"],
            [d.reason for d in decisions],
        )
        self.assertEqual(6, decisions[3].removed_cells)
        self.assertEqual({}, decode_msm(decisions[3].frame.raw)["cells"])

    def test_a_dropped_msm7_duplicate_that_ends_the_epoch_leaves_the_mark(self):
        flt = RtcmFilter(msm4(max_satellites={"GPS": 12}))
        out = flt.apply(burst(START, (1074, 1084, 1077, 1087)))
        self.assertEqual([1074, 1084, 1087], types_of(out))
        self.assertEqual(0, msm_multiple_message_bit(out[-1].raw))

    def test_the_preset_alone_keeps_the_mark_of_a_dropped_last_msm(self):
        # MSM7 after the MSM4s (standby while MSM4 is live) or a QZSS MSM
        # (not forwarded by the preset) can carry the receiver's end mark.
        for last in ((1077, 1127), (1114,)):
            with self.subTest(last=last):
                flt = RtcmFilter(msm4())
                frames = burst(START, (*MSM4, *last))
                out = flt.apply(frames)
                self.assertEqual([*MSM4, last[-1]], types_of(out))
                self.assertEqual(list(map(id, frames[:4])), list(map(id, out[:4])))
                self.assertEqual([], decode_msm(out[-1].raw)["satellites"])
                self.assertEqual(
                    [1, 1, 1, 1, 0], [msm_multiple_message_bit(f.raw) for f in out]
                )

    def test_the_preset_alone_clears_the_bit_on_a_queued_frame(self):
        metrics = Metrics()
        processor = IngressProcessor(msm4(), metrics)
        queued = []
        for frame in burst(START, (*MSM4, 1077, 1127)):
            if (out := processor.admit(frame, queued)) is not None:
                queued.append(out)
        self.assertEqual(list(MSM4), types_of(queued))
        self.assertEqual(
            [1, 1, 1, 0], [msm_multiple_message_bit(f.raw) for f in queued]
        )
        self.assertEqual(1, metrics.snapshot()["rtcm_filter_epoch_end_bits_cleared"])

    def test_msm7_fallback_is_thinned_too(self):
        flt = RtcmFilter(msm4(msm7_fallback_after_s=1e-3, max_satellites={"GPS": 1}))
        out = [f for n in range(3) for f in flt.apply(burst(START + 1000 * n, (1077,)))]
        self.assertEqual([1077, 1077], types_of(out))
        self.assertEqual([1], decode_msm(out[0].raw)["satellites"])

    def test_frames_that_cannot_be_rewritten_pass_unchanged(self):
        config = msm4(
            types={1075: TypeOverride(action="forward")},
            max_satellites={"GPS": 1},
        )
        flt = RtcmFilter(config)
        raw = msm_frame(1075)
        decision = flt.decide(make(raw, 1.0))
        self.assertTrue(decision.forward and decision.unshaped)
        self.assertIs(raw, decision.frame.raw)


ALL_OPTIONS = {
    "epoch_interval_s": 2.0,
    "constellations": frozenset({"GPS", "Galileo"}),
    "signals": {"GPS": frozenset({2}), "Galileo": frozenset({2})},
    "max_satellites": {"GPS": 2, "Galileo": 2},
}


class IngressThinningTest(unittest.TestCase):
    def run_stream(self, processor, tows, *, static=False, types=MSM4):
        """Feed 1 Hz epochs; return (sent frames, seconds reported starved)."""
        sent, starved = [], []
        for n, tow in enumerate(tows):
            frames = burst(tow, types, at=float(n))
            if static:
                frames.insert(0, make(plain_frame(1005, 25), float(n)))
            sent += [out for f in frames if (out := processor.admit(f)) is not None]
            processor.tick(n + 0.5)
            if processor.starved(n + 0.5):
                starved.append(n)
        return sent, starved

    def test_metrics_details_and_returned_frames(self):
        metrics = Metrics()
        processor = IngressProcessor(msm4(**ALL_OPTIONS), metrics)
        sent, starved = self.run_stream(processor, [START + 1000 * n for n in range(8)])
        self.assertEqual([], starved)
        values = metrics.snapshot()
        self.assertEqual(4, values["rtcm_filter_decimated_epochs"])
        self.assertEqual(8, values["rtcm_filter_reencoded_frames"])
        self.assertEqual(4, values["rtcm_filter_epoch_end_frames"])
        # Per kept epoch and constellation: satellite 3, and signal 10 of two.
        self.assertEqual(4 * 2 * 1, values["rtcm_filter_dropped_satellites"])
        self.assertEqual(4 * 2 * 4, values["rtcm_filter_dropped_cells"])
        # 32 source frames: GLONASS always and BeiDou between kept epochs are
        # not wanted; GPS and Galileo of the other epochs are decimated; the
        # rest goes out, BeiDou as the end mark.
        self.assertEqual(12, values["rtcm_filter_dropped_constellation"])
        self.assertEqual(8, values["rtcm_filter_dropped_decimated"])
        self.assertEqual(12, values["rtcm_filter_forwarded_frames"])
        self.assertEqual(
            sum(len(f.raw) for f in sent), values["rtcm_filter_forwarded_bytes"]
        )
        self.assertNotIn("rtcm_filter_unshaped_frames", values)
        detail = json.loads(json.dumps(metrics.health_extras()[0]["rtcm_filter"]))
        self.assertEqual(2.0, detail["epoch_interval_s"])
        self.assertEqual(["GPS", "Galileo"], detail["constellations"])
        self.assertEqual([2], detail["signals"]["GPS"])
        self.assertEqual(2, detail["max_satellites"]["Galileo"])

    def test_a_queued_frame_carries_the_end_mark_instead(self):
        metrics = Metrics()
        processor = IngressProcessor(
            msm4(constellations=frozenset({"GPS", "Galileo"})), metrics
        )
        queued = []
        frames = burst(START)
        for frame in frames:
            if (out := processor.admit(frame, queued)) is not None:
                queued.append(out)
        self.assertEqual([1074, 1094], types_of(queued))
        self.assertIs(frames[0], queued[0])
        self.assertEqual(0, msm_multiple_message_bit(queued[1].raw))
        galileo = decode_msm(frames[2].raw)
        self.assertEqual(1, galileo["header"].pop("multiple_message"))
        closed = decode_msm(queued[1].raw)
        self.assertEqual(0, closed["header"].pop("multiple_message"))
        self.assertEqual(galileo, closed)
        tracker = EpochTracker()
        bursts = [b for f in queued for b in tracker.observe(f)]
        self.assertEqual(["mmb"], [b.closed_by for b in bursts])
        values = metrics.snapshot()
        self.assertEqual(1, values["rtcm_filter_epoch_end_bits_cleared"])
        self.assertNotIn("rtcm_filter_epoch_end_frames", values)
        self.assertEqual(2, values["rtcm_filter_dropped_constellation"])
        self.assertEqual(2, values["rtcm_filter_forwarded_frames"])
        self.assertEqual(2, processor.forwarded_frames)

    def test_an_empty_msm_ends_the_epoch_once_the_frame_has_left(self):
        metrics = Metrics()
        processor = IngressProcessor(
            msm4(constellations=frozenset({"GPS", "Galileo"})), metrics
        )
        queued, sent = [], []
        for frame in burst(START):
            out = processor.admit(frame, queued)
            if out is not None:
                queued.append(out)
            if out is not None and out.message_type == 1094:
                sent.append(queued.pop())
        mark = queued.pop()
        self.assertEqual([1074], types_of(queued))
        self.assertEqual(1, msm_multiple_message_bit(sent[0].raw))
        self.assertEqual([], decode_msm(mark.raw)["satellites"])
        self.assertEqual(0, msm_multiple_message_bit(mark.raw))
        values = metrics.snapshot()
        self.assertEqual(1, values["rtcm_filter_epoch_end_frames"])
        self.assertNotIn("rtcm_filter_epoch_end_bits_cleared", values)

    def test_base_service_ends_the_epoch_on_a_queued_frame(self):
        class Transport:
            session = 1
            connected = False
            ready_for_send = False

        config = ServiceConfig(
            "base",
            ModemConfig("/dev/serial/by-id/x"),
            rtcm_filter=msm4(constellations=frozenset({"GPS", "Galileo"})),
        )
        base = BaseService(config, Transport(), Metrics())
        raw = b"".join(frame.raw for frame in burst(START))
        self.assertEqual(4, base.ingest(raw, now=1.0))
        self.assertEqual([1074, 1094], types_of(base.queue))
        self.assertEqual([1, 0], [msm_multiple_message_bit(f.raw) for f in base.queue])

    def test_base_service_queues_the_rewritten_frames(self):
        class Transport:
            session = 1
            connected = False
            ready_for_send = False

        config = ServiceConfig(
            "base",
            ModemConfig("/dev/serial/by-id/x"),
            rtcm_filter=msm4(max_satellites={"GPS": 1}),
        )
        base = BaseService(config, Transport(), Metrics())
        frames = burst(START, (1074,))
        self.assertEqual(1, base.ingest(frames[0].raw, now=1.0))
        self.assertEqual([1], decode_msm(base.queue[0].raw)["satellites"])
        self.assertLess(len(base.queue[0].raw), len(frames[0].raw))
        self.assertEqual(1.0, base.queue[0].received_at)

    def test_a_decimated_stream_is_not_starved(self):
        for interval in (2, 5, 10):
            with self.subTest(interval=interval):
                metrics = Metrics()
                metrics.set("rtcm_source_connected", 1)
                processor = IngressProcessor(msm4(epoch_interval_s=interval), metrics)
                tows = [START + 1000 * n for n in range(1, 80)]
                # One grid epoch is lost on the way from the receiver.
                tows[tows.index(START + 30_000)] += 500
                sent, starved = self.run_stream(processor, tows)
                self.assertGreater(len(sent), 0)
                self.assertEqual([], starved)
                self.assertTrue(health_for_role(metrics, "base")[1]["rtcm_forwarding"])

    def test_a_source_that_never_hits_the_grid_is_starved(self):
        metrics = Metrics()
        processor = IngressProcessor(msm4(epoch_interval_s=5), metrics)
        tows = [START + 500 + 1000 * n for n in range(30)]
        # The 1005 that still goes out every 10 s must not hide it.
        sent, starved = self.run_stream(processor, tows, static=True)
        self.assertEqual({1005}, set(types_of(sent)))
        self.assertEqual(list(range(15, 30)), starved)
        warning = metrics.health_extras()[1]["rtcm_filter_starved"]
        self.assertIn("epoch_interval_s", warning)
        self.assertIn("15 s", warning)

    def test_signals_the_receiver_does_not_send_are_reported_as_starved(self):
        metrics = Metrics()
        constellations = ("GPS", "GLONASS", "Galileo", "BeiDou")
        unsent = dict.fromkeys(constellations, frozenset({30}))
        processor = IngressProcessor(msm4(signals=unsent), metrics)
        sent, starved = self.run_stream(
            processor, [START + 1000 * n for n in range(20)], static=True
        )
        self.assertEqual({1005}, set(types_of(sent)))
        self.assertEqual(list(range(10, 20)), starved)

    def test_a_source_pause_is_not_held_against_the_filter(self):
        processor = IngressProcessor(msm4(epoch_interval_s=5), Metrics())
        self.run_stream(processor, [START, START + 1000])
        # Back after a minute, with a first epoch off the grid.
        for f in burst(START + 61_000, at=61.0):
            self.assertIsNone(processor.admit(f))
        self.assertFalse(processor.starved(61.5))

    def test_reset_forgets_the_thinning_state(self):
        processor = IngressProcessor(msm4(**ALL_OPTIONS), Metrics())
        processor.admit(burst(START)[0])
        processor.reset()
        self.assertIsNone(processor._last_msm_at)
        self.assertIsNone(processor.filter._open_epoch)
        self.assertFalse(processor.starved(10_000.0))


if __name__ == "__main__":
    unittest.main()
