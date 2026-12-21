import json
import time
import unittest

from host.mowgli_lora.metrics import Metrics
from host.mowgli_lora.modem import ModemTransport
from host.mowgli_lora.rtcm import RtcmStreamParser
from tools.base_bench import rtcm_source
from tools.base_bench.emulated_modem import EmulatedModemSerial
from tools.base_bench.mc_agent import ed25519_ref, fake_relay


class RtcmSourceTest(unittest.TestCase):
    def test_epochs_parse_back_to_scenario_frames_with_nmea_interleaved(self):
        messages = rtcm_source.scenario_messages("msm4-4c")
        parser = RtcmStreamParser()
        frames = []
        nmea_lines = 0
        for epoch in range(20):
            wire, rtcm = rtcm_source.epoch_bytes(messages, epoch, nmea=True)
            self.assertLess(len(rtcm), len(wire))
            nmea_lines += wire.count(b"\r\n$") + wire.startswith(b"$")
            frames.extend(parser.feed(wire))
        self.assertEqual(0, parser.stats["crc_failures"])
        types = {frame.message_type for frame in frames}
        self.assertEqual({1074, 1084, 1094, 1124, 1005, 1230}, types)
        # 1005/1230 only every tenth epoch
        self.assertEqual(2, sum(1 for frame in frames if frame.message_type == 1005))

    def test_nmea_checksums_are_valid(self):
        for sentence in rtcm_source.nmea_epoch(3):
            body, checksum = sentence[1:].rstrip(b"\r\n").split(b"*")
            value = 0
            for char in body:
                value ^= char
            self.assertEqual(int(checksum, 16), value)


class EmulatedModemTest(unittest.TestCase):
    def test_transport_handshakes_and_completes_send_after_airtime(self):
        modem = EmulatedModemSerial()
        transport = ModemTransport(
            "/dev/serial/by-id/emulated",
            Metrics(),
            serial_factory=lambda *_a, **_k: modem,
        )
        transport.tick()
        transport.tick()
        self.assertTrue(transport.ready_for_send)
        sequence = transport.send_air(b"x" * 100)
        self.assertIsNotNone(sequence)
        for _ in range(2000):
            time.sleep(0.001)
            transport.tick()
            outcomes = transport.take_tx_outcomes()
            if outcomes:
                self.assertEqual([(sequence, True)], outcomes)
                break
        else:
            self.fail("no TX result")
        self.assertGreater(modem.air_seconds, 0)


class FakeRelayTest(unittest.TestCase):
    def test_rfc8032_vector_one(self):
        secret = bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
        )
        self.assertEqual(
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
            ed25519_ref.public_key(secret).hex(),
        )
        self.assertEqual(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555f"
            "b8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
            ed25519_ref.sign(secret, b"").hex(),
        )

    def test_grant_is_compact_jws_with_expected_claims(self):
        token = fake_relay.jws("mc-grant+jwt", {"aud": "mc-robot:x", "exp": 1})
        header, payload, signature = token.split(".")
        self.assertEqual("EdDSA", json.loads(fake_relay.unb64(header))["alg"])
        self.assertEqual("mc-robot:x", json.loads(fake_relay.unb64(payload))["aud"])
        self.assertEqual(64, len(fake_relay.unb64(signature)))


if __name__ == "__main__":
    unittest.main()
