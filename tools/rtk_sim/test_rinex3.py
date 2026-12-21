import contextlib
import io
import itertools
import tempfile
import unittest
from pathlib import Path

from tools.rtk_sim import rinex3

TYPES = {
    "G": [
        "C1C",
        "L1C",
        "D1C",
        "S1C",
        "C2W",
        "L2W",
        "S2W",
        "C2L",
        "L2L",
        "D2L",
        "S2L",
        "C5Q",
        "L5Q",
        "S5Q",
    ],
    "E": ["C1X", "L1X", "S1X", "C7X", "L7X", "S7X"],
    "C": ["C2I", "L2I", "S2I", "C7I", "L7I", "S7I", "C7D", "L7D", "S7D"],
}


def obs_field(value: float | None, lli: str = " ", ssi: str = " ") -> str:
    if value is None:
        return " " * 16
    return f"{value:14.3f}{lli}{ssi}"


def header_text(types: dict[str, list[str]]) -> str:
    lines = [
        f"{'3.04':>9}{'':11}{'OBSERVATION DATA':<20}{'M':<20}RINEX VERSION / TYPE",
        f"{'TEST':<60}MARKER NAME",
        f"{'  2998189.7130   931451.5890  5533398.4730':<60}APPROX POSITION XYZ",
    ]
    lines += rinex3.format_obs_types(types)
    lines += [f"{'1.000':>10}{'':50}INTERVAL", f"{'':60}END OF HEADER"]
    return "\n".join(lines) + "\n"


def sat_line(sat: str, values: dict[str, float], types: list[str]) -> str:
    return sat + "".join(obs_field(values.get(t)) for t in types)


def epoch_text(
    sec: float, sats: dict[str, dict[str, float]], types=TYPES, flag: int = 0
) -> str:
    whole = int(sec)
    minute, second = divmod(whole, 60)
    frac = sec - whole
    head = f"> 2026 12 01 10 {minute:02d}{second + frac:11.7f}  {flag}{len(sats):3d}"
    body = [sat_line(sat, values, types[sat[0]]) for sat, values in sats.items()]
    return "\n".join([head, *body]) + "\n"


def gps_sat(base: float, cnr: float, l2c: bool = True) -> dict[str, float]:
    values = {
        "C1C": base,
        "L1C": base * 5.25,
        "D1C": -100.0,
        "S1C": cnr,
        "C2W": base + 1,
        "L2W": base * 4.09,
        "S2W": cnr - 5,
    }
    if l2c:
        values.update(
            {"C2L": base + 2, "L2L": base * 4.1, "D2L": -78.0, "S2L": cnr - 3}
        )
    return values


class RinexTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text: str, name: str = "in.obs") -> Path:
        path = self.dir / name
        path.write_text(text)
        return path


class ParseTest(RinexTestCase):
    def test_header_obs_types_with_continuation_lines(self):
        path = self.write(header_text(TYPES))
        header, epochs = rinex3.read_rinex(path)
        self.assertEqual(TYPES, header.obs_types)
        self.assertEqual("3.04", header.version)
        self.assertEqual([], list(epochs))

    def test_rejects_rinex2(self):
        text = f"{'2.11':>9}{'':11}{'OBSERVATION DATA':<20}{'M':<20}RINEX VERSION / TYPE\n{'':60}END OF HEADER\n"
        with self.assertRaises(ValueError):
            rinex3.read_rinex(self.write(text))

    def test_epochs_and_special_event_records(self):
        text = header_text(TYPES)
        text += epoch_text(0, {"G01": gps_sat(2.0e7, 45)})
        # special event with blank time and two header records
        text += (
            ">                              4  2\n"
            + f"{'COMMENT ONE':<60}COMMENT\n"
            + f"{'COMMENT TWO':<60}COMMENT\n"
        )
        text += epoch_text(
            1,
            {
                "G01": gps_sat(2.0e7 + 100, 44),
                "E05": {"C1X": 2.3e7, "L1X": 1.2e8, "S1X": 40},
            },
        )
        _header, epochs = rinex3.read_rinex(self.write(text))
        epochs = list(epochs)
        self.assertEqual(2, len(epochs))
        self.assertEqual(1.0, epochs[1].time - epochs[0].time)
        self.assertEqual(["G01", "E05"], list(epochs[1].sats))
        self.assertEqual(len(TYPES["E"]), len(epochs[1].sats["E05"]))
        self.assertEqual("        40.000  ", epochs[1].sats["E05"][2])

    def test_gps_seconds(self):
        self.assertEqual(0.0, rinex3.gps_seconds(1980, 1, 6, 0, 0, 0.0))
        self.assertEqual(86400.0 * 7 + 1.5, rinex3.gps_seconds(1980, 1, 13, 0, 0, 1.5))

    def test_epoch_times(self):
        text = header_text(TYPES) + "".join(
            epoch_text(s, {"G01": gps_sat(2.0e7, 45)}) for s in (0, 2, 4)
        )
        times = rinex3.epoch_times(self.write(text))
        self.assertEqual([2.0, 2.0], [b - a for a, b in itertools.pairwise(times)])


class SignalTest(RinexTestCase):
    def epoch(self, sats):
        header, epochs = rinex3.read_rinex(
            self.write(header_text(TYPES) + epoch_text(0, sats))
        )
        (epoch,) = list(epochs)
        return header, epoch

    def test_priority_code_per_satellite_and_fallback(self):
        header, epoch = self.epoch(
            {"G01": gps_sat(2.0e7, 45), "G02": gps_sat(2.1e7, 40, l2c=False)}
        )
        plan = rinex3.plan_signals(header, "dual", "G", "CLS")
        self.assertEqual(["C1", "L1", "S1", "C2", "L2", "S2"], plan.out_types["G"])
        out = rinex3.select_signals(epoch, plan)
        # G01 tracks L2C: picked over L2W (dual set prefers L, X, S)
        self.assertEqual(rinex3.FIELD * 6, len("".join(out.sats["G01"])))
        self.assertAlmostEqual(2.0e7 * 4.1, float(out.sats["G01"][4][:14]), places=2)
        # G02 has no L2C: band 2 left blank, band 1 kept (single frequency)
        self.assertEqual(" " * 16, out.sats["G02"][4])
        self.assertAlmostEqual(2.1e7 * 5.25, float(out.sats["G02"][1][:14]), places=2)
        types = rinex3.output_types(plan, {})
        self.assertEqual(["C1C", "L1C", "S1C", "C2L", "L2L", "S2L"], types["G"])

    def test_doppler_kept_only_when_asked(self):
        header, epoch = self.epoch({"G01": gps_sat(2.0e7, 45)})
        with_d = rinex3.plan_signals(header, "dual", "G", "CLDS")
        self.assertIn("D1", with_d.out_types["G"])
        self.assertEqual(
            "      -100.000  ", rinex3.select_signals(epoch, with_d).sats["G01"][2]
        )

    def test_beidou_b2b_used_when_b2i_absent(self):
        sats = {
            "C21": {
                "C2I": 2.3e7,
                "L2I": 1.2e8,
                "S2I": 45,
                "C7D": 2.3e7,
                "L7D": 9.3e7,
                "S7D": 44,
            }
        }
        header, epoch = self.epoch(sats)
        dual = rinex3.select_signals(
            epoch, rinex3.plan_signals(header, "dual", "C", "CLS")
        )
        self.assertAlmostEqual(9.3e7, float(dual.sats["C21"][4][:14]), places=2)
        f9p = rinex3.select_signals(
            epoch, rinex3.plan_signals(header, "f9p", "C", "CLS")
        )
        self.assertEqual(" " * 16, f9p.sats["C21"][4])

    def test_single_frequency_and_constellation_selection(self):
        sats = {
            "G01": gps_sat(2.0e7, 45),
            "E05": {
                "C1X": 2.3e7,
                "L1X": 1.2e8,
                "S1X": 40,
                "C7X": 2.3e7,
                "L7X": 9e7,
                "S7X": 41,
            },
        }
        header, epoch = self.epoch(sats)
        plan = rinex3.plan_signals(header, "single", "E", "CLS")
        out = rinex3.select_signals(epoch, plan)
        self.assertEqual(["E05"], list(out.sats))
        self.assertEqual(["C1", "L1", "S1"], plan.out_types["E"])

    def test_satellite_without_phase_is_dropped(self):
        header, epoch = self.epoch({"G01": {"C1C": 2.0e7, "S1C": 30}})
        out = rinex3.select_signals(
            epoch, rinex3.plan_signals(header, "dual", "G", "CLS")
        )
        self.assertEqual({}, out.sats)


def make_epoch(time: float, cnrs: dict[str, float]) -> rinex3.Epoch:
    sats = {
        sat: [obs_field(1.0), obs_field(2.0), obs_field(cnr)]
        for sat, cnr in cnrs.items()
    }
    return rinex3.Epoch(time, (2026, 12, 1, 0, 0, 0.0), 0, "", sats)


CAP_TYPES = {"G": ["C1", "L1", "S1"], "E": ["C1", "L1", "S1"]}


class CapTest(unittest.TestCase):
    def test_cnr_cap_per_constellation(self):
        cap = rinex3.SatelliteCap(2)
        epoch = make_epoch(
            0, {"G01": 30, "G02": 50, "G03": 40, "E01": 20, "E02": 25, "E03": 35}
        )
        out = cap.apply(epoch, CAP_TYPES)
        self.assertEqual({"G02", "G03", "E03", "E02"}, set(out.sats))

    def test_cap_keeps_all_when_fewer(self):
        out = rinex3.SatelliteCap(10).apply(make_epoch(0, {"G01": 30}), CAP_TYPES)
        self.assertEqual({"G01"}, set(out.sats))

    def test_sticky_keeps_previous_within_margin(self):
        cap = rinex3.SatelliteCap(2, "sticky", margin_db=3.0)
        cap.apply(make_epoch(0, {"G01": 45, "G02": 44, "G03": 40}), CAP_TYPES)
        # G03 rises slightly above G02: per-epoch CNR would swap, sticky keeps G02
        out = cap.apply(make_epoch(1, {"G01": 45, "G02": 43, "G03": 44}), CAP_TYPES)
        self.assertEqual({"G01", "G02"}, set(out.sats))
        plain = rinex3.SatelliteCap(2)
        self.assertEqual(
            {"G01", "G03"},
            set(
                plain.apply(
                    make_epoch(1, {"G01": 45, "G02": 43, "G03": 44}), CAP_TYPES
                ).sats
            ),
        )
        # G02 drops well below the cut: replaced
        out = cap.apply(make_epoch(2, {"G01": 45, "G02": 35, "G03": 44}), CAP_TYPES)
        self.assertEqual({"G01", "G03"}, set(out.sats))

    def test_unknown_mode(self):
        with self.assertRaises(ValueError):
            rinex3.SatelliteCap(2, "elevation")


class ThinningTest(unittest.TestCase):
    def test_keep_interval(self):
        kept = [t for t in range(20) if rinex3.keep_interval(float(t), 5)]
        self.assertEqual([0, 5, 10, 15], kept)
        self.assertTrue(rinex3.keep_interval(3.0, 1))
        self.assertFalse(rinex3.keep_interval(5.5, 5))

    def epochs(self, n: int):
        return [make_epoch(float(t), {"G01": 40, "E01": 40}) for t in range(n)]

    def test_random_loss_rate_and_reproducibility(self):
        first = [
            rinex3.LossModel("random", 0.3, seed=7).apply(e) is None
            for e in self.epochs(5000)
        ]
        model = rinex3.LossModel("random", 0.3, seed=7)
        second = [model.apply(e) is None for e in self.epochs(5000)]
        self.assertNotEqual(
            first, second
        )  # one model per epoch above restarts the stream
        rate = sum(second) / len(second)
        self.assertAlmostEqual(0.3, rate, delta=0.03)
        model = rinex3.LossModel("random", 0.3, seed=7)
        self.assertEqual(second, [model.apply(e) is None for e in self.epochs(5000)])

    def test_burst_loss_rate_and_length(self):
        model = rinex3.LossModel("burst", 0.3, burst=5, seed=3)
        lost = [model.apply(e) is None for e in self.epochs(50000)]
        self.assertAlmostEqual(0.3, sum(lost) / len(lost), delta=0.03)
        bursts = []
        run = 0
        for flag in lost + [False]:
            if flag:
                run += 1
            elif run:
                bursts.append(run)
                run = 0
        self.assertAlmostEqual(5.0, sum(bursts) / len(bursts), delta=0.5)

    def test_per_system_loss_drops_whole_constellations(self):
        model = rinex3.LossModel("per-system", 0.5, seed=1)
        partial = 0
        for epoch in self.epochs(200):
            out = model.apply(epoch)
            if out is None:
                continue
            systems = {sat[0] for sat in out.sats}
            self.assertTrue(systems <= {"G", "E"})
            partial += len(systems) == 1
        self.assertGreater(partial, 50)

    def test_invalid_loss_parameters(self):
        with self.assertRaises(ValueError):
            rinex3.LossModel("random", 1.0)
        with self.assertRaises(ValueError):
            rinex3.LossModel("burst", 0.3, burst=0.5)
        with self.assertRaises(ValueError):
            rinex3.LossModel("cosmic", 0.1)


class FilterFileTest(RinexTestCase):
    def test_filter_roundtrip_decimation_and_header(self):
        text = header_text(TYPES)
        for sec in range(10):
            sats = {
                "G01": gps_sat(2.0e7 + sec, 45),
                "G02": gps_sat(2.1e7 + sec, 38),
                "E05": {
                    "C1X": 2.3e7,
                    "L1X": 1.2e8 + sec,
                    "S1X": 40,
                    "C7X": 2.3e7,
                    "L7X": 9e7,
                    "S7X": 41,
                },
            }
            text += epoch_text(sec, sats)
        src = self.write(text)
        dst = self.dir / "out.obs"
        spec = rinex3.FilterSpec(
            signal_set="dual", systems="GE", kinds="CLS", cap=1, interval=5
        )
        self.assertEqual(2, rinex3.filter_file(src, dst, spec))
        header, epochs = rinex3.read_rinex(dst)
        epochs = list(epochs)
        self.assertEqual(
            ["C1C", "L1C", "S1C", "C2L", "L2L", "S2L"], header.obs_types["G"]
        )
        self.assertEqual(
            ["C1X", "L1X", "S1X", "C7X", "L7X", "S7X"], header.obs_types["E"]
        )
        self.assertEqual([0.0, 5.0], [e.time - epochs[0].time for e in epochs])
        self.assertEqual(
            ["G01", "E05"], list(epochs[0].sats)
        )  # cap 1: strongest GPS only
        self.assertAlmostEqual(
            1.2e8 + 5, float(epochs[1].sats["E05"][1][:14]), places=3
        )
        out_text = dst.read_text()
        self.assertIn("     5.000", out_text)
        self.assertEqual(1, out_text.count("END OF HEADER"))

    def test_time_window(self):
        text = header_text(TYPES) + "".join(
            epoch_text(s, {"G01": gps_sat(2.0e7, 45)}) for s in range(10)
        )
        src = self.write(text)
        t0 = rinex3.gps_seconds(2026, 12, 1, 10, 0, 0.0)
        spec = rinex3.FilterSpec(start=t0 + 3, end=t0 + 6)
        self.assertEqual(4, rinex3.filter_file(src, self.dir / "w.obs", spec))

    def test_cli(self):
        text = header_text(TYPES) + "".join(
            epoch_text(s, {"G01": gps_sat(2.0e7, 45)}) for s in range(4)
        )
        src = self.write(text)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(
                0,
                rinex3.main(
                    [
                        str(src),
                        str(self.dir / "c.obs"),
                        "--interval",
                        "2",
                        "--kinds",
                        "CLS",
                    ]
                ),
            )
        self.assertEqual("2 epochs written\n", out.getvalue())
        self.assertEqual(2, len(rinex3.epoch_times(self.dir / "c.obs")))


if __name__ == "__main__":
    unittest.main()
