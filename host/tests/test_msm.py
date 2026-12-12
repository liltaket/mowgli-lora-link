import random
import unittest
from itertools import product

from host.mowgli_lora.msm import (
    SIGNAL_IDS,
    empty_msm,
    encode_msm,
    parse_msm,
    reduce_msm,
    with_multiple_message,
)
from host.mowgli_lora.rtcm import (
    MSM_CONSTELLATION_BASE,
    RtcmStreamParser,
    parse_msm_header,
)
from tools.lora_usb.application import valid_rtcm3

from .rtcm_builders import (
    SIGNAL_FIELDS,
    decode_msm,
    msm_frame,
    observation_frame,
    plain_frame,
)

TYPES = tuple(base + level for base, level in product(MSM_CONSTELLATION_BASE, (4, 7)))
#: A sparse cell pattern: not every satellite tracks every signal.
CELLS = ((3, 2), (3, 10), (3, 23), (9, 2), (17, 10), (17, 23), (31, 2), (31, 10))


def reduce_frame(raw, keep=None, cap=None):
    """Re-encoded bytes, or ``raw`` itself when the reducer removed nothing."""
    message = parse_msm(raw)
    reduced = reduce_msm(message, None if keep is None else frozenset(keep), cap)
    return raw if reduced is message else encode_msm(reduced)


def cnr(levels):
    """``values`` for observation_frame: C/N0 in raw units per cell."""
    return {cell: {"cnr": value} for cell, value in levels.items()}


class SignalTableTest(unittest.TestCase):
    def test_every_constellation_has_unique_mask_positions(self):
        self.assertEqual(set(MSM_CONSTELLATION_BASE.values()), set(SIGNAL_IDS))
        for name, table in SIGNAL_IDS.items():
            self.assertEqual(len(table), len(set(table.values())), name)
            self.assertTrue(all(1 <= value <= 32 for value in table.values()), name)

    def test_common_signals(self):
        # RTCM 10403.3 tables 3.5-91, -96, -99 and -108.
        for constellation, expected in (
            ("GPS", {"1C": 2, "2W": 10, "2L": 16, "5Q": 23}),
            ("GLONASS", {"1C": 2, "2C": 8}),
            ("Galileo", {"1C": 2, "7Q": 15, "5Q": 23}),
            ("BeiDou", {"2I": 2, "7I": 14}),
        ):
            table = SIGNAL_IDS[constellation]
            self.assertEqual(expected, {code: table[code] for code in expected})


class RoundTripTest(unittest.TestCase):
    def test_parse_and_encode_is_byte_identical_for_msm4_and_msm7(self):
        for message_type in TYPES:
            with self.subTest(message_type=message_type):
                raw = observation_frame(message_type, CELLS, multiple_message=1)
                self.assertEqual(raw, encode_msm(parse_msm(raw)))

    def test_parsed_values_are_the_bits_on_the_wire(self):
        raw = observation_frame(1077, CELLS)
        message, truth = parse_msm(raw), decode_msm(raw)
        self.assertEqual(tuple(truth["satellites"]), message.satellites)
        self.assertEqual(tuple(truth["signals"]), message.signals)
        self.assertEqual(set(truth["cells"]), set(message.cell_data))
        for cell, fields in truth["cells"].items():
            satellite = message.satellite_data[cell[0]]
            names = [name for name, _ in SIGNAL_FIELDS[7]]
            self.assertEqual(
                [fields[k] for k in ("rough_ms", "info", "rough_mod", "rough_rate")],
                [int(bits, 2) for bits in satellite],
            )
            self.assertEqual(
                [fields[k] for k in names],
                [int(bits, 2) for bits in message.cell_data[cell]],
            )
            self.assertEqual(fields["cnr"], message.cnr(cell))

    def test_nothing_to_remove_returns_the_message_itself(self):
        # Extra zero bytes, as some receivers send, stay untouched.
        for padding in (0, 3):
            raw = observation_frame(1074, CELLS, padding=padding)
            message = parse_msm(raw)
            self.assertIs(message, reduce_msm(message))
            self.assertIs(message, reduce_msm(message, frozenset({2, 10, 23}), 4))
            self.assertIs(message, reduce_msm(message, frozenset(range(1, 33)), 64))
            self.assertEqual(raw, reduce_frame(raw, {2, 10, 23, 30}, 8))

    def test_mask_entries_without_cells_are_left_alone_unless_reduced(self):
        raw = observation_frame(1074, CELLS, satellites=(40,), signals=(30,))
        self.assertEqual(raw, reduce_frame(raw, {2, 10, 23, 30}, 8))

    def test_extra_zero_padding_is_dropped_when_rewritten(self):
        raw = observation_frame(1074, CELLS, padding=6)
        out = reduce_frame(raw, {2})
        self.assertLess(decode_msm(out)["padding_bits"], 8)


class SignalSelectionTest(unittest.TestCase):
    def check(self, raw, out, cells):
        before, after = decode_msm(raw), decode_msm(out)
        self.assertEqual(before["header"], after["header"])
        self.assertEqual(sorted(cells), list(after["cells"]))
        self.assertEqual(sorted({s for s, _ in cells}), after["satellites"])
        self.assertEqual(sorted({s for _, s in cells}), after["signals"])
        for cell in cells:
            self.assertEqual(before["cells"][cell], after["cells"][cell], cell)
        frames = RtcmStreamParser().feed(out)
        self.assertEqual([out], [frame.raw for frame in frames])

    def test_dropping_a_signal_keeps_every_other_field_bit_for_bit(self):
        for message_type in (1074, 1077, 1127):
            with self.subTest(message_type=message_type):
                raw = observation_frame(
                    message_type, CELLS, multiple_message=1, padding=1
                )
                out = reduce_frame(raw, {2, 23})
                self.check(raw, out, [c for c in CELLS if c[1] in (2, 23)])
                self.assertLess(len(out), len(raw))

    def test_satellites_without_a_wanted_signal_are_removed(self):
        raw = observation_frame(1077, CELLS)
        out = reduce_frame(raw, {23})
        self.check(raw, out, [(3, 23), (17, 23)])

    def test_no_wanted_signal_leaves_no_cells(self):
        message = parse_msm(observation_frame(1074, CELLS))
        reduced = reduce_msm(message, frozenset({32}))
        self.assertEqual({}, dict(reduced.cell_data))
        self.assertEqual((), reduced.satellites)


#: (satellite, signal) -> C/N0.  Satellite means: 1: 35, 2: 39, 3: 45, 4: 30.
RANKED_LEVELS = {
    (1, 2): 50,
    (1, 10): 20,
    (2, 2): 40,
    (2, 10): 38,
    (3, 2): 45,
    (4, 2): 30,
    (4, 10): 30,
}


class SatelliteCapTest(unittest.TestCase):
    def kept(self, cap, keep=None, level=4):
        values = cnr(RANKED_LEVELS)
        raw = observation_frame(1070 + level, RANKED_LEVELS, values=values)
        out = reduce_frame(raw, keep, cap)
        before, after = decode_msm(raw), decode_msm(out)
        for cell, fields in after["cells"].items():
            self.assertEqual(before["cells"][cell], fields)
        return after["satellites"]

    def test_strongest_by_mean_cnr(self):
        for level in (4, 7):
            self.assertEqual([3], self.kept(1, level=level))
            self.assertEqual([2, 3], self.kept(2, level=level))
            self.assertEqual([1, 2, 3], self.kept(3, level=level))

    def test_ranking_uses_only_the_kept_signals(self):
        self.assertEqual([1], self.kept(1, keep={2}))
        self.assertEqual([1, 3], self.kept(2, keep={2}))

    def test_missing_cnr_does_not_count_as_a_weak_signal(self):
        levels = {(1, 2): 41, (1, 10): 0, (2, 2): 40, (3, 2): 0}
        raw = observation_frame(1074, levels, values=cnr(levels))
        self.assertEqual([1], decode_msm(reduce_frame(raw, cap=1))["satellites"])
        self.assertEqual([1, 2], decode_msm(reduce_frame(raw, cap=2))["satellites"])

    def test_ties_go_to_more_signals_then_the_lower_id(self):
        levels = {(5, 2): 40, (6, 2): 40, (6, 10): 40, (7, 2): 40}
        raw = observation_frame(1074, levels, values=cnr(levels))
        self.assertEqual([6], decode_msm(reduce_frame(raw, cap=1))["satellites"])
        self.assertEqual([5, 6], decode_msm(reduce_frame(raw, cap=2))["satellites"])

    def test_signals_no_kept_satellite_observes_leave_the_mask(self):
        levels = {(1, 2): 50, (2, 2): 20, (2, 23): 20}
        raw = observation_frame(1077, levels, values=cnr(levels))
        out = decode_msm(reduce_frame(raw, cap=1))
        self.assertEqual(([1], [2]), (out["satellites"], out["signals"]))


class RejectedInputTest(unittest.TestCase):
    def test_other_levels_and_messages_are_not_decoded(self):
        for raw in (
            plain_frame(1005, 25),
            msm_frame(1075),
            msm_frame(1076),
            msm_frame(1071),
            msm_frame(1074, total_size=20),
        ):
            self.assertIsNone(parse_msm(raw))

    def test_truncated_or_overlong_payloads_are_not_decoded(self):
        raw = observation_frame(1074, CELLS)
        payload = raw[3:-3]

        def framed(data):
            head = b"\xd3" + bytes((len(data) >> 8, len(data) & 0xFF)) + data
            return head + raw[-3:]  # the CRC was checked by the stream parser

        self.assertIsNotNone(parse_msm(framed(payload)))
        self.assertIsNone(parse_msm(framed(payload[:-2])))
        self.assertIsNone(parse_msm(framed(payload[:23])))
        self.assertIsNone(parse_msm(framed(payload + b"\x00\x01")))

    def test_more_than_64_cell_mask_bits_are_refused(self):
        raw = msm_frame(1074, satellites=33, signals=2, total_size=300)
        self.assertEqual(33, parse_msm_header(raw).satellites)
        self.assertIsNone(parse_msm(raw))


class EmptyMsmTest(unittest.TestCase):
    def test_header_is_kept_and_the_masks_are_cleared(self):
        for message_type in (1074, 1127, 1117):
            raw = observation_frame(message_type, CELLS)
            out = empty_msm(raw)
            self.assertEqual(28, len(out))
            after = decode_msm(out)
            self.assertEqual(decode_msm(raw)["header"], after["header"])
            self.assertEqual([], after["satellites"])
            self.assertEqual([], after["signals"])
            self.assertEqual({}, after["cells"])
        self.assertEqual(out, encode_msm(parse_msm(out)))


class MultipleMessageBitTest(unittest.TestCase):
    def test_only_the_bit_and_the_crc_change(self):
        for message_type in (1074, 1127, 1117):
            raw = observation_frame(message_type, CELLS, multiple_message=1)
            out = with_multiple_message(raw, False)
            self.assertTrue(valid_rtcm3(out))
            self.assertEqual(len(raw), len(out))
            before, after = decode_msm(raw), decode_msm(out)
            self.assertEqual(1, before["header"].pop("multiple_message"))
            self.assertEqual(0, after["header"].pop("multiple_message"))
            self.assertEqual(before, after)
            self.assertEqual(raw, with_multiple_message(out, True))

    def test_an_unchanged_bit_returns_the_same_bytes(self):
        raw = observation_frame(1094, CELLS, multiple_message=0)
        self.assertIs(raw, with_multiple_message(raw, False))


class RandomizedMsmTest(unittest.TestCase):
    def test_random_frames_round_trip_and_reduce_without_changing_values(self):
        for seed in range(300):
            with self.subTest(seed=seed):
                self.check(random.Random(seed), seed)

    def check(self, rng, seed):
        message_type = rng.choice(TYPES)
        signals = sorted(rng.sample(range(1, 33), rng.randrange(1, 5)))
        satellites = rng.sample(range(1, 65), rng.randrange(1, 64 // len(signals) + 1))
        cells = [c for c in product(satellites, signals) if rng.random() < 0.7]
        header = {
            "station_id": rng.getrandbits(12),
            "epoch_raw": rng.getrandbits(30),
            "multiple_message": rng.getrandbits(1),
            "iods": rng.getrandbits(3),
            "reserved": rng.getrandbits(7),
            "clock_steering": rng.getrandbits(2),
            "external_clock": rng.getrandbits(2),
            "smoothing": rng.getrandbits(1),
            "smoothing_interval": rng.getrandbits(3),
        }
        raw = observation_frame(message_type, cells, seed=seed, **header)
        self.assertEqual(raw, encode_msm(parse_msm(raw)))

        keep = (
            None
            if rng.random() < 0.3
            else frozenset(rng.sample(signals, rng.randrange(1, len(signals) + 1)))
        )
        cap = None if rng.random() < 0.3 else rng.randrange(1, 12)
        out = reduce_frame(raw, keep, cap)
        before, after = decode_msm(raw), decode_msm(out)
        self.assertEqual(before["header"], after["header"])
        for cell, fields in after["cells"].items():
            self.assertEqual(before["cells"][cell], fields, cell)
        wanted = [c for c in before["cells"] if keep is None or c[1] in keep]
        # Every wanted cell of a kept satellite survives.
        self.assertEqual(
            [c for c in wanted if c[0] in after["satellites"]], list(after["cells"])
        )
        observed = {satellite for satellite, _ in wanted}
        limit = 64 if cap is None else cap
        if out != raw:
            self.assertLessEqual(len(after["satellites"]), limit)
        if len(observed) <= limit:
            self.assertLessEqual(observed, set(after["satellites"]))
            return

        def mean(satellite):
            values = [before["cells"][c]["cnr"] for c in wanted if c[0] == satellite]
            values = [v for v in values if v]
            return sum(values) / len(values) if values else 0

        dropped = observed - set(after["satellites"])
        self.assertEqual(limit, len(after["satellites"]))
        if dropped:
            self.assertGreaterEqual(
                min(map(mean, after["satellites"])), max(map(mean, dropped))
            )


if __name__ == "__main__":
    unittest.main()
