import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from host.mowgli_lora import pair


class PairTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.base = self.root / "base"
        self.robot = self.root / "robot"

    def run_main(self, *extra):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ["--base-dir", str(self.base), "--robot-dir", str(self.robot), *extra]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = pair.main(argv)
        return code, stdout.getvalue() + stderr.getvalue()

    def read(self, directory, name):
        return json.loads((directory / name).read_text())

    def test_writes_private_distinct_role_contexts_with_shared_secret(self):
        code, output = self.run_main()
        self.assertEqual(0, code)
        for directory in (self.base, self.robot):
            self.assertEqual(0o700, stat.S_IMODE(os.stat(directory).st_mode))
            self.assertEqual(
                {"settings.json", "secret.json"}, set(os.listdir(directory))
            )
            for name in ("settings.json", "secret.json"):
                mode = stat.S_IMODE(os.stat(directory / name).st_mode)
                self.assertEqual(0o600, mode)
        base_settings = self.read(self.base, "settings.json")
        robot_settings = self.read(self.robot, "settings.json")
        self.assertEqual(
            ("01", "02"),
            (base_settings["sender-id_hex"], base_settings["recipient-id_hex"]),
        )
        self.assertEqual(
            base_settings["sender-id_hex"], robot_settings["recipient-id_hex"]
        )
        self.assertEqual(
            base_settings["recipient-id_hex"], robot_settings["sender-id_hex"]
        )
        self.assertNotEqual(
            base_settings["sender-id_hex"], robot_settings["sender-id_hex"]
        )
        self.assertEqual("AES-CCM-16-128-128", base_settings["algorithm"])
        secret = self.read(self.base, "secret.json")
        self.assertEqual(secret, self.read(self.robot, "secret.json"))
        self.assertEqual(32, len(bytes.fromhex(secret["secret_hex"])))
        self.assertEqual(8, len(bytes.fromhex(secret["salt_hex"])))
        # The secret is never printed.
        self.assertNotIn(secret["secret_hex"], output)
        self.assertNotIn(secret["salt_hex"], output)
        self.assertIn("SSH", output)

    def test_refuses_to_overwrite_without_rotate_and_rotates_to_a_new_key(self):
        self.assertEqual(0, self.run_main()[0])
        first = self.read(self.base, "secret.json")
        code, output = self.run_main()
        self.assertEqual(1, code)
        self.assertIn("--rotate", output)
        self.assertEqual(first, self.read(self.base, "secret.json"))
        self.assertEqual(0, self.run_main("--rotate")[0])
        second = self.read(self.base, "secret.json")
        self.assertNotEqual(first["secret_hex"], second["secret_hex"])
        self.assertEqual(second, self.read(self.robot, "secret.json"))
        self.assertEqual({"base", "robot"}, set(os.listdir(self.root)))

    def test_rotation_discards_old_sequence_state(self):
        self.assertEqual(0, self.run_main()[0])
        (self.robot / "peer-sequence.json").write_text('{"highest-accepted": 9}')
        self.assertEqual(0, self.run_main("--rotate")[0])
        self.assertFalse((self.robot / "peer-sequence.json").exists())

    def test_rejects_unsafe_targets(self):
        cases = (
            (Path("relative/base"), self.robot),
            (self.base, self.base),
            (self.base, self.base / "robot"),
            (self.robot / "base", self.robot),
            (self.root / "missing" / "base", self.robot),
        )
        for base, robot in cases:
            with (
                self.subTest(base=base, robot=robot),
                self.assertRaises(pair.PairingError),
            ):
                pair.generate_pair(base, robot)
        (self.root / "file").write_text("x")
        with self.assertRaises(pair.PairingError):
            pair.generate_pair(self.root / "file", self.robot, rotate=True)
        (self.root / "link").symlink_to(self.root)
        with self.assertRaises(pair.PairingError):
            pair.generate_pair(self.root / "link", self.robot, rotate=True)

    def test_failed_staging_leaves_no_partial_contexts(self):
        with (
            mock.patch.object(
                pair, "validate_context_dir", side_effect=RuntimeError("boom")
            ),
            self.assertRaises(RuntimeError),
        ):
            pair.generate_pair(self.base, self.robot)
        self.assertEqual([], os.listdir(self.root))

    def test_two_pairs_never_share_a_secret(self):
        pair.generate_pair(self.base, self.robot)
        pair.generate_pair(self.root / "b2", self.root / "r2")
        self.assertNotEqual(
            self.read(self.base, "secret.json"),
            self.read(self.root / "b2", "secret.json"),
        )


if __name__ == "__main__":
    unittest.main()
