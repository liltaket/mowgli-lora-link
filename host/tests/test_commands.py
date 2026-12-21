import os
import unittest

from host.mowgli_lora.commands import (
    BaseCommandController,
    FakeExecutor,
    RobotCommandHandler,
)
from host.mowgli_lora.metrics import Metrics
from host.tests.secure_support import (
    Clock,
    PairedContextDirs,
    requires_aiocoap,
    requires_non_root,
    simulate_crash,
)
from tools.lora_usb import application
from tools.lora_usb.profiles import BAND_2G4_PROFILE_ID, link_timing_for


class BaseControllerWithoutContextTest(unittest.TestCase):
    def test_disabled_and_disallowed_commands_are_refused_before_queueing(self):
        controller = BaseCommandController(None, ("stop", "home"), 4000, Metrics())
        self.assertEqual(
            (403, {"error": "commands_disabled"}), controller.submit("stop")
        )
        self.assertIsNone(controller.next_packet(0.0))
        self.assertTrue(controller.idle)

    def test_allowlist_and_expiry_are_validated(self):
        with self.assertRaises(ValueError):
            BaseCommandController(None, ("stop", "reset"), 4000, Metrics())
        for expiry in (0, 5001):
            with self.assertRaises(ValueError):
                BaseCommandController(None, ("stop",), expiry, Metrics())
        with self.assertRaises(ValueError):
            RobotCommandHandler(None, ("goto",), FakeExecutor(), Metrics())


@requires_aiocoap
class CommandFlowTest(unittest.TestCase):
    """Base controller and robot handler over real OSCORE contexts."""

    def setUp(self):
        from host.mowgli_lora.secure import SecureContext

        self.SecureContext = SecureContext
        self.dirs = PairedContextDirs()
        self.addCleanup(self.dirs.cleanup)
        self.clock = Clock()
        self.base_metrics = Metrics()
        self.base_context = self.open("base")
        self.controller = BaseCommandController(
            self.base_context,
            ("stop", "home", "start"),
            4000,
            self.base_metrics,
            monotonic=self.clock,
            wall=self.clock,
        )
        self.start_robot(("stop", "home"))

    def open(self, role):
        directory = self.dirs.base_dir if role == "base" else self.dirs.robot_dir
        context = self.SecureContext(directory, role)
        self.addCleanup(context.close)
        return context

    def start_robot(self, allow, executor=None):
        self.robot_metrics = Metrics()
        self.robot_context = self.open("robot")
        self.executor = executor or FakeExecutor(monotonic=self.clock)
        self.handler = RobotCommandHandler(
            self.robot_context, allow, self.executor, self.robot_metrics
        )

    def restart_robot(self, allow=("stop", "home")):
        self.robot_context.close()
        self.start_robot(allow)

    def challenge(self):
        now = self.clock.now
        value, body = self.handler.challenge_body(now)
        self.handler.challenge_sent(value, now)
        self.controller.on_challenge(application.decode_challenge(body), now)
        return value

    def next_request(self):
        packet = self.controller.next_packet(self.clock.now)
        self.assertIsNotNone(packet)
        body, attempt = packet
        self.controller.sent(attempt, True)
        return body

    def robot_handles(self, body):
        self.handler.handle_request(body, self.clock.now)
        self.handler.poll(self.clock.now)
        return self.handler.take_response()

    def submit(self, command):
        status, document = self.controller.submit(command)
        self.assertEqual(202, status, document)
        return document["id"]

    def state(self, record_id):
        record = self.controller.get(record_id)
        return record["state"], record["result"]

    def count(self, metrics, name):
        return metrics.snapshot().get(name, 0)

    # -- nominal -------------------------------------------------------------

    def test_command_is_applied_once_and_acknowledged(self):
        record_id = self.submit("stop")
        self.assertEqual(("pending", None), self.state(record_id))
        self.challenge()
        body = self.next_request()
        self.assertEqual(("sent", None), self.state(record_id))
        response = self.robot_handles(body)
        self.assertEqual([(record_id, "stop")], self.executor.calls)
        self.assertTrue(self.controller.on_response(response, self.clock.now))
        self.assertEqual(("acked", "applied"), self.state(record_id))
        self.assertTrue(self.controller.idle)

    def test_command_waits_for_a_challenge_then_fails_closed(self):
        record_id = self.submit("home")
        self.assertIsNone(self.controller.next_packet(self.clock.now))
        self.clock.advance(BaseCommandController.CHALLENGE_WAIT_S + 0.1)
        self.controller.tick(self.clock.now)
        self.assertEqual(("failed", "no_challenge"), self.state(record_id))
        self.assertEqual([], self.executor.calls)

    def test_newer_request_supersedes_an_untransmitted_one(self):
        first = self.submit("start")
        second = self.submit("stop")
        self.assertEqual(("failed", "superseded"), self.state(first))
        self.challenge()
        self.robot_handles(self.next_request())
        self.assertEqual([(second, "stop")], self.executor.calls)

    def test_newer_request_supersedes_an_active_but_unsent_one(self):
        # next_packet activates HOME while it still waits for a challenge; a
        # later STOP must replace it rather than queue behind it.
        first = self.submit("home")
        self.assertIsNone(self.controller.next_packet(self.clock.now))
        second = self.submit("stop")
        self.assertEqual(("failed", "superseded"), self.state(first))
        self.challenge()
        self.robot_handles(self.next_request())
        self.assertEqual([(second, "stop")], self.executor.calls)

    def test_transmitted_command_is_not_superseded(self):
        first = self.submit("home")
        self.challenge()
        self.next_request()
        second = self.submit("stop")
        self.assertEqual(("sent", None), self.state(first))
        self.assertEqual(("pending", None), self.state(second))

    def test_forged_challenge_lifetime_cannot_break_command_encoding(self):
        # An unauthenticated challenge claiming 65.535 s and refreshed later
        # must neither crash the scheduler nor yield an issued time the robot
        # would never accept.
        forged = application.Challenge(0x01020304, b"F" * 8, 0xFFFF, 0)
        self.controller.on_challenge(forged, self.clock.now)
        self.clock.advance(60.0)
        self.controller.on_challenge(forged, self.clock.now)
        self.clock.advance(6.0)
        record_id = self.submit("stop")
        self.assertIsNone(self.controller.next_packet(self.clock.now))
        self.clock.advance(BaseCommandController.CHALLENGE_WAIT_S + 0.1)
        self.controller.tick(self.clock.now)
        self.assertEqual(("failed", "no_challenge"), self.state(record_id))
        self.assertEqual([], self.executor.calls)

    # -- retries and replay ----------------------------------------------------

    def test_retry_is_idempotent_and_uses_a_fresh_oscore_sequence(self):
        record_id = self.submit("stop")
        self.challenge()
        first = self.next_request()
        lost_response = self.robot_handles(first)
        self.assertIsNotNone(lost_response)
        # The first ACK is lost on air; the base retries at +300 ms.
        self.assertIsNone(self.controller.next_packet(self.clock.now + 0.1))
        self.clock.advance(0.3)
        retry = self.next_request()
        self.assertNotEqual(first, retry)
        self.assertNotEqual(first[4:6], retry[4:6])  # new token
        response = self.robot_handles(retry)
        self.assertEqual([(record_id, "stop")], self.executor.calls)
        self.assertEqual(
            1, self.count(self.robot_metrics, "command_requests_duplicate")
        )
        self.assertTrue(self.controller.on_response(response, self.clock.now))
        self.assertEqual(("acked", "applied"), self.state(record_id))
        # The late first ACK no longer matches anything active.
        self.assertFalse(self.controller.on_response(lost_response, self.clock.now))

    def test_at_most_three_attempts(self):
        self.submit("stop")
        self.challenge()
        start = self.clock.now
        bodies = [self.next_request()]
        for offset in (0.29, 0.3, 0.69, 0.7, 1.5, 3.0):
            packet = self.controller.next_packet(start + offset)
            if packet is not None:
                self.controller.sent(packet[1], True)
                bodies.append((offset, packet[0]))
        self.assertEqual([0.3, 0.7], [offset for offset, _ in bodies[1:]])

    def test_retries_wait_for_the_robot_quiet_time_on_slow_profiles(self):
        timing = link_timing_for(BAND_2G4_PROFILE_ID)
        ack_s = timing.airtime_s(60)
        first, second, third = timing.command_offsets_s
        request_s = timing.airtime_s(100)
        for attempt, following in ((first, second), (second, third)):
            self.assertGreater(
                following, attempt + request_s + timing.uplink_quiet_s + ack_s
            )

    def test_replay_is_rejected_without_side_effect_or_response(self):
        self.submit("stop")
        self.challenge()
        body = self.next_request()
        self.assertIsNotNone(self.robot_handles(body))
        self.assertIsNone(self.robot_handles(body))
        self.assertEqual(1, len(self.executor.calls))
        self.assertEqual(1, self.count(self.robot_metrics, "command_requests_replayed"))

    def test_replay_after_robot_restart_is_rejected(self):
        self.submit("stop")
        self.challenge()
        body = self.next_request()
        self.controller.on_response(self.robot_handles(body), self.clock.now)
        self.restart_robot()
        self.handler.poll(self.clock.now)  # rotates a new challenge
        self.assertIsNone(self.robot_handles(body))
        self.assertEqual([], self.executor.calls)
        rejected = self.count(
            self.robot_metrics, "command_requests_freshness_unproven"
        ) + self.count(self.robot_metrics, "command_requests_replayed")
        self.assertEqual(1, rejected)
        # A new command bound to the new target and challenge still works.
        record_id = self.submit("home")
        self.challenge()
        response = self.robot_handles(self.next_request())
        self.assertTrue(self.controller.on_response(response, self.clock.now))
        self.assertEqual(("acked", "applied"), self.state(record_id))
        self.assertEqual([(record_id, "home")], self.executor.calls)

    def test_counter_rollback_is_dropped_without_disabling_commands(self):
        self.submit("stop")
        self.challenge()
        body = self.next_request()
        self.robot_context.peer_high_water = 10**9
        self.assertIsNone(self.robot_handles(body))
        self.assertEqual([], self.executor.calls)
        self.assertEqual(
            1, self.count(self.robot_metrics, "command_requests_counter_rollback")
        )
        self.assertTrue(self.handler.ready)

    # -- freshness and authorization ------------------------------------------

    def test_expired_command_is_not_executed(self):
        record_id = self.submit("stop")
        self.challenge()
        body = self.next_request()
        self.clock.advance(4.5)  # past issued + 4000 ms expiry
        response = self.robot_handles(body)
        self.assertEqual([], self.executor.calls)
        self.assertTrue(self.controller.on_response(response, self.clock.now))
        self.assertEqual(("rejected", "expired"), self.state(record_id))

    def test_command_after_lost_challenge_broadcasts_keeps_its_full_expiry(self):
        for _ in range(3):  # lost on air
            value, _ = self.handler.challenge_body(self.clock.now)
            self.handler.challenge_sent(value, self.clock.now)
            self.clock.advance(RobotCommandHandler.CHALLENGE_BROADCAST_S)
        record_id = self.submit("stop")
        self.challenge()
        body = self.next_request()
        self.clock.advance(3.9)  # expiry is 4000 ms
        response = self.robot_handles(body)
        self.assertTrue(self.controller.on_response(response, self.clock.now))
        self.assertEqual(("acked", "applied"), self.state(record_id))

    def test_unclean_restart_accepts_any_live_challenge(self):
        self.submit("stop")
        self.challenge()
        self.robot_handles(self.next_request())
        simulate_crash(self.robot_context)
        self.start_robot(("stop", "home"))
        self.controller.tick(self.clock.now + 10)
        record_id = self.submit("home")
        self.challenge()
        body = self.next_request()
        # The robot broadcasts a newer challenge, which the base misses.
        self.clock.advance(RobotCommandHandler.CHALLENGE_BROADCAST_S)
        value, _ = self.handler.challenge_body(self.clock.now)
        self.handler.challenge_sent(value, self.clock.now)
        response = self.robot_handles(body)
        self.assertIsNotNone(response)
        self.assertEqual([(record_id, "home")], self.executor.calls)

    def test_stale_challenge_is_rejected(self):
        record_id = self.submit("stop")
        self.challenge()
        body = self.next_request()
        # Delivered after the challenge left the robot's 20 s lifetime.
        self.clock.advance(RobotCommandHandler.CHALLENGE_LIFETIME_S + 1)
        self.handler.poll(self.clock.now)
        self.clock.advance(RobotCommandHandler.CHALLENGE_BROADCAST_S)
        self.handler.poll(self.clock.now)
        response = self.robot_handles(body)
        self.assertEqual([], self.executor.calls)
        self.assertTrue(self.controller.on_response(response, self.clock.now))
        self.assertEqual("stale", self.state(record_id)[1])

    def test_untransmitted_challenge_cannot_be_used(self):
        record_id = self.submit("stop")
        now = self.clock.now
        _, body = self.handler.challenge_body(now)
        # The base saw the challenge but the robot never confirmed sending it.
        self.controller.on_challenge(application.decode_challenge(body), now)
        response = self.robot_handles(self.next_request())
        self.controller.on_response(response, now)
        self.assertEqual(("rejected", "stale"), self.state(record_id))
        self.assertEqual([], self.executor.calls)

    def test_forged_challenge_target_is_rejected_by_the_robot(self):
        self.submit("stop")
        self.challenge()  # initializes the robot's replay window
        self.controller.on_response(
            self.robot_handles(self.next_request()), self.clock.now
        )
        record_id = self.submit("home")
        forged = application.Challenge(
            self.handler.target ^ 0x5A5A5A5A, bytes(8), 20000, 3
        )
        self.controller.on_challenge(forged, self.clock.now)
        response = self.robot_handles(self.next_request())
        self.assertTrue(self.controller.on_response(response, self.clock.now))
        self.assertEqual(("rejected", "wrong_target"), self.state(record_id))
        self.assertEqual(1, len(self.executor.calls))

    def test_disallowed_command_is_rejected_by_the_robot(self):
        record_id = self.submit("start")
        self.challenge()
        response = self.robot_handles(self.next_request())
        self.assertTrue(self.controller.on_response(response, self.clock.now))
        self.assertEqual(("rejected", "rejected_not_allowed"), self.state(record_id))
        self.assertEqual([], self.executor.calls)

    def test_base_refuses_commands_outside_its_allowlist(self):
        controller = BaseCommandController(
            self.base_context, ("stop",), 4000, Metrics()
        )
        for command in ("home", "reset", 1, None):
            self.assertEqual(
                (400, {"error": "command_not_allowed"}), controller.submit(command)
            )

    def test_busy_and_unavailable_executor(self):
        self.restart_robot()
        self.executor.delay_s = 8.0
        first = self.submit("stop")
        self.challenge()
        self.robot_handles(self.next_request())
        self.clock.advance(6.5)
        self.controller.tick(self.clock.now)
        self.assertEqual(("expired", None), self.state(first))
        second = self.submit("home")
        self.challenge()
        response = self.robot_handles(self.next_request())
        self.controller.on_response(response, self.clock.now)
        self.assertEqual(("rejected", "busy"), self.state(second))
        self.clock.advance(2.0)
        self.handler.poll(self.clock.now)
        late = self.handler.take_response()
        # The first command's late ACK still resolves its unknown outcome.
        self.assertTrue(self.controller.on_response(late, self.clock.now))
        self.assertEqual(("acked", "applied"), self.state(first))
        self.executor.available = False
        self.clock.advance(1.0)
        third = self.submit("home")
        self.challenge()
        response = self.robot_handles(self.next_request())
        self.controller.on_response(response, self.clock.now)
        self.assertEqual(("rejected", "failed_service_call"), self.state(third))

    # -- ACK binding -----------------------------------------------------------

    def test_ack_is_bound_to_the_exact_request(self):
        record_id = self.submit("stop")
        self.challenge()
        first = self.next_request()
        first_response = self.robot_handles(first)
        self.clock.advance(0.3)
        retry_response = self.robot_handles(self.next_request())
        # Graft the retry's token onto the first ACK: OSCORE must refuse it.
        retry_token = retry_response[4:6]
        grafted = first_response[:4] + retry_token + first_response[6:]
        self.assertFalse(self.controller.on_response(grafted, self.clock.now))
        self.assertEqual(1, self.count(self.base_metrics, "command_responses_rejected"))
        tampered = bytearray(retry_response)
        tampered[-1] ^= 1
        self.assertFalse(self.controller.on_response(bytes(tampered), self.clock.now))
        self.assertEqual(("sent", None), self.state(record_id))
        self.assertTrue(self.controller.on_response(retry_response, self.clock.now))
        self.assertEqual(("acked", "applied"), self.state(record_id))

    def test_wrong_key_request_is_dropped(self):
        other = PairedContextDirs()
        self.addCleanup(other.cleanup)
        stranger_context = self.SecureContext(other.base_dir, "base")
        self.addCleanup(stranger_context.close)
        stranger = BaseCommandController(
            stranger_context, ("stop",), 4000, Metrics(), monotonic=self.clock
        )
        stranger.submit("stop")
        value, body = self.handler.challenge_body(self.clock.now)
        self.handler.challenge_sent(value, self.clock.now)
        stranger.on_challenge(application.decode_challenge(body), self.clock.now)
        packet = stranger.next_packet(self.clock.now)
        self.assertIsNone(self.robot_handles(packet[0]))
        tampered = bytearray(packet[0])
        tampered[-2] ^= 0x80
        self.assertIsNone(self.robot_handles(bytes(tampered)))
        self.assertEqual([], self.executor.calls)
        self.assertEqual(
            2, self.count(self.robot_metrics, "command_requests_auth_failed")
        )

    @requires_non_root
    def test_storage_failure_fails_closed_before_side_effect(self):
        self.submit("stop")
        self.challenge()
        body = self.next_request()
        os.chmod(self.dirs.robot_dir, 0o500)
        self.assertIsNone(self.robot_handles(body))
        os.chmod(self.dirs.robot_dir, 0o700)
        self.assertEqual([], self.executor.calls)
        self.assertFalse(self.handler.ready)
        self.assertIsNone(self.handler.challenge_body(self.clock.now))


if __name__ == "__main__":
    unittest.main()
