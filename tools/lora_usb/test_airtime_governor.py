"""Build and run the host test of the firmware airtime governor.

The governor (``firmware/lora_radio/src/airtime_governor.h``) is header-only
C++11 without hardware dependencies. This test compiles
``firmware/lora_radio/host_test/airtime_governor_test.cpp`` with the system C++
compiler and runs its unit checks and adversarial simulations, including the
persistent ledger under resets and power loss at any point of a write, then
compares the header's time-on-air with ``airtime.LoRaPhy``. It is skipped when
no C++ compiler is installed; set ``CXX`` to choose one.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from .airtime import LoRaPhy

FIRMWARE = Path(__file__).resolve().parents[2] / "firmware/lora_radio"
SOURCE = FIRMWARE / "host_test/airtime_governor_test.cpp"
HEADER = FIRMWARE / "src/airtime_governor.h"
FLAGS = ("-std=c++11", "-O2", "-Wall", "-Wextra", "-Werror", "-pedantic")
SEEDS = "16"


def find_compiler() -> str | None:
    candidates = [os.environ.get("CXX"), "g++", "clang++", "c++"]
    for candidate in candidates:
        if candidate and shutil.which(candidate):
            return candidate
    return None


class AirtimeGovernorTest(unittest.TestCase):
    binary: Path
    _sim_output: str | None = None

    @classmethod
    def setUpClass(cls) -> None:
        compiler = find_compiler()
        if compiler is None:
            raise unittest.SkipTest(
                "no C++ compiler found (tried $CXX, g++, clang++, c++); "
                "install one to test firmware/lora_radio/src/airtime_governor.h"
            )
        cls._tmp = tempfile.TemporaryDirectory()
        cls.binary = Path(cls._tmp.name) / "airtime_governor_test"
        build = subprocess.run(
            [compiler, *FLAGS, "-o", str(cls.binary), str(SOURCE)],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if build.returncode:
            cls._tmp.cleanup()
            raise AssertionError(
                f"{compiler} failed to build {SOURCE.name}:\n{build.stderr}"
            )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def run_mode(self, *args: str) -> str:
        result = subprocess.run(
            [str(self.binary), *args],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        self.assertEqual(
            0, result.returncode, f"{' '.join(args)}:\n{result.stdout}{result.stderr}"
        )
        return result.stdout

    def sim_output(self) -> str:
        """Run the simulations once for every test that reads them."""
        if AirtimeGovernorTest._sim_output is None:
            AirtimeGovernorTest._sim_output = self.run_mode("sim", SEEDS)
        return AirtimeGovernorTest._sim_output

    def test_unit_checks(self):
        self.assertIn("unit: ok", self.run_mode("unit"))

    def test_adversarial_simulations_never_exceed_the_budget(self):
        output = self.sim_output()
        self.assertIn("sim: ok", output)
        # Each governed scenario ran and the negative controls were caught.
        for name in (
            "greedy",
            "greedy-overrun",
            "bursty",
            "random",
            "edges",
            "greedy-random-reboots",
            "greedy-reboot-loop",
            "bursty-reboots",
            "warm-from-boot",
            "control-no-governor",
            "control-short-warmup",
        ):
            self.assertIn(f"sim {name} ", output)

    def test_ledger_survives_resets_and_power_loss(self):
        output = self.sim_output()
        self.assertIn("sim: ok", output)
        loops = ("0.3s", "3s", "10s", "59s", "61s", "307s", "1799s", "3599s", "3601s")
        steady_loops = ("3s", "61s", "307s", "1799s")
        names = [
            "ledger-greedy",
            "ledger-greedy-random-reboots",
            "ledger-greedy-overrun",
            "ledger-bursty-faults",
            "ledger-random",
            "ledger-edges",
            "ledger-cut-before-write",
            "ledger-cut-during-write",
            "ledger-cut-after-write",
            "ledger-torn-writes",
            "ledger-write-failures",
            "ledger-corrupt-records",
            "ledger-tight-reboots",
            "ledger-tight-write-failures",
            "ledger-tight-cuts",
            "ledger-budget-change",
            *(f"ledger-loop-{period}" for period in loops),
            *(f"ledger-loop-steady-{period}" for period in steady_loops),
            "ledger-steady-rtcm",
            "ledger-steady-rtcm-30min",
            "ledger-light-uplink",
            "warmup-only-steady-rtcm",
            "warmup-only-steady-rtcm-30min",
            # Negative controls: the checks must catch these.
            "control-no-reservation",
            "control-elapsed-off-time",
        ]
        for name in names:
            self.assertIn(f"sim {name} ", output)

    def test_time_on_air_matches_the_python_model(self):
        rows = [line.split() for line in self.run_mode("toa").splitlines()]
        self.assertGreater(len(rows), 100)
        for _, sf, bw, cr, preamble, length, toa_us in rows:
            phy = LoRaPhy(int(sf), int(bw), int(cr), int(preamble))
            expected = phy.time_on_air_s(int(length)) * 1e6
            # The header rounds up to whole microseconds.
            self.assertEqual(
                math.ceil(round(expected, 6)), int(toa_us), (sf, bw, cr, length)
            )

    def test_header_stays_hardware_independent(self):
        includes = [
            line.split()[1]
            for line in HEADER.read_text().splitlines()
            if line.startswith("#include")
        ]
        self.assertEqual(["<stddef.h>", "<stdint.h>"], includes)


if __name__ == "__main__":
    unittest.main()
