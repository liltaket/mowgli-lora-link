import json
import os
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from host.tests.secure_support import (
    PairedContextDirs,
    requires_aiocoap,
    requires_non_root,
)
from tools.lora_usb import application

ECHO = bytes.fromhex("0011223344556677")
TOKEN = b"\x01\x02"
COMMAND = bytes(range(1, 19))
ACK = bytes(range(1, 11))


def _write_private_json(path, document):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(document, output)


def _simulate_crash(context):
    """Drop a context without aiocoap's clean shutdown, as a killed process."""
    inner, context._context = context._context, None
    lock, inner.lockfile = inner.lockfile, None
    lock.release()


@requires_aiocoap
class Rfc8613VectorTest(unittest.TestCase):
    def test_aiocoap_reproduces_rfc8613_appendix_c4(self):
        # RFC 8613 C.4: OSCORE request, client, from the published test vector.
        from aiocoap import oscore
        from aiocoap.message import Direction, Message

        with tempfile.TemporaryDirectory() as directory:
            _write_private_json(
                Path(directory) / "secret.json",
                {
                    "sender-id_hex": "",
                    "recipient-id_hex": "01",
                    "secret_hex": "0102030405060708090a0b0c0d0e0f10",
                    "salt_hex": "9e7ca92223786340",
                },
            )
            _write_private_json(
                Path(directory) / "sequence.json",
                {"next-to-send": 20, "received": "unknown"},
            )
            context = oscore.FilesystemSecurityContext(directory)
            try:
                plain = Message.decode(
                    bytes.fromhex("44015d1f00003974396c6f63616c686f737483747631")
                )
                plain.direction = Direction.OUTGOING
                outer, _ = context.protect(plain)
                outer.mtype, outer.mid, outer.token = (
                    plain.mtype,
                    plain.mid,
                    plain.token,
                )
                self.assertEqual(
                    "44025d1f00003974396c6f63616c686f7374620914ff"
                    "612f1092f1776f1c1668b3825e",
                    outer.encode().hex(),
                )
            finally:
                context._destroy()


@requires_aiocoap
class SecureContextTest(unittest.TestCase):
    def setUp(self):
        from host.mowgli_lora.secure import SecureContext

        self.SecureContext = SecureContext
        self.dirs = PairedContextDirs()
        self.addCleanup(self.dirs.cleanup)
        self.base = self.open("base")
        self.robot = self.open("robot")
        self.robot.set_echo_recovery(ECHO)

    def open(self, role):
        directory = self.dirs.base_dir if role == "base" else self.dirs.robot_dir
        context = self.SecureContext(directory, role)
        self.addCleanup(context.close)
        return context

    def request(self, payload=COMMAND, echo=ECHO, token=TOKEN):
        return self.base.protect_request(payload, echo=echo, token=token, message_id=7)

    def test_round_trip_and_measured_sizes(self):
        raw, request_id = self.request()
        # 18-byte command, 8-byte Echo, 2-byte token, 1-byte partial IV.
        self.assertEqual(57, len(raw))
        request = self.robot.unprotect_request(raw)
        self.assertEqual(COMMAND, request.payload)
        self.assertEqual(ECHO, request.echo)
        self.assertEqual(TOKEN, request.token)
        self.assertEqual(7, request.message_id)
        response = self.robot.protect_response(
            ACK, request.request_id, token=request.token, message_id=7
        )
        self.assertEqual(36, len(response))
        self.assertEqual(ACK, self.base.unprotect_response(response, request_id))

    def test_worst_case_partial_iv_fits_application_body(self):
        self.base.close()
        _write_private_json(
            self.dirs.base_dir / "sequence.json",
            {"next-to-send": 2**40 - 50, "received": "unknown"},
        )
        self.base = self.open("base")
        raw, _ = self.request()
        self.assertEqual(61, len(raw))
        self.assertLessEqual(len(raw), application.MAX_BODY_SIZE)

    def test_wrong_key_is_rejected(self):
        from host.mowgli_lora.secure import AuthenticationFailed

        other = PairedContextDirs()
        self.addCleanup(other.cleanup)
        stranger = self.SecureContext(other.base_dir, "base")
        self.addCleanup(stranger.close)
        raw, _ = stranger.protect_request(COMMAND, echo=ECHO, token=TOKEN, message_id=1)
        with self.assertRaises(AuthenticationFailed):
            self.robot.unprotect_request(raw)

    def test_tampered_ciphertext_is_rejected_without_consuming_sequence(self):
        from host.mowgli_lora.secure import AuthenticationFailed

        raw, _ = self.request()
        for index in (len(raw) - 1, len(raw) - 12, 8):
            tampered = bytearray(raw)
            tampered[index] ^= 0x01
            with self.subTest(index=index), self.assertRaises(AuthenticationFailed):
                self.robot.unprotect_request(bytes(tampered))
        self.assertEqual(COMMAND, self.robot.unprotect_request(raw).payload)

    def test_replay_is_rejected(self):
        from host.mowgli_lora.secure import ReplayRejected

        raw, _ = self.request()
        self.robot.unprotect_request(raw)
        with self.assertRaises(ReplayRejected):
            self.robot.unprotect_request(raw)

    def test_response_is_bound_to_its_request(self):
        from host.mowgli_lora.secure import AuthenticationFailed

        first, first_id = self.request()
        second, second_id = self.request(token=b"\x03\x04")
        first_request = self.robot.unprotect_request(first)
        self.robot.unprotect_request(second)
        response = self.robot.protect_response(
            ACK, first_request.request_id, token=TOKEN, message_id=7
        )
        with self.assertRaises(AuthenticationFailed):
            self.base.unprotect_response(response, second_id)
        self.assertEqual(ACK, self.base.unprotect_response(response, first_id))

    def test_crafted_input_only_raises_authentication_failure(self):
        from host.mowgli_lora.secure import AuthenticationFailed

        raw, _ = self.request()
        rng = random.Random(8613)
        candidates = [b"", b"\x50", bytes(181), raw[:4], raw[:10], raw + b"\x00"]
        for _ in range(400):
            mutated = bytearray(raw)
            for _ in range(rng.randint(1, 4)):
                mutated[rng.randrange(len(mutated))] = rng.randrange(256)
            candidates.append(bytes(mutated[: rng.randint(1, len(mutated))]))
        for candidate in candidates:
            if candidate == raw:
                continue
            with self.assertRaises(AuthenticationFailed):
                self.robot.unprotect_request(candidate)
        self.assertEqual(COMMAND, self.robot.unprotect_request(raw).payload)

    def test_sender_sequence_persists_across_restart(self):
        used = [
            self.robot.unprotect_request(self.request()[0]).sequence_number
            for _ in range(3)
        ]
        self.base.close()
        self.base = self.open("base")
        raw, _ = self.request()
        self.assertGreater(self.robot.unprotect_request(raw).sequence_number, max(used))

    def test_sender_sequence_survives_unclean_restart(self):
        used = [
            self.robot.unprotect_request(self.request()[0]).sequence_number
            for _ in range(3)
        ]
        # aiocoap's reserved block on disk must cover numbers used before a crash.
        _simulate_crash(self.base)
        self.base = self.open("base")
        raw, _ = self.request()
        self.assertGreater(self.robot.unprotect_request(raw).sequence_number, max(used))

    def test_unclean_restart_requires_the_current_challenge(self):
        from host.mowgli_lora.secure import FreshnessUnproven

        old, _ = self.request()
        self.robot.unprotect_request(old)
        # The replay window on disk was never brought up to date.
        _simulate_crash(self.robot)
        self.robot = self.open("robot")
        new_challenge = bytes.fromhex("8899aabbccddeeff")
        self.robot.set_echo_recovery(new_challenge)
        with self.assertRaises(FreshnessUnproven):
            self.robot.unprotect_request(old)
        stale, _ = self.request(echo=ECHO)
        with self.assertRaises(FreshnessUnproven):
            self.robot.unprotect_request(stale)
        fresh, _ = self.request(echo=new_challenge)
        self.assertEqual(new_challenge, self.robot.unprotect_request(fresh).echo)

    def test_second_process_cannot_open_a_context_in_use(self):
        from host.mowgli_lora.secure import ContextUnavailable

        with self.assertRaises(ContextUnavailable):
            self.SecureContext(self.dirs.base_dir, "base")

    def test_peer_sequence_high_water_persists_and_rejects_rollback(self):
        from host.mowgli_lora.secure import CounterRollback

        self.robot.record_peer_sequence(5)
        path = self.dirs.robot_dir / "peer-sequence.json"
        self.assertEqual(0o600, os.stat(path).st_mode & 0o777)
        self.robot.close()
        self.robot = self.open("robot")
        for value in (4, 5):
            with self.assertRaises(CounterRollback):
                self.robot.record_peer_sequence(value)
        self.assertTrue(self.robot.usable)
        self.robot.record_peer_sequence(6)
        self.assertEqual({"highest-accepted": 6}, json.loads(path.read_text()))

    def test_exhausted_sender_sequence_latches_closed(self):
        from host.mowgli_lora.secure import ContextUnavailable

        self.base.close()
        _write_private_json(
            self.dirs.base_dir / "sequence.json",
            {"next-to-send": 2**40 - 3, "received": "unknown"},
        )
        self.base = self.open("base")
        with self.assertRaises(ContextUnavailable):
            for _ in range(10):
                self.request()
        self.assertFalse(self.base.usable)


@requires_aiocoap
class ContextValidationTest(unittest.TestCase):
    def setUp(self):
        self.dirs = PairedContextDirs()
        self.addCleanup(self.dirs.cleanup)

    def assertUnavailable(self, directory, role="base"):
        from host.mowgli_lora.secure import ContextUnavailable, SecureContext

        with self.assertRaises(ContextUnavailable):
            SecureContext(directory, role).close()

    def test_rejects_role_mismatch_and_relative_path(self):
        self.assertUnavailable(self.dirs.base_dir, "robot")
        self.assertUnavailable(self.dirs.robot_dir, "base")
        self.assertUnavailable(os.path.relpath(self.dirs.base_dir), "base")
        self.assertUnavailable(self.dirs.root / "missing")

    def test_rejects_group_or_world_access_and_symlinks(self):
        secret = self.dirs.base_dir / "secret.json"
        os.chmod(secret, 0o640)
        self.assertUnavailable(self.dirs.base_dir)
        os.chmod(secret, 0o600)
        os.chmod(self.dirs.base_dir, 0o750)
        self.assertUnavailable(self.dirs.base_dir)
        os.chmod(self.dirs.base_dir, 0o700)
        link = self.dirs.root / "link"
        link.symlink_to(self.dirs.base_dir)
        self.assertUnavailable(link)

    def test_rejects_wrong_sizes_algorithm_and_extra_keys(self):
        original = json.loads((self.dirs.base_dir / "secret.json").read_text())
        settings = json.loads((self.dirs.base_dir / "settings.json").read_text())
        cases = (
            ("secret.json", dict(original, secret_hex="00" * 16)),
            ("secret.json", dict(original, salt_hex="")),
            ("secret.json", dict(original, extra="1")),
            ("settings.json", dict(settings, algorithm="AES-CCM-16-64-128")),
            ("settings.json", dict(settings, **{"sender-id_hex": "0102"})),
        )
        for name, document in cases:
            with self.subTest(name=name, document=document):
                scratch = self.dirs.root / "scratch"
                shutil.copytree(self.dirs.base_dir, scratch)
                _write_private_json(scratch / name, document)
                self.assertUnavailable(scratch)
                shutil.rmtree(scratch)

    @requires_non_root
    def test_read_only_directory_fails_closed_at_start(self):
        from host.mowgli_lora.secure import SecureContext, StorageFailure

        os.chmod(self.dirs.base_dir, 0o500)
        with self.assertRaises(StorageFailure):
            SecureContext(self.dirs.base_dir, "base")

    @requires_non_root
    def test_storage_failure_mid_run_latches_until_restart(self):
        from host.mowgli_lora.secure import (
            ContextUnavailable,
            SecureContext,
            StorageFailure,
        )

        context = SecureContext(self.dirs.base_dir, "base")
        self.addCleanup(context.close)
        os.chmod(self.dirs.base_dir, 0o500)
        with self.assertRaises(StorageFailure):
            # aiocoap reserves sequence numbers in blocks; the next block
            # reservation hits the read-only directory.
            for _ in range(20):
                context.protect_request(COMMAND, echo=ECHO, token=TOKEN, message_id=1)
        self.assertFalse(context.usable)
        os.chmod(self.dirs.base_dir, 0o700)
        with self.assertRaises(ContextUnavailable):
            context.protect_request(COMMAND, echo=ECHO, token=TOKEN, message_id=1)


if __name__ == "__main__":
    unittest.main()
