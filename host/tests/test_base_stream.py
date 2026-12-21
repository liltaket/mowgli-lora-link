import random
import unittest

from host.mowgli_base.stream import (
    PARTIAL_TIMEOUT_S,
    GnssStreamSplitter,
    NmeaSentence,
    UbxMessage,
    UnicoreLine,
    nmea_checksum,
    ubx_frame,
)
from host.mowgli_lora.rtcm import RtcmFrame
from tools.lora_usb.application import synthetic_rtcm


def nmea(body: str) -> bytes:
    return f"${body}*{nmea_checksum(body.encode()):02X}\r\n".encode()


GGA = nmea("GNGGA,120000.00,5900.0000,N,01800.0000,E,1,28,0.6,40.0,M,25.0,M,,")


class SplitterTest(unittest.TestCase):
    def split(self, data: bytes, now: float = 0.0, splitter=None):
        splitter = splitter or GnssStreamSplitter()
        return splitter, splitter.feed(data, now)

    def test_interleaved_stream_is_split_without_loss(self):
        frames = [
            synthetic_rtcm(t, n, seed=t)
            for t, n in ((1074, 200), (1005, 25), (1124, 300))
        ]
        ubx = ubx_frame(0x01, 0x3B, bytes(40))
        unicore = b"#MODE,COM1,0,70.0;BASE,TIME,60*1a2b3c4d\r\n"
        data = frames[0] + GGA + frames[1] + ubx + unicore + frames[2]
        splitter, out = self.split(data)
        rtcm = [m.raw for m in out if isinstance(m, RtcmFrame)]
        self.assertEqual(frames, rtcm)
        self.assertEqual(
            [GGA[:-2].decode()], [m.text for m in out if isinstance(m, NmeaSentence)]
        )
        self.assertEqual(1, sum(isinstance(m, UbxMessage) for m in out))
        self.assertEqual(1, sum(isinstance(m, UnicoreLine) for m in out))
        self.assertEqual(0, splitter.stats["garbage_bytes"])

    def test_byte_at_a_time_feed_matches_bulk(self):
        frames = [synthetic_rtcm(1084, 150, seed=i) for i in range(5)]
        data = b"".join(frame + GGA for frame in frames)
        splitter = GnssStreamSplitter()
        out = []
        for index in range(len(data)):
            out += splitter.feed(data[index : index + 1], index * 1e-5)
        self.assertEqual(frames, [m.raw for m in out if isinstance(m, RtcmFrame)])

    def test_false_text_start_does_not_delay_rtcm(self):
        frame = synthetic_rtcm(1005, 25, seed=1)
        for lead in (b"$GN", b"#BES", b"\xb5"):
            with self.subTest(lead=lead):
                _, out = self.split(lead + frame)
                self.assertEqual(
                    [frame], [m.raw for m in out if isinstance(m, RtcmFrame)]
                )

    def test_false_ubx_header_is_abandoned_after_timeout(self):
        frame = synthetic_rtcm(1005, 25, seed=2)
        fake = b"\xb5\x62\x01\x02\x00\x04"  # claims 1024 payload bytes
        splitter, out = self.split(fake + frame, now=0.0)
        self.assertEqual([], out)
        out = splitter.feed(b"", PARTIAL_TIMEOUT_S + 0.01)
        self.assertEqual([frame], [m.raw for m in out if isinstance(m, RtcmFrame)])
        self.assertGreater(splitter.stats["partial_timeouts"], 0)

    def test_corrupt_rtcm_and_bad_nmea_checksum_resync(self):
        good = synthetic_rtcm(1094, 120, seed=3)
        bad = bytearray(synthetic_rtcm(1094, 120, seed=4))
        bad[50] ^= 0xFF
        bad_nmea = GGA.replace(b"*", b"0*", 1)
        splitter, out = self.split(bytes(bad) + bad_nmea + good + GGA)
        self.assertEqual([good], [m.raw for m in out if isinstance(m, RtcmFrame)])
        self.assertEqual(1, splitter.stats["nmea_sentences"])
        self.assertGreaterEqual(splitter.stats["rtcm_crc_failures"], 1)
        self.assertEqual(1, splitter.stats["nmea_checksum_failures"])

    def test_random_noise_never_yields_invalid_rtcm(self):
        rng = random.Random(7)
        frames = [synthetic_rtcm(1074, rng.randint(20, 500), seed=i) for i in range(30)]
        data = bytearray()
        for frame in frames:
            data += bytes(rng.randrange(256) for _ in range(rng.randint(0, 40)))
            data += frame
        splitter = GnssStreamSplitter()
        out = []
        position = 0
        now = 0.0
        while position < len(data):
            step = rng.randint(1, 300)
            out += splitter.feed(bytes(data[position : position + step]), now)
            position += step
            now += 0.01
        out += splitter.feed(b"", now + 1)
        got = [m.raw for m in out if isinstance(m, RtcmFrame)]
        for frame in frames:
            self.assertIn(frame, got)

    def test_slow_steady_link_keeps_long_frames(self):
        # 4800 baud is 480 bytes/s: a 406-byte frame takes about 0.85 s to
        # arrive, longer than PARTIAL_TIMEOUT_S, while bytes never stop.
        frame = synthetic_rtcm(1077, 406, seed=11)
        splitter = GnssStreamSplitter()
        out = []
        for index, byte in enumerate(frame + GGA):
            out += splitter.feed(bytes((byte,)), index / 480)
        self.assertEqual([frame], [m.raw for m in out if isinstance(m, RtcmFrame)])
        self.assertEqual(0, splitter.stats["partial_timeouts"])

    def test_partial_frame_is_dropped_only_after_input_stops(self):
        frame = synthetic_rtcm(1074, 100, seed=12)
        splitter = GnssStreamSplitter()
        self.assertEqual([], splitter.feed(frame[:60], 0.0))
        self.assertEqual([], splitter.feed(b"", PARTIAL_TIMEOUT_S - 0.01))
        self.assertEqual(60, len(splitter.buffer))
        self.assertEqual([], splitter.feed(b"", PARTIAL_TIMEOUT_S + 0.01))
        self.assertEqual(0, len(splitter.buffer))
        out = splitter.feed(frame, 2.0)
        self.assertEqual([frame], [m.raw for m in out if isinstance(m, RtcmFrame)])

    def test_reset_drops_partial_frame(self):
        frame = synthetic_rtcm(1074, 100, seed=5)
        splitter = GnssStreamSplitter()
        splitter.feed(frame[:50], 0.0)
        splitter.reset()
        out = splitter.feed(frame[50:] + frame, 0.1)
        self.assertEqual([frame], [m.raw for m in out if isinstance(m, RtcmFrame)])
        self.assertEqual(1, splitter.stats["stream_resets"])


if __name__ == "__main__":
    unittest.main()
