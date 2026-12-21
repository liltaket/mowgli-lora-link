import gzip
import json
import tempfile
import unittest
from pathlib import Path

from tools.rtk_sim import fetch, rtkconf, simulate


class RtkConfTest(unittest.TestCase):
    def test_navsys_mask(self):
        self.assertEqual(45, rtkconf.navsys_mask("GREC"))
        self.assertEqual(9, rtkconf.navsys_mask("GE"))
        with self.assertRaises(ValueError):
            rtkconf.navsys_mask("GX")

    def test_build_options(self):
        options = rtkconf.build_options(
            armode="continuous",
            systems="GE",
            frequencies=1,
            maxage=30,
            antex=Path("igs20.atx"),
        )
        self.assertEqual("continuous", options["pos2-armode"])
        self.assertEqual("9", options["pos1-navsys"])
        self.assertEqual("l1", options["pos1-frequency"])
        self.assertEqual("30", options["pos2-maxage"])
        self.assertEqual("forward", options["pos1-soltype"])
        self.assertEqual("off", options["misc-timeinterp"])
        self.assertEqual("igs20.atx", options["file-rcvantfile"])

    def test_static_and_render(self):
        options = rtkconf.build_options(mode="static", extra={"pos2-arthres1": "100"})
        self.assertEqual("single", options["out-solstatic"])
        self.assertEqual("off", options["pos1-dynamics"])
        text = rtkconf.render(options)
        self.assertIn("pos2-arthres1       =100\n", text)
        self.assertTrue(text.startswith("# generated"))

    def test_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            rtkconf.build_options(armode="sometimes")
        with self.assertRaises(ValueError):
            rtkconf.build_options(frequencies=3)
        with self.assertRaises(ValueError):
            rtkconf.build_options(extra={"bogus": "1"})


class VariantTest(unittest.TestCase):
    def test_default_variants(self):
        variants = {v.name: v for v in simulate.default_variants()}
        self.assertEqual(len(variants), len(simulate.default_variants()))
        for interval in ("1s", "2s", "3s", "5s", "10s", "15s"):
            self.assertIn(f"D0-{interval}", variants)
        # diets from the range-options note
        self.assertEqual(
            ("GEC", 10), (variants["D1-5s"].systems, variants["D1-5s"].cap)
        )
        self.assertEqual(("GEC", 8), (variants["D2-5s"].systems, variants["D2-5s"].cap))
        self.assertEqual(("GE", 10), (variants["D3-3s"].systems, variants["D3-3s"].cap))
        self.assertEqual(("GE", 8), (variants["D4-2s"].systems, variants["D4-2s"].cap))
        self.assertEqual(1, variants["SF0-2s"].frequencies)
        self.assertIn("R", variants["D0R-5s"].systems)
        burst = variants["D0-2s-burst30-b5"]
        self.assertEqual(("burst", 0.3, 5), (burst.loss, burst.loss_rate, burst.burst))
        spec = variants["D1-5s-pkt30"].base_filter()
        self.assertEqual(
            ("per-system", "CLS", 5), (spec.loss, spec.kinds, spec.interval)
        )
        self.assertEqual("sticky", variants["D4-3s-sticky"].cap_mode)

    def test_window_bounds_and_rtklib_time(self):
        start, end = simulate.window_bounds(fetch.WINDOWS["mar-a"])
        self.assertEqual(7199.0, end - start)
        self.assertEqual(["2026/12/01", "10:00:00"], simulate.rtklib_time(start))

    def test_ttff_starts(self):
        starts = simulate.ttff_starts(0.0, 7199.0, 300.0, 600.0)
        self.assertEqual(23, len(starts))
        self.assertEqual(6600.0, starts[-1])

    def test_report_table(self):
        run = {
            "fix_ratio": 0.991,
            "h95_fix": 0.004,
            "v95_fix": 0.009,
            "h95_all": 0.02,
            "wrong5": 0.0,
            "wrong10": None,
            "mean_age": 2.5,
        }
        report = {
            "variant": {"name": "D0-5s"},
            "runs": {"fh": run, "cont": run, "inst": run},
            "ttff": {"ttff50": 33.0, "ttff90": None, "starts": 46, "fixed_starts": 45},
        }
        table = simulate.markdown_table([report])
        self.assertIn("| D0-5s | 99.1 | 0.4 | 0.9 | 2.0 | 0.00 | – |", table)
        self.assertIn("| 33 | – | 1/46 | 2.5 |", table)


class FetchTest(unittest.TestCase):
    def test_chunk_names(self):
        chunks = fetch.chunk_names(fetch.WINDOWS["mar-a"], "MAR600SWE_S")
        self.assertEqual(8, len(chunks))
        url, name = chunks[0]
        self.assertEqual("MAR600SWE_S_20263351000_15M_01S_MO.crx.gz", name)
        self.assertTrue(
            url.startswith("https://igs.bkg.bund.de/root_ftp/IGS/highrate/2026/335/k/")
        )
        self.assertTrue(chunks[-1][1].startswith("MAR600SWE_S_20263351145"))
        nav_url, nav = fetch.nav_name(fetch.WINDOWS["mar-b"])
        self.assertEqual("BRDC00WRD_S_20263420000_01D_MN.rnx.gz", nav)
        self.assertIn("/IGS/BRDC/2026/342/", nav_url)

    def test_merge_chunks_keeps_first_header(self):
        a = b"HEADER A" + b" " * 52 + b"END OF HEADER\n> epoch 1\n"
        b = b"HEADER B" + b" " * 52 + b"END OF HEADER\n> epoch 2\n"
        merged = fetch.merge_chunks([a, b])
        self.assertEqual(1, merged.count(b"END OF HEADER"))
        self.assertTrue(merged.startswith(b"HEADER A"))
        self.assertTrue(merged.endswith(b"> epoch 1\n> epoch 2\n"))
        with self.assertRaises(ValueError):
            fetch.merge_chunks([b"no header"])

    def test_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x"
            path.write_bytes(b"abc")
            self.assertEqual(
                "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
                fetch.sha256(path),
            )


class GzipTest(unittest.TestCase):
    def test_gzip_file_replaces_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.pos"
            path.write_text("% x\n")
            packed = simulate.gzip_file(path)
            self.assertFalse(path.exists())
            with gzip.open(packed, "rt") as handle:
                self.assertEqual("% x\n", handle.read())

    def test_json_roundtrip_of_variant(self):
        variant = simulate.default_variants()[0]
        data = json.loads(json.dumps(simulate.asdict(variant)))
        self.assertEqual(variant, simulate.Variant(**data))


if __name__ == "__main__":
    unittest.main()
