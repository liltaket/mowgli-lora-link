import struct
import unittest
from dataclasses import replace

from .application import *


class ApplicationFrameTests(unittest.TestCase):
    def test_crc_and_frame_round_trip(self):
        self.assertEqual(crc16(b"123456789"), 0x29B1)
        frame = Frame(TELEMETRY, 1, 2, 3, b"payload")
        self.assertEqual(decode(encode(frame)), frame)

    def test_frame_rejects_header_length_crc_and_ranges(self):
        good = encode(Frame(TELEMETRY, 1, 2, 3, b"payload"))
        bad_length = bytearray(good)
        bad_length[17] += 1
        cases = (
            good[:-1],
            b"XX" + good[2:],
            good[:2] + b"\x02" + good[3:],
            good[:4] + b"\x01" + good[5:],
            bytes(bad_length),
            good[:-1] + bytes((good[-1] ^ 1,)),
        )
        for raw in cases:
            with self.assertRaises(ApplicationError):
                decode(raw)
        for frame in (
            Frame(TELEMETRY, 0, 1, 0, b""),
            Frame(TELEMETRY, 1, 0, 0, b""),
            Frame(TELEMETRY, 1, 1, 65536, b""),
            Frame(TELEMETRY, 1, 1, 0, bytes(181)),
        ):
            with self.assertRaises(ApplicationError):
                encode(frame)

    def test_body_codecs(self):
        self.assertEqual(
            decode_hello(encode_hello(ROLE_BASE, 0x1234)), (ROLE_BASE, 0x1234)
        )
        stop = StopRequestBody(99, STOP_COMMAND, 7)
        self.assertEqual(decode_stop(encode_stop(stop)), stop)
        ack = CommandAckBody(1, 2, ACK_APPLIED, STATE_STOPPED)
        self.assertEqual(decode_ack(encode_ack(ack)), ack)
        sample = TelemetrySample(
            123, -591234567, UNKNOWN_I32, UNKNOWN_U16, 25123, 456, 3, 4, 27
        )
        body = encode_telemetry(sample)
        self.assertEqual(len(body), 24)
        self.assertEqual(decode_telemetry(body), sample)
        with self.assertRaises(ApplicationError):
            decode_telemetry(body[:-2] + b"\0\1")


class StopCacheTests(unittest.TestCase):
    def make_stop(self, message_id=1, target=99, age=0, command=STOP_COMMAND, reason=0):
        return Frame(
            STOP_REQUEST,
            7,
            message_id,
            age,
            encode_stop(StopRequestBody(target, command, reason)),
        )

    def test_apply_duplicate_and_already_stopped(self):
        cache = StopCache(99)
        first = cache.apply(self.make_stop())
        duplicate = cache.apply(replace(self.make_stop(), source_age_ms=500))
        second = cache.apply(self.make_stop(message_id=2))
        self.assertEqual((first.result, first.applied_now), (ACK_APPLIED, True))
        self.assertEqual(
            (duplicate.result, duplicate.applied_now), (ACK_APPLIED, False)
        )
        self.assertEqual(second.result, ACK_ALREADY_STOPPED)
        self.assertEqual(cache.apply_count, 1)

    def test_result_cases_and_bounded_cache(self):
        cache = StopCache(99)
        cache.apply(self.make_stop(message_id=10))
        self.assertEqual(
            cache.apply(self.make_stop(message_id=10, reason=1)).result, ACK_ID_CONFLICT
        )
        self.assertEqual(cache.apply(self.make_stop(message_id=9)).result, ACK_STALE_ID)
        self.assertEqual(
            cache.apply(self.make_stop(message_id=11, target=100)).result,
            ACK_WRONG_TARGET_SESSION,
        )
        self.assertEqual(
            cache.apply(self.make_stop(message_id=12, age=2001)).result, ACK_EXPIRED
        )
        self.assertEqual(
            cache.apply(self.make_stop(message_id=13, command=2)).result,
            ACK_UNSUPPORTED_COMMAND,
        )
        cache = StopCache(99)
        for message_id in range(1, 70):
            cache.reset_mock_state()
            cache.apply(self.make_stop(message_id=message_id))
        self.assertEqual(len(cache.cache), 64)
        self.assertEqual(cache.apply(self.make_stop(message_id=1)).result, ACK_STALE_ID)


class RtcmTests(unittest.TestCase):
    def test_synthetic_profile_sizes_types_and_crc(self):
        epoch = synthetic_epoch(10)
        self.assertEqual(
            [len(frame) for frame in epoch], list(SYNTHETIC_RTCM_SIZES.values())
        )
        self.assertEqual(
            [rtcm_type(frame) for frame in epoch], list(SYNTHETIC_RTCM_SIZES)
        )
        self.assertTrue(all(valid_rtcm3(frame) for frame in epoch))
        corrupt = epoch[0][:-1] + bytes((epoch[0][-1] ^ 1,))
        self.assertFalse(valid_rtcm3(corrupt))

    def test_reassembly_reorder_duplicate_timeout_conflict_recovery(self):
        raw = synthetic_rtcm(1077, 446, 1)
        pieces = fragment(raw, 1, 2)
        reassembler = Reassembler()
        self.assertIsNone(reassembler.add(pieces[2], 0.0))
        self.assertIsNone(reassembler.add(pieces[0], 0.1))
        self.assertIsNone(reassembler.add(pieces[0], 0.2))
        self.assertEqual(reassembler.add(pieces[1], 0.3), raw)
        self.assertEqual(reassembler.duplicate_count, 1)
        reassembler = Reassembler()
        reassembler.add(pieces[0], 0.0)
        self.assertEqual(reassembler.expire(0.6), 1)
        with self.assertRaises(ApplicationError):
            reassembler.add(pieces[1], 0.7)
        conflict = Reassembler()
        conflict.add(pieces[0], 0.0)
        changed = bytearray(pieces[0].body)
        changed[-1] ^= 1
        with self.assertRaises(ApplicationError):
            conflict.add(replace(pieces[0], body=bytes(changed)), 0.1)
        next_raw = synthetic_rtcm(1087, 226, 2)
        result = None
        for piece in fragment(next_raw, 1, 3):
            result = conflict.add(piece, 0.2)
        self.assertEqual(result, next_raw)

    def test_shape_age_type_and_capacity(self):
        raw = synthetic_rtcm(1127, 586, 1)
        pieces = fragment(raw, 1, 20)
        with self.assertRaises(ApplicationError):
            Reassembler().add(replace(pieces[0], source_age_ms=1000), 0.0)
        malformed = bytearray(pieces[0].body)
        malformed[5] = 0
        with self.assertRaises(ApplicationError):
            Reassembler().add(replace(pieces[0], body=bytes(malformed)), 0.0)
        reassembler = Reassembler()
        for message_id in range(1, MAX_REASSEMBLIES + 2):
            reassembler.add(fragment(raw, 1, message_id)[0], message_id / 100)
        self.assertEqual(
            (len(reassembler.items), reassembler.eviction_count), (MAX_REASSEMBLIES, 1)
        )
        wrong_type = bytearray(pieces[-1].body)
        struct.pack_into(">H", wrong_type, 0, 1077)
        checker = Reassembler()
        for piece in pieces[:-1]:
            checker.add(piece, 0.0)
        with self.assertRaises(ApplicationError):
            checker.add(replace(pieces[-1], body=bytes(wrong_type)), 0.1)


class ApplicationV2Tests(unittest.TestCase):
    """Golden vectors for the types documented in APPLICATION_PROTOCOL.md."""

    TELEMETRY = TelemetryV2(
        25120, 87, 593293210, 180685810, 350, 3, 24, 900, 2, 0, "AUTONOMOUS"
    )

    def test_telemetry_v2_golden_vectors(self):
        body = encode_telemetry_v2(self.TELEMETRY)
        self.assertEqual(
            "622057235cef9a0ac50bf2015e0318038402000a4155544f4e4f4d4f5553", body.hex()
        )
        self.assertEqual(self.TELEMETRY, decode_telemetry_v2(body))
        unknown = encode_telemetry_v2(TelemetryV2())
        self.assertEqual("ffffff80000000800000008000ffffffffffff00", unknown.hex())
        self.assertEqual(TELEMETRY_V2_FIXED_SIZE, len(unknown))
        frame = encode(Frame(TELEMETRY_V2, 0x01020304, 7, 120, body))
        self.assertEqual(
            "4d410121000001020304000000070078001e"
            "622057235cef9a0ac50bf2015e0318038402000a4155544f4e4f4d4f5553b900",
            frame.hex(),
        )
        longest = replace(self.TELEMETRY, state_name="A" * MAX_STATE_NAME_SIZE)
        self.assertLessEqual(len(encode_telemetry_v2(longest)), MAX_BODY_SIZE)

    def test_telemetry_v2_rejects_invalid_values_and_lengths(self):
        body = encode_telemetry_v2(self.TELEMETRY)
        for raw in (body[:-1], body + b"A", body[:19], body[:-1] + b"a"):
            with self.assertRaises(ApplicationError):
                decode_telemetry_v2(raw)
        for sample in (
            replace(self.TELEMETRY, battery_percent=101),
            replace(self.TELEMETRY, latitude_e7=900_000_001),
            replace(self.TELEMETRY, longitude_e7=-1_800_000_001),
            replace(self.TELEMETRY, emergency=2),
            replace(self.TELEMETRY, state_name="mowing"),
            replace(self.TELEMETRY, state_name="A" * (MAX_STATE_NAME_SIZE + 1)),
            replace(self.TELEMETRY, battery_mv=0x10000),
            replace(self.TELEMETRY, satellites=-1),
        ):
            with self.subTest(sample=sample), self.assertRaises(ApplicationError):
                encode_telemetry_v2(sample)

    def test_challenge_golden_vector_and_validation(self):
        challenge = Challenge(0x1A2B3C4D, bytes.fromhex("0011223344556677"), 20000, 3)
        body = encode_challenge(challenge)
        self.assertEqual("1a2b3c4d00112233445566774e2003", body.hex())
        self.assertEqual(CHALLENGE_BODY_SIZE, len(body))
        self.assertEqual(challenge, decode_challenge(body))
        for bad in (
            replace(challenge, target=0),
            replace(challenge, value=b"short"),
            replace(challenge, valid_for_ms=0),
            replace(challenge, flags=4),
        ):
            with self.subTest(challenge=bad), self.assertRaises(ApplicationError):
                encode_challenge(bad)
        for raw in (body[:-1], body + b"\x00", body[:-1] + b"\x80"):
            with self.assertRaises(ApplicationError):
                decode_challenge(raw)

    def test_command_and_ack_payload_golden_vectors(self):
        command_id = bytes.fromhex("0102030405060708")
        payload = CommandPayload(
            command_id, COMMAND_CODES["stop"], 0x1A2B3C4D, 1250, 4000
        )
        raw = encode_command_payload(payload)
        self.assertEqual("010102030405060708011a2b3c4d04e20fa0", raw.hex())
        self.assertEqual(COMMAND_PAYLOAD_SIZE, len(raw))
        self.assertEqual(payload, decode_command_payload(raw))
        ack = AckPayload(command_id, RESULT_APPLIED)
        self.assertEqual("01010203040506070800", encode_ack_payload(ack).hex())
        self.assertEqual(ack, decode_ack_payload(encode_ack_payload(ack)))
        self.assertEqual(
            {
                "applied": 0,
                "rejected_not_allowed": 1,
                "expired": 2,
                "stale": 3,
                "wrong_target": 4,
                "failed_service_call": 5,
                "busy": 6,
            },
            RESULT_CODES,
        )
        self.assertEqual({"stop": 1, "home": 2, "start": 3}, COMMAND_CODES)

    def test_command_payload_rejects_unsafe_fields(self):
        command_id = bytes.fromhex("0102030405060708")
        good = CommandPayload(command_id, 1, 1, 0, 1)
        for bad in (
            replace(good, command_id=bytes(COMMAND_ID_SIZE)),
            replace(good, command_id=b"short"),
            replace(good, command=0),
            replace(good, command=4),
            replace(good, command=8),
            replace(good, target=0),
            replace(good, issued_ms=0x10000),
            replace(good, expiry_ms=0),
            replace(good, expiry_ms=MAX_COMMAND_EXPIRY_MS + 1),
        ):
            with self.subTest(payload=bad), self.assertRaises(ApplicationError):
                encode_command_payload(bad)
        raw = encode_command_payload(good)
        for bad_raw in (raw[:-1], raw + b"\x00", b"\x02" + raw[1:]):
            with self.assertRaises(ApplicationError):
                decode_command_payload(bad_raw)
        ack = encode_ack_payload(AckPayload(command_id, 0))
        for bad_raw in (ack[:-1], ack[:-1] + b"\x07", b"\x00" + ack[1:]):
            with self.assertRaises(ApplicationError):
                decode_ack_payload(bad_raw)

    def test_v1_telemetry_type_is_unchanged(self):
        self.assertEqual(0x20, TELEMETRY)
        self.assertEqual(0x21, TELEMETRY_V2)
        self.assertEqual(
            (0x40, 0x50, 0x51), (CHALLENGE, SECURE_REQUEST, SECURE_RESPONSE)
        )


if __name__ == "__main__":
    unittest.main()
