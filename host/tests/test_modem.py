import struct
import time
import unittest

from host.mowgli_lora.metrics import Metrics, health_for_role
from host.mowgli_lora.modem import ModemTransport
from tools.lora_usb import protocol


class FakeSerial:
    def __init__(self):
        self.input = bytearray()
        self.output = bytearray()
        self.closed = False

    def read(self, _size):
        data, self.input = bytes(self.input), bytearray()
        return data

    def write(self, raw):
        self.output.extend(raw)
        return len(raw)

    def close(self):
        self.closed = True


class ModemTransportTest(unittest.TestCase):
    def _info(
        self, session, sequence, boot, *, radio_ready=1, profile=1, capabilities=15
    ):
        payload = struct.pack(
            ">6sI I H B B I",
            b"ABCDEF",
            boot,
            capabilities,
            200,
            radio_ready,
            profile,
            0,
        )
        return protocol.encode_frame(protocol.INFO, session, sequence, payload)

    def test_boot_change_on_current_hello_completes_without_double_handshake(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        self.assertTrue(modem.connected)
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        modem._restart_host_session("test reboot")
        current_session = modem.session
        hello_sequence = next(iter(modem.pending))
        serial.output.clear()
        serial.input.extend(self._info(current_session, hello_sequence, 12))
        modem.tick()
        self.assertEqual(current_session, modem.session)
        self.assertTrue(modem.ready_for_send)
        stats = modem.metrics.snapshot()
        self.assertEqual(1, stats["modem_boot_id_changes"])
        self.assertFalse(modem.pending)
        self.assertEqual(b"", bytes(serial.output))

    def test_diagnostics_are_exposed_as_stage_metrics(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = 0.0
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        diagnostics = protocol.encode_frame(
            protocol.DIAGNOSTICS,
            modem.session,
            2,
            b"".join(value.to_bytes(4, "big") for value in range(10)),
        )
        serial.input.extend(diagnostics)
        modem.tick()
        self.assertEqual(6, modem.metrics.snapshot()["modem_rx_event_queued"])

    def test_info_clears_hello_pending(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        self.assertEqual(1, len(modem.pending))
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        self.assertFalse(modem.pending)

    def test_partial_serial_writes_are_completed(self):
        class PartialSerial(FakeSerial):
            def write(self, raw):
                part = raw[:2]
                self.output.extend(part)
                return len(part)

        serial = PartialSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        decoded = protocol.StreamDecoder().feed(bytes(serial.output))
        self.assertEqual(protocol.HELLO, decoded[0].msg_type)

    def test_wrong_session_diagnostics_starts_new_hello(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        old_session = modem.session
        sequence = next(iter(modem.pending))
        error = protocol.encode_frame(
            protocol.ERROR,
            old_session,
            sequence,
            struct.pack(">HhB", 4, 0, protocol.GET_DIAGNOSTICS),
        )
        serial.input.extend(error)
        modem.tick()
        self.assertNotEqual(old_session, modem.session)
        self.assertFalse(modem.handshake_complete)
        self.assertEqual(1, modem.metrics.snapshot()["modem_wrong_session_recoveries"])

    def test_disconnect_then_reconnect(self):
        serials = [FakeSerial(), FakeSerial()]
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            reconnect_seconds=0,
            serial_factory=lambda *_args, **_kwargs: serials.pop(0),
        )
        modem.tick()
        modem.serial.read = lambda _size: (_ for _ in ()).throw(OSError("gone"))
        modem.tick()
        self.assertFalse(modem.connected)
        modem.tick()
        self.assertTrue(modem.connected)
        self.assertEqual(2, modem.metrics.snapshot()["usb_reconnects"])

    def test_disconnect_resets_connection_and_handshake_gauges_immediately(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        serial.read = lambda _size: (_ for _ in ()).throw(OSError("gone"))
        modem.tick()
        values = modem.metrics.snapshot()
        self.assertEqual(0, values["modem_connected"])
        self.assertEqual(0, values["modem_handshake_complete"])
        self.assertEqual(0, values["modem_ready_for_send"])

    def test_disconnect_after_radio_accept_is_uncertain_not_failed(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick(diagnostics_idle=False)
        sequence = modem.send_air(b"payload")
        serial.read = lambda _size: (_ for _ in ()).throw(OSError("gone"))

        modem.tick(diagnostics_idle=False)

        self.assertEqual([(sequence, None)], modem.take_tx_outcomes())
        self.assertEqual(1, modem.metrics.snapshot()["radio_send_disconnect_uncertain"])
        self.assertFalse(modem.connected)

    def test_diagnostics_do_not_compete_with_application_work(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        serial.output.clear()
        modem._last_diagnostics = 0.0
        modem.tick(diagnostics_idle=False)
        self.assertEqual(b"", bytes(serial.output))
        modem.tick(diagnostics_idle=True)
        decoded = protocol.StreamDecoder().feed(bytes(serial.output))
        self.assertEqual(
            [protocol.GET_DIAGNOSTICS], [frame.msg_type for frame in decoded]
        )

    def test_radio_write_error_is_contained_and_clears_pending_events(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        modem.received.append(b"already-decoded")
        serial.write = lambda _raw: (_ for _ in ()).throw(OSError("gone"))
        self.assertIsNone(modem.send_air(b"payload"))
        self.assertFalse(modem.connected)
        self.assertEqual([], modem.tick())
        self.assertEqual(1, modem.metrics.snapshot()["radio_send_usb_write_failures"])

    def test_wrong_session_radio_error_fails_and_immediately_rehandshakes(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        sequence = modem.send_air(b"payload")
        self.assertIsNotNone(sequence)
        old_session = modem.session
        serial.input.extend(
            protocol.encode_frame(
                protocol.ERROR,
                old_session,
                sequence,
                struct.pack(">HhB", 4, 0, protocol.RADIO_SEND),
            )
        )
        modem.tick(diagnostics_idle=False)
        self.assertNotEqual(old_session, modem.session)
        self.assertFalse(modem.handshake_complete)
        self.assertEqual([(sequence, False)], modem.take_tx_outcomes())

    def test_unexpected_reply_cannot_remove_radio_send_pending(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        sequence = modem.send_air(b"payload")
        self.assertIsNotNone(sequence)
        serial.input.extend(
            protocol.encode_frame(
                protocol.DIAGNOSTICS,
                modem.session,
                sequence,
                b"\0" * 40,
            )
        )
        modem.tick(diagnostics_idle=False)
        self.assertIn(sequence, modem.pending)
        self.assertEqual(1, modem.metrics.snapshot()["usb_unexpected_diagnostics"])

    def test_info_requires_a_correlated_hello_and_cannot_consume_radio_send(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        sequence = modem.send_air(b"payload")
        serial.input.extend(self._info(modem.session, sequence, 99))
        modem.tick(diagnostics_idle=False)
        self.assertIn(sequence, modem.pending)
        self.assertEqual(11, modem.boot_id)
        self.assertEqual(1, modem.metrics.snapshot()["usb_unexpected_info"])

    def test_every_physical_reopen_uses_a_fresh_host_session(self):
        serials = [FakeSerial(), FakeSerial()]
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            reconnect_seconds=0,
            serial_factory=lambda *_args, **_kwargs: serials.pop(0),
        )
        modem.tick()
        first_session = modem.session
        modem.serial.read = lambda _size: (_ for _ in ()).throw(OSError("gone"))
        modem.tick()
        modem.tick()
        self.assertNotEqual(first_session, modem.session)
        frames = protocol.StreamDecoder().feed(bytes(modem.serial.output))
        self.assertEqual(
            [(protocol.HELLO, modem.session)], [(f.msg_type, f.session) for f in frames]
        )

    def test_hello_timeout_error_and_malformed_info_retry_fresh_sessions(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        sequence = next(iter(modem.pending))
        modem.pending[sequence] = (protocol.HELLO, time.monotonic() - 4)
        first_session = modem.session
        modem.tick()
        self.assertNotEqual(first_session, modem.session)
        sequence = next(iter(modem.pending))
        second_session = modem.session
        serial.input.extend(
            protocol.encode_frame(
                protocol.ERROR,
                second_session,
                sequence,
                struct.pack(">HhB", 3, 0, protocol.HELLO),
            )
        )
        modem.tick()
        self.assertNotEqual(second_session, modem.session)
        sequence = next(iter(modem.pending))
        third_session = modem.session
        serial.input.extend(
            protocol.encode_frame(protocol.INFO, third_session, sequence, b"bad")
        )
        modem.tick()
        self.assertNotEqual(third_session, modem.session)
        self.assertEqual(1, modem.metrics.snapshot()["hello_timeouts"])
        self.assertEqual(1, modem.metrics.snapshot()["hello_errors"])
        self.assertEqual(1, modem.metrics.snapshot()["hello_invalid_info"])

    def test_radio_ready_from_info_gates_sends(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        serial.input.extend(self._info(modem.session, 1, 11, radio_ready=0))
        modem.tick(diagnostics_idle=False)
        self.assertTrue(modem.handshake_complete)
        self.assertFalse(modem.ready_for_send)
        self.assertEqual(0, modem.metrics.snapshot()["modem_radio_ready"])

    def test_malformed_tx_result_is_not_successful(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        sequence = modem.send_air(b"payload")
        serial.input.extend(
            protocol.encode_frame(
                protocol.RADIO_TX_RESULT, modem.session, sequence, b"bad"
            )
        )
        modem.tick(diagnostics_idle=False)
        self.assertEqual([(sequence, False)], modem.take_tx_outcomes())
        self.assertEqual(1, modem.metrics.snapshot()["radio_tx_result_decode_failures"])

    def test_radio_send_timeout_is_uncertain_and_late_result_is_observed(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick(diagnostics_idle=False)
        sequence = modem.send_air(b"payload")
        session = modem.session
        modem.pending[sequence] = (protocol.RADIO_SEND, time.monotonic() - 4)

        modem.tick(diagnostics_idle=False)

        self.assertEqual(session, modem.session)
        self.assertEqual([(sequence, None)], modem.take_tx_outcomes())
        self.assertTrue(modem.handshake_complete)
        self.assertTrue(modem.ready_for_send)
        snapshot = modem.metrics.snapshot()
        self.assertEqual(1, snapshot["radio_send_timeouts"])
        self.assertEqual(1, snapshot["usb_response_timeouts"])

        next_sequence = modem.send_air(b"next")
        serial.input.extend(
            protocol.encode_frame(
                protocol.RADIO_TX_RESULT,
                session,
                sequence,
                struct.pack(">III", 11, 22, 33),
            )
            + protocol.encode_frame(
                protocol.RADIO_TX_RESULT,
                session,
                next_sequence,
                struct.pack(">III", 11, 23, 34),
            )
        )
        modem.tick(diagnostics_idle=False)
        self.assertEqual([(next_sequence, True)], modem.take_tx_outcomes())
        self.assertEqual(1, modem.metrics.snapshot()["radio_tx_late_completed"])
        self.assertNotIn("usb_unexpected_radio_tx_result", modem.metrics.snapshot())

    def test_late_error_for_timed_out_send_does_not_consume_newer_request(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick(diagnostics_idle=False)
        sequence = modem.send_air(b"payload")
        modem.pending[sequence] = (protocol.RADIO_SEND, time.monotonic() - 4)
        modem.tick(diagnostics_idle=False)
        modem.take_tx_outcomes()

        next_sequence = modem.send_air(b"next")
        serial.input.extend(
            protocol.encode_frame(
                protocol.ERROR,
                modem.session,
                sequence,
                struct.pack(">HhB", 8, 0, protocol.RADIO_SEND),
            )
        )
        modem.tick(diagnostics_idle=False)

        self.assertIn(next_sequence, modem.pending)
        self.assertEqual([], modem.take_tx_outcomes())
        self.assertEqual(1, modem.metrics.snapshot()["radio_tx_late_errors"])

    def test_radio_timeout_tombstones_are_bounded_and_expire(self):
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: FakeSerial(),
        )
        for sequence in range(modem.MAX_LATE_RADIO_RESULTS + 2):
            modem._remember_timed_out_radio(sequence, 10.0)
        self.assertEqual(modem.MAX_LATE_RADIO_RESULTS, len(modem._timed_out_radio))
        self.assertEqual(
            2,
            modem.metrics.snapshot()["radio_tx_timeout_tombstones_evicted"],
        )

        modem._expire_timed_out_radio(10.0 + modem.LATE_RADIO_RESULT_TTL_S + 0.1)
        self.assertFalse(modem._timed_out_radio)
        self.assertEqual(
            modem.MAX_LATE_RADIO_RESULTS,
            modem.metrics.snapshot()["radio_tx_timeout_tombstones_expired"],
        )

    def test_sequence_wrap_rotates_before_any_new_radio_request(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        old_session = modem.session
        modem.sequence = 0xFFFFFFFF
        self.assertIsNone(modem.send_air(b"payload"))
        self.assertNotEqual(old_session, modem.session)
        self.assertFalse(modem.handshake_complete)
        self.assertEqual(protocol.HELLO, next(iter(modem.pending.values()))[0])

    def test_radio_rx_metadata_is_aligned_with_payloads(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        for rssi, snr, payload in ((-9750, 625, b"one"), (-11000, -250, b"two")):
            header = struct.pack(">IIhhI", 7, 1, rssi, snr, 0)
            serial.input.extend(
                protocol.encode_frame(
                    protocol.RADIO_RX, modem.session, 0, header + payload
                )
            )
        self.assertEqual([b"one", b"two"], modem.tick())
        self.assertEqual([(-97.5, 6.25), (-110.0, -2.5)], modem.last_rx_metadata)
        self.assertEqual([], modem.tick())
        self.assertEqual([], modem.last_rx_metadata)

    def test_continuous_radio_rx_defers_diagnostics_polling(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11))
        modem.tick()
        serial.output.clear()
        modem._last_diagnostics = 0.0
        serial.input.extend(
            protocol.encode_frame(
                protocol.RADIO_RX,
                modem.session,
                0,
                b"\0" * 16 + b"payload",
            )
        )
        modem.tick(diagnostics_idle=True)
        self.assertEqual(b"", bytes(serial.output))
        modem._last_radio_rx = 0.0
        modem.tick(diagnostics_idle=True)
        frames = protocol.StreamDecoder().feed(bytes(serial.output))
        self.assertEqual(
            [protocol.GET_DIAGNOSTICS], [frame.msg_type for frame in frames]
        )

    BAND_P_CAPS = 0x37  # opaque, rx metrics, tx result, regulated, radio config

    def _band_p_modem(self, allowed=(2, 3), profile=2):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
            allowed_profiles=allowed,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(
            self._info(
                modem.session, 1, 11, profile=profile, capabilities=self.BAND_P_CAPS
            )
        )
        modem.tick()
        return serial, modem

    def _radio_config_payload(self, sf=5):
        return protocol.encode_radio_config(
            protocol.RadioConfig(869_850_000, 250_000, sf, 5, 12, 4, 215, 0, 400)
        )

    def test_radio_config_is_fetched_once_after_hello_within_command_window(self):
        serial, modem = self._band_p_modem()
        self.assertEqual(2, modem.profile_id)
        self.assertEqual("P_SF5_BW250", modem.profile_name)
        self.assertEqual(self.BAND_P_CAPS, modem.capabilities)
        # The one-command window is busy until RADIO_CONFIG arrives.
        self.assertFalse(modem.ready_for_send)
        sent = protocol.StreamDecoder().feed(bytes(serial.output))
        self.assertEqual(
            [protocol.HELLO, protocol.GET_RADIO_CONFIG], [f.msg_type for f in sent]
        )
        sequence = next(iter(modem.pending))
        serial.output.clear()
        serial.input.extend(
            protocol.encode_frame(
                protocol.RADIO_CONFIG,
                modem.session,
                sequence,
                self._radio_config_payload(),
            )
        )
        modem.tick()
        self.assertTrue(modem.ready_for_send)
        self.assertEqual(400, modem.radio_config.erp_cdbm)
        snapshot = modem.metrics.snapshot()
        self.assertEqual(2, snapshot["modem_profile_id"])
        self.assertEqual(869_850_000, snapshot["radio_frequency_hz"])
        self.assertEqual(400, snapshot["radio_erp_cdbm"])
        self.assertEqual(0, snapshot["modem_profile_blocked"])
        # Not requested again within the session.
        modem._last_diagnostics = time.monotonic()
        modem.tick()
        self.assertNotIn(
            protocol.GET_RADIO_CONFIG,
            [f.msg_type for f in protocol.StreamDecoder().feed(bytes(serial.output))],
        )

    def test_radio_config_not_requested_without_capability_bit(self):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(self._info(modem.session, 1, 11, capabilities=15))
        modem.tick()
        self.assertFalse(modem.pending)
        self.assertIsNone(modem.radio_config)
        self.assertEqual(1, modem.profile_id)
        self.assertTrue(modem.ready_for_send)

    def test_radio_config_error_timeout_and_garbage_do_not_wedge_session(self):
        serial, modem = self._band_p_modem()
        sequence = next(iter(modem.pending))
        serial.input.extend(
            protocol.encode_frame(
                protocol.RADIO_CONFIG, modem.session, sequence, b"short"
            )
        )
        modem.tick()
        self.assertEqual(1, modem.metrics.snapshot()["radio_config_decode_failures"])
        self.assertIsNone(modem.radio_config)
        self.assertTrue(modem.ready_for_send)
        # An unsolicited RADIO_CONFIG is ignored.
        serial.input.extend(
            protocol.encode_frame(
                protocol.RADIO_CONFIG, modem.session, 99, self._radio_config_payload()
            )
        )
        modem.tick()
        self.assertEqual(1, modem.metrics.snapshot()["usb_unexpected_radio_config"])
        # A timed-out request releases the window.
        serial, modem = self._band_p_modem()
        sequence = next(iter(modem.pending))
        modem.pending[sequence] = (protocol.GET_RADIO_CONFIG, time.monotonic() - 10)
        modem.tick()
        self.assertFalse(modem.pending)
        self.assertEqual(1, modem.metrics.snapshot()["radio_config_timeouts"])
        self.assertTrue(modem.ready_for_send)

    def test_radio_config_is_refetched_after_fresh_session(self):
        serial, modem = self._band_p_modem()
        modem._restart_host_session("test")
        self.assertIsNone(modem.profile_id)
        self.assertIsNone(modem.profile_name)
        self.assertIsNone(modem.radio_config)
        hello = next(iter(modem.pending))
        serial.input.extend(
            self._info(
                modem.session, hello, 11, profile=3, capabilities=self.BAND_P_CAPS
            )
        )
        modem.tick()
        self.assertEqual(3, modem.profile_id)
        self.assertEqual(
            [protocol.GET_RADIO_CONFIG], [typ for typ, _ in modem.pending.values()]
        )

    def test_disallowed_profile_blocks_sends_and_flags_health(self):
        serial, modem = self._band_p_modem(allowed=(2, 3), profile=1)
        sequence = next(iter(modem.pending))
        modem.pending.clear()  # drop the (unneeded) RADIO_CONFIG request
        self.assertFalse(modem.profile_allowed)
        self.assertFalse(modem.ready_for_send)
        serial.output.clear()
        self.assertIsNone(modem.send_air(b"rtcm"))
        self.assertEqual(b"", bytes(serial.output))
        snapshot = modem.metrics.snapshot()
        self.assertEqual(1, snapshot["modem_profile_blocked"])
        self.assertEqual(1, snapshot["radio_profile_not_allowed"])
        self.assertEqual(1, snapshot["radio_send_blocked_profile_not_allowed"])
        healthy, checks = health_for_role(modem.metrics, "robot")
        self.assertFalse(healthy)
        self.assertFalse(checks["radio_profile_allowed"])
        self.assertIsNotNone(sequence)

    def test_allowed_profile_and_unguarded_transport_send(self):
        _, modem = self._band_p_modem(allowed=(3,), profile=3)
        modem.pending.clear()
        self.assertTrue(modem.ready_for_send)
        _, modem = self._band_p_modem(allowed=None, profile=1)
        modem.pending.clear()
        self.assertTrue(modem.ready_for_send)

    BAND_O_CAPS = 0x77  # band P capabilities plus the airtime governor

    def _airtime_payload(self, **changes):
        fields = {
            "window_s": 3600,
            "bucket_s": 10,
            "limit_ms": 360_000,
            "budget_ms": 324_000,
            "used_ms": 24_000,
            "remaining_ms": 300_000,
            "warmup_remaining_ms": 0,
            "refused": 0,
            "overruns": 0,
            "charged_total_ms": 24_000,
        }
        fields.update(changes)
        return protocol.encode_airtime(protocol.AirtimeStatus(**fields))

    def _band_o_modem(self, allowed=(4,), capabilities=BAND_O_CAPS):
        serial = FakeSerial()
        modem = ModemTransport(
            "/dev/serial/by-id/test",
            Metrics(),
            serial_factory=lambda *_args, **_kwargs: serial,
            allowed_profiles=allowed,
        )
        modem.tick()
        modem._last_diagnostics = time.monotonic()
        serial.input.extend(
            self._info(modem.session, 1, 11, profile=4, capabilities=capabilities)
        )
        modem.tick()
        return serial, modem

    def _answer(self, serial, modem, msg_type, payload):
        sequence = next(iter(modem.pending))
        serial.input.extend(
            protocol.encode_frame(msg_type, modem.session, sequence, payload)
        )
        modem.tick()
        return sequence

    def test_band_o_modem_reports_airtime_after_radio_config(self):
        serial, modem = self._band_o_modem()
        self.assertTrue(modem.airtime_governed)
        self.assertTrue(modem.profile_allowed)
        self.assertEqual("O_SF5_BW125", modem.profile_name)
        serial.output.clear()
        self._answer(serial, modem, protocol.RADIO_CONFIG, self._radio_config_payload())
        sent = protocol.StreamDecoder().feed(bytes(serial.output))
        self.assertEqual([protocol.GET_AIRTIME], [f.msg_type for f in sent])
        self.assertFalse(modem.ready_for_send)
        self._answer(serial, modem, protocol.AIRTIME, self._airtime_payload())
        self.assertTrue(modem.ready_for_send)
        self.assertEqual(300_000, modem.airtime.remaining_ms)
        snapshot = modem.metrics.snapshot()
        self.assertEqual(1, snapshot["modem_airtime_governed"])
        self.assertEqual(324_000, snapshot["modem_airtime_budget_ms"])
        self.assertEqual(24_000, snapshot["modem_airtime_used_ms"])
        self.assertEqual(300_000, snapshot["modem_airtime_remaining_ms"])
        self.assertEqual(0, snapshot["modem_profile_blocked"])
        # Idle polls alternate: AIRTIME every AIRTIME_POLL_S, else diagnostics.
        serial.output.clear()
        modem._last_airtime = time.monotonic() - modem.AIRTIME_POLL_S - 1
        modem._last_diagnostics = 0.0
        modem.tick()
        self.assertEqual(
            [protocol.GET_AIRTIME], [typ for typ, _ in modem.pending.values()]
        )
        self._answer(
            serial, modem, protocol.AIRTIME, self._airtime_payload(used_ms=30_000)
        )
        self.assertEqual(30_000, modem.metrics.snapshot()["modem_airtime_used_ms"])
        modem.tick()
        self.assertEqual(
            [protocol.GET_DIAGNOSTICS], [typ for typ, _ in modem.pending.values()]
        )

    def test_airtime_ledger_fields_become_metrics(self):
        serial, modem = self._band_o_modem()
        self._answer(serial, modem, protocol.RADIO_CONFIG, self._radio_config_payload())
        self._answer(serial, modem, protocol.AIRTIME, self._airtime_payload())
        snapshot = modem.metrics.snapshot()
        self.assertNotIn("modem_airtime_ledger_state", snapshot)
        self.assertNotIn("modem_airtime_ledger_writes", snapshot)
        modem._last_airtime = time.monotonic() - modem.AIRTIME_POLL_S - 1
        modem.tick()
        self._answer(
            serial,
            modem,
            protocol.AIRTIME,
            self._airtime_payload(
                ledger_state=protocol.LEDGER_RESTORED,
                ledger_reservation_ms=10_000,
                ledger_writes=33,
                ledger_write_failures=2,
            ),
        )
        self.assertEqual(protocol.LEDGER_RESTORED, modem.airtime.ledger_state)
        snapshot = modem.metrics.snapshot()
        self.assertEqual(1, snapshot["modem_airtime_ledger_state"])
        self.assertEqual(10_000, snapshot["modem_airtime_ledger_reservation_ms"])
        self.assertEqual(33, snapshot["modem_airtime_ledger_writes"])
        self.assertEqual(2, snapshot["modem_airtime_ledger_write_failures"])
        self.assertEqual(24_000, snapshot["modem_airtime_used_ms"])

    def test_band_p_modem_never_polls_airtime(self):
        serial, modem = self._band_p_modem()
        self._answer(serial, modem, protocol.RADIO_CONFIG, self._radio_config_payload())
        modem._last_diagnostics = 0.0
        modem.tick()
        sent = [f.msg_type for f in protocol.StreamDecoder().feed(bytes(serial.output))]
        self.assertNotIn(protocol.GET_AIRTIME, sent)
        self.assertIn(protocol.GET_DIAGNOSTICS, sent)
        self.assertIsNone(modem.airtime)
        self.assertNotIn("modem_airtime_hold", modem.metrics.snapshot())

    def test_band_o_profile_without_governor_is_never_used(self):
        for allowed in ((4,), None):
            serial, modem = self._band_o_modem(
                allowed=allowed, capabilities=self.BAND_P_CAPS
            )
            modem.pending.clear()
            self.assertTrue(modem.governor_missing)
            self.assertFalse(modem.profile_allowed)
            self.assertFalse(modem.ready_for_send)
            serial.output.clear()
            self.assertIsNone(modem.send_air(b"rtcm"))
            self.assertEqual(b"", bytes(serial.output))
            snapshot = modem.metrics.snapshot()
            self.assertEqual(1, snapshot["modem_profile_blocked"])
            self.assertEqual(1, snapshot["radio_profile_governor_missing"])
            self.assertFalse(health_for_role(modem.metrics, "robot")[0])

    def test_band_o_is_not_allowed_by_default_profiles(self):
        _, modem = self._band_o_modem(allowed=(2, 3))
        self.assertFalse(modem.governor_missing)
        self.assertFalse(modem.profile_allowed)
        self.assertEqual(1, modem.metrics.snapshot()["radio_profile_not_allowed"])

    def test_airtime_refusal_keeps_the_session_and_pauses_sends(self):
        serial, modem = self._band_o_modem()
        self._answer(serial, modem, protocol.RADIO_CONFIG, self._radio_config_payload())
        self._answer(serial, modem, protocol.AIRTIME, self._airtime_payload())
        session = modem.session
        sequence = modem.send_air(b"rtcm")
        self.assertIsNotNone(sequence)
        serial.input.extend(
            protocol.encode_frame(
                protocol.ERROR,
                session,
                sequence,
                struct.pack(
                    ">HhB",
                    protocol.ERROR_CODE_AIRTIME_EXHAUSTED,
                    120,
                    protocol.RADIO_SEND,
                ),
            )
        )
        modem.tick()
        self.assertEqual([(sequence, False)], modem.take_tx_outcomes())
        self.assertEqual(session, modem.session)
        self.assertTrue(modem.handshake_complete)
        self.assertTrue(modem.radio_ready)
        self.assertTrue(modem.airtime_hold)
        self.assertFalse(modem.ready_for_send)
        serial.output.clear()
        self.assertIsNone(modem.send_air(b"rtcm"))
        self.assertEqual(b"", bytes(serial.output))
        snapshot = modem.metrics.snapshot()
        self.assertEqual(1, snapshot["radio_send_airtime_refused"])
        self.assertEqual(1, snapshot["radio_send_airtime_hold"])
        self.assertEqual(120, snapshot["modem_airtime_retry_after_s"])
        self.assertEqual(1, snapshot["modem_airtime_hold"])
        self.assertNotIn("modem_errors", snapshot)
        healthy, checks = health_for_role(modem.metrics, "robot")
        self.assertTrue(healthy, checks)
        # The refusal triggers a fresh budget report.
        self.assertEqual(
            [protocol.GET_AIRTIME], [typ for typ, _ in modem.pending.values()]
        )
        self._answer(
            serial,
            modem,
            protocol.AIRTIME,
            self._airtime_payload(used_ms=324_000, remaining_ms=0, refused=1),
        )
        self.assertEqual(0, modem.metrics.snapshot()["modem_airtime_remaining_ms"])
        self.assertEqual(1, modem.metrics.snapshot()["modem_airtime_refused"])
        # The pause is capped, then sends resume on the same session.
        remaining = modem._airtime_hold_until - time.monotonic()
        self.assertLessEqual(remaining, modem.AIRTIME_HOLD_MAX_S)
        modem._airtime_hold_until = time.monotonic() - 0.01
        self.assertTrue(modem.ready_for_send)
        self.assertIsNotNone(modem.send_air(b"rtcm"))
        self.assertEqual(session, modem.session)

    def test_other_send_errors_still_count_as_modem_errors(self):
        serial, modem = self._band_o_modem()
        self._answer(serial, modem, protocol.RADIO_CONFIG, self._radio_config_payload())
        self._answer(serial, modem, protocol.AIRTIME, self._airtime_payload())
        sequence = modem.send_air(b"rtcm")
        serial.input.extend(
            protocol.encode_frame(
                protocol.ERROR,
                modem.session,
                sequence,
                struct.pack(">HhB", 8, -2, protocol.RADIO_SEND),
            )
        )
        modem.tick()
        self.assertEqual([(sequence, False)], modem.take_tx_outcomes())
        self.assertFalse(modem.airtime_hold)
        self.assertEqual(1, modem.metrics.snapshot()["modem_errors"])

    def test_airtime_garbage_unexpected_and_timeout_do_not_wedge(self):
        serial, modem = self._band_o_modem()
        self._answer(serial, modem, protocol.RADIO_CONFIG, self._radio_config_payload())
        self._answer(serial, modem, protocol.AIRTIME, b"short")
        self.assertIsNone(modem.airtime)
        self.assertEqual(1, modem.metrics.snapshot()["airtime_decode_failures"])
        self.assertTrue(modem.ready_for_send)
        serial.input.extend(
            protocol.encode_frame(
                protocol.AIRTIME, modem.session, 99, self._airtime_payload()
            )
        )
        modem.tick()
        self.assertEqual(1, modem.metrics.snapshot()["usb_unexpected_airtime"])
        modem._last_airtime = 0.0
        modem.tick()
        sequence = next(iter(modem.pending))
        modem.pending[sequence] = (protocol.GET_AIRTIME, time.monotonic() - 10)
        modem.tick()
        self.assertEqual(1, modem.metrics.snapshot()["airtime_timeouts"])
        self.assertNotIn(sequence, modem.pending)

    def test_blocked_state_clears_on_disconnect(self):
        _, modem = self._band_p_modem(allowed=(2,), profile=3)
        self.assertEqual(1, modem.metrics.snapshot()["modem_profile_blocked"])
        modem._disconnect()
        self.assertEqual(0, modem.metrics.snapshot()["modem_profile_blocked"])
        self.assertEqual(0, modem.metrics.snapshot()["modem_profile_id"])
