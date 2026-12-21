import json
import struct
import unittest

from host.mowgli_base.status import (
    BaseStatus,
    decode_nav_svin,
    decode_rtcm_1005,
    ecef_to_lla,
    encode_rtcm_1005,
    lla_to_ecef,
)
from host.mowgli_base.stream import GnssStreamSplitter, nmea_checksum, ubx_frame
from host.mowgli_lora.rtcm import RtcmFrame
from tools.lora_usb.application import synthetic_rtcm


def nmea(body: str) -> bytes:
    return f"${body}*{nmea_checksum(body.encode()):02X}\r\n".encode()


class GeodesyTest(unittest.TestCase):
    def test_round_trip(self):
        for lat, lon, h in (
            (59.3293, 18.0686, 45.0),
            (-33.9, -70.6, 2500.0),
            (0.0, 0.0, 0.0),
        ):
            x, y, z = lla_to_ecef(lat, lon, h)
            back = ecef_to_lla(x, y, z)
            self.assertAlmostEqual(lat, back[0], places=9)
            self.assertAlmostEqual(lon, back[1], places=9)
            self.assertAlmostEqual(h, back[2], places=4)

    def test_rtcm_1005_round_trip(self):
        x, y, z = lla_to_ecef(59.3293, 18.0686, 45.0)
        frame = encode_rtcm_1005(4095, x, y, z)
        self.assertEqual(25, len(frame))
        decoded = decode_rtcm_1005(frame)
        self.assertEqual(4095, decoded["station_id"])
        self.assertAlmostEqual(x, decoded["ecef_m"][0], places=3)
        self.assertAlmostEqual(z, decoded["ecef_m"][2], places=3)
        self.assertAlmostEqual(59.3293, decoded["latitude"], places=7)

    def test_nav_svin_decode(self):
        payload = struct.pack(
            "<B3sIIiiibbbBIIBB2s", 0, b"\0\0\0", 1000, 120,
            310077327, 101160839, 546277776, 34, -10, 85, 0, 15000, 120, 0, 1, b"\0\0",
        )  # fmt: skip
        svin = decode_nav_svin(payload)
        self.assertTrue(svin["active"])
        self.assertFalse(svin["valid"])
        self.assertEqual(120, svin["duration_s"])
        self.assertAlmostEqual(1.5, svin["mean_accuracy_m"])
        self.assertAlmostEqual(3100773.2734, svin["mean_ecef_m"][0], places=4)
        self.assertIsNone(decode_nav_svin(payload[:-1]))


class PoleTest(unittest.TestCase):
    POLAR_RADIUS_M = 6356752.314245

    def test_poles_and_origin_are_defined(self):
        lat, _, height = ecef_to_lla(0.0, 0.0, self.POLAR_RADIUS_M + 10.0)
        self.assertAlmostEqual(90.0, lat, places=9)
        self.assertAlmostEqual(10.0, height, places=3)
        lat, _, height = ecef_to_lla(0.0, 0.0, -(self.POLAR_RADIUS_M + 10.0))
        self.assertAlmostEqual(-90.0, lat, places=9)
        self.assertAlmostEqual(10.0, height, places=3)
        ecef_to_lla(0.0, 0.0, 0.0)  # the centre of the Earth must not raise

    def test_rtcm_1005_at_a_pole(self):
        frame = encode_rtcm_1005(7, 0.0, 0.0, self.POLAR_RADIUS_M + 10.0)
        self.assertAlmostEqual(90.0, decode_rtcm_1005(frame)["latitude"], places=6)
        status = BaseStatus()
        status.on_rtcm(RtcmFrame(frame, 1005, 1.0))
        self.assertAlmostEqual(
            90.0, status.gnss(1.0)["base_position"]["latitude"], places=6
        )


class BaseStatusTest(unittest.TestCase):
    def feed(self, status, data, now):
        for message in GnssStreamSplitter().feed(data, now):
            kind = type(message).__name__
            {
                "RtcmFrame": status.on_rtcm,
                "NmeaSentence": status.on_nmea,
                "UbxMessage": status.on_ubx,
                "UnicoreLine": status.on_unicore,
            }[kind](message)

    def test_nmea_fix_satellites_and_dop(self):
        status = BaseStatus()
        data = (
            nmea(
                "GNGGA,120000.00,5919.7580,N,01804.1160,E,4,28,0.6,40.0,M,25.0,M,1.0,0001"
            )
            + nmea("GNRMC,120000.00,A,5919.7580,N,01804.1160,E,0.0,0.0,121226,,,R,V")
            + nmea("GNGSA,A,3,01,02,03,04,05,06,,,,,,,1.1,0.6,0.9,1")
            + nmea("GPGSV,3,1,11,01,40,083,46,02,17,308,41,03,07,344,39,04,22,228,45,1")
            + nmea("GLGSV,2,1,07,65,40,083,46,66,17,308,41,67,07,344,39,68,22,228,45,1")
        )
        self.feed(status, data, 10.0)
        gnss = status.gnss(now=11.0)
        self.assertEqual("rtk fixed", gnss["fix"]["quality_name"])
        self.assertEqual(28, gnss["fix"]["satellites_used"])
        self.assertAlmostEqual(59.3293, gnss["fix"]["latitude"], places=4)
        self.assertAlmostEqual(65.0, gnss["fix"]["ellipsoidal_height_m"])
        self.assertEqual(1.0, gnss["fix_age_s"])
        self.assertEqual(1.1, gnss["dop"]["pdop"])
        self.assertEqual(18, gnss["satellites_in_view"])
        self.assertTrue(gnss["rmc"]["valid"])

    def test_rtcm_stats_and_base_position(self):
        status = BaseStatus()
        x, y, z = lla_to_ecef(59.0, 18.0, 30.0)
        for second in range(12):
            status.on_rtcm(
                RtcmFrame(synthetic_rtcm(1074, 200, second), 1074, float(second))
            )
            if second % 10 == 0:
                status.on_rtcm(
                    RtcmFrame(encode_rtcm_1005(1, x, y, z), 1005, float(second))
                )
        status.on_rtcm(RtcmFrame(synthetic_rtcm(1019, 67, 1), 1019, 11.0))
        rtcm = status.rtcm(now=11.5)
        by_type = {entry["type"]: entry for entry in rtcm["types"]}
        self.assertEqual(1.0, by_type[1074]["interval_s"])
        self.assertEqual(10.0, by_type[1005]["interval_s"])
        self.assertTrue(by_type[1019]["not_recommended"])
        self.assertEqual(0.5, rtcm["last_frame_age_s"])
        self.assertGreater(rtcm["bytes_per_s"], 0)
        base = status.gnss(now=11.5)["base_position"]
        self.assertAlmostEqual(59.0, base["latitude"], places=7)
        self.assertEqual(1.5, base["age_s"])

    def test_non_finite_nmea_numbers_are_dropped(self):
        status = BaseStatus()
        gga = "GNGGA,120000.00,5900.0000,N,01800.0000,E,1,12,nan,1e308,M,1e308,M,inf,"
        self.feed(status, nmea(gga), 1.0)
        fix = status.gnss(1.0)["fix"]
        self.assertIsNone(fix["hdop"])
        self.assertIsNone(fix["correction_age_s"])
        self.assertIsNone(fix["ellipsoidal_height_m"])  # 1e308 + 1e308 overflows
        json.dumps(status.gnss(1.0), allow_nan=False)  # what the API does

    def test_ubx_survey_in(self):
        status = BaseStatus()
        payload = struct.pack(
            "<B3sIIiiibbbBIIBB2s", 0, b"\0\0\0", 0, 300, 0, 0, 0, 0, 0, 0, 0, 9000, 300, 1, 0, b"\0\0"
        )  # fmt: skip
        self.feed(status, ubx_frame(0x01, 0x3B, payload), 5.0)
        svin = status.gnss(now=5.0)["survey_in"]
        self.assertTrue(svin["valid"])
        self.assertFalse(svin["active"])


if __name__ == "__main__":
    unittest.main()
