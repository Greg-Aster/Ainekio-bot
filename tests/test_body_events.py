import math
from collections import deque
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from gateway.body_events import BodyEvents, DEFAULTS, HOLD_SETTLE_US, RELEASE_SETTLE_US, validate_settings
from gateway.server.service import GatewayConnection
from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from protocol.control_v1 import validate_control_message
from tests.test_environment_adapter import FakeGateway


def sample(at, tilt=0, acceleration=9.80665, rate=0, motion=None):
    radians = math.radians(tilt)/2
    result = {"boot_id": 7, "timestamp_us": at, "age_us": 1000, "available": True,
        "fresh": True, "startup": False, "calibration_applied": True,
        "orientation_wxyz": [math.cos(radians), math.sin(radians), 0, 0],
        "acceleration_m_s2": [0, 0, acceleration], "angular_rate_rad_s": [rate, 0, 0]}
    if motion is not None:
        result["motion"] = motion
    return result


def executing(command="walk", activity="locomotion", phase="motion", tilt=0, started=0):
    angle = math.radians(tilt)
    return {"command": command, "activity": activity, "phase": phase, "sequence": 42,
            "started_us": started, "sampled_us": started,
            "expected_up": [0, math.sin(angle), math.cos(angle)]}


class BodyEventTests(unittest.TestCase):
    def test_input_projection_reads_detector_state_and_preserves_unknown_measurements(self):
        body=BodyEvents()
        first=sample(1)
        self.assertIsNone(body.observation('p4',1,first)['tipped'])
        body.observe('p4',1,first)
        self.assertFalse(body.observation('p4',1,first)['tipped'])
        body.observe('p4',1,sample(2,90))
        tip=sample(300002,90)
        body.observe('p4',1,tip)
        self.assertTrue(body.observation('p4',1,tip)['tipped'])
        self.assertIsNone(body.observation('p4',1,tip)['slip'])
        self.assertIsNone(body.observation('p4',2,tip)['tipped'])
        self.assertIsNone(body.observation('p4',1,{**tip,'fresh':False})['tipped'])
        clear=sample(300003)
        body.observe('p4',1,clear)
        self.assertFalse(body.observation('p4',1,clear)['tipped'])

    def test_reaction_face_does_not_hide_a_fall_or_repeat_a_tipped_episode(self):
        body = BodyEvents(clock=lambda: 0.0)
        body.observe("p4", 1, sample(1, rate=4))
        body.observe("p4", 1, {**sample(2, 90), "face_token": "be_reaction"})
        events = body.observe("p4", 1, {**sample(300002, 90), "face_token": "be_reaction"})
        self.assertEqual([e["data"]["kind"] for e in events], ["tipped"])
        self.assertEqual(body.observe("p4", 1, sample(600002, 90)), [])
        body.observe("p4", 1, sample(600003))
        body.observe("p4", 1, sample(600004, 90))
        self.assertEqual(body.observe("p4", 1, sample(900004, 90))[0]["data"]["kind"], "tipped")

    def test_unrelated_face_or_replacement_does_not_suppress_events(self):
        for token in ["", "ordinary_face", "thinking", "a"*32]:
            body = BodyEvents()
            body.observe("p4", 1, {**sample(1), "face_token": "be_reaction"})
            self.assertEqual(len(body.observe("p4", 1, {**sample(2, rate=4), "face_token": token})), 1)

    def test_reaction_face_survives_gateway_reconnect_without_a_host_timer(self):
        for epoch in [1, 2]:
            body = BodyEvents()
            self.assertEqual(body.observe("p4", epoch,
                {**sample(1, rate=4), "face_token": "be_reaction"}), [])
            self.assertNotIn("p4", body.last_motion_report)
            body.observe("p4", epoch, {**sample(2), "face_token": ""})
            self.assertEqual(len(body.observe("p4", epoch, sample(3, rate=4))), 1)

    def test_commanded_locomotion_does_not_generate_rapid_reactions(self):
        for command in ["walk", "run", "crawl", "crab"]:
            with self.subTest(command=command):
                body = BodyEvents()
                motion = executing(command)
                self.assertEqual(body.observe("p4", 1, sample(1, rate=4, motion=motion)), [])
                self.assertEqual(body.observe("p4", 1, sample(2, acceleration=20, motion=motion)), [])
                self.assertNotIn("p4", body.last_motion_report)

    def test_walking_still_reports_an_unexpected_fall(self):
        body = BodyEvents()
        motion = executing()
        body.observe("p4", 1, sample(1, 90, rate=4, motion=motion))
        events = body.observe("p4", 1, sample(300001, 90, rate=4, motion=motion))
        self.assertEqual([e["data"]["kind"] for e in events], ["tipped"])
        self.assertEqual(events[0]["data"]["motion"]["sequence"], 42)

    def test_commanded_poses_clips_and_freestyle_do_not_generate_rapid_reactions(self):
        for command, activity in [("stand", "pose"), ("neutral", "pose"),
                                  ("wave", "clip"), ("motion_plan", "freestyle"),
                                  ("manual", "manual")]:
            for phase in ("entry", "motion", "replanning"):
                with self.subTest(command=command, phase=phase):
                    body = BodyEvents()
                    motion = executing(command, activity, phase)
                    self.assertEqual(body.observe("p4", 1, sample(1, rate=4, motion=motion)), [])
                    body.observe("p4", 1, sample(2, motion=motion))
                    self.assertEqual(body.observe("p4", 1, sample(3, acceleration=20, motion=motion)), [])
                    self.assertNotIn("p4", body.last_motion_report)
                    body.observe("p4", 1, sample(4, 90, motion=motion))
                    events = body.observe("p4", 1, sample(300004, 90, motion=motion))
                    self.assertEqual([e["data"]["kind"] for e in events], ["tipped"])

    def test_recorded_stand_entry_does_not_trigger_recovery(self):
        body = BodyEvents()
        # 2026-10-23 Stand sequence 12: normal entry was falsely reported at
        # 0.793 g acceleration change with only 5.14 degrees of unexpected tilt.
        motion = executing("stand", "pose", "entry", started=1558520678)
        motion.update(sequence=12, sampled_us=1558562982)
        imu = sample(1558571303, 5.141701611995355, motion=motion)
        imu.update(acceleration_m_s2=[0.0478564538, -1.33998072, 1.52662086],
                   angular_rate_rad_s=[0.117057055, 0.0125752315, -0.247724935])
        self.assertEqual(body.observe("p4", 2, imu), [])
        # Do not defer that crossing until completion. A later distinct
        # disturbance while holding still after braking settle must continue to be reported.
        motion = {**motion, "phase":"hold"}
        self.assertEqual(body.observe("p4", 2, {**imu, "timestamp_us":1558571304, "motion":motion}), [])
        body.observe("p4", 2, sample(1558571304 + HOLD_SETTLE_US, motion=motion))
        events = body.observe("p4", 2, sample(1558571304 + HOLD_SETTLE_US + 1, rate=4, motion=motion))
        self.assertEqual([e["data"]["kind"] for e in events], ["rapid_movement"])

    def test_intentional_tilt_and_held_posture_use_the_authored_reference(self):
        body = BodyEvents()
        for at, phase in [(1, "motion"), (400001, "motion"), (500001, "hold"), (900001, "hold")]:
            self.assertEqual(body.observe("p4", 1, sample(at, 70,
                motion=executing("upright", "clip", phase, tilt=70))), [])
        held = executing("upright", "clip", "hold", tilt=70)
        body.observe("p4", 1, sample(1000001, -70, motion=held))
        event = body.observe("p4", 1, sample(1300001, -70, motion=held))[0]
        self.assertAlmostEqual(event["data"]["tilt_degrees"], 70)
        self.assertAlmostEqual(event["data"]["unexpected_tilt_degrees"], 140)
        self.assertEqual(event["data"]["motion"], held)

    def test_commanded_crossing_is_not_delayed_until_walk_finishes(self):
        body = BodyEvents()
        self.assertEqual(body.observe("p4", 1, sample(1, rate=4, motion=executing())), [])
        hold = executing("stand", "pose", "hold")
        self.assertEqual(body.observe("p4", 1, sample(2, rate=4, motion=hold)), [])
        self.assertEqual(body.observe("p4", 1, sample(2 + HOLD_SETTLE_US + 1, rate=4, motion=hold)), [])
        body.observe("p4", 1, sample(2 + HOLD_SETTLE_US + 2, motion=hold))
        self.assertEqual(body.observe("p4", 1, sample(2 + HOLD_SETTLE_US + 3, rate=4, motion=hold))[0]["data"]["kind"], "rapid_movement")

    def test_motion_to_hold_braking_settle_suppresses_rapid_only_within_window(self):
        for prev_phase in ("entry", "motion", "replanning"):
            with self.subTest(prev_phase=prev_phase):
                body = BodyEvents()
                body.configure("p4", {**DEFAULTS, "motion_cooldown_s": 0})
                active = executing("walk", "locomotion", prev_phase, started=10_000_000)
                active["sampled_us"] = 10_200_000
                self.assertEqual(
                    body.observe("p4", 1, sample(10_200_000, rate=3.5, motion=active)),
                    [],
                )
                # Transition to powered standing hold after high-rate Microduck turn/walk.
                hold_at = 10_250_000
                hold = executing("stand", "pose", "hold", started=hold_at)
                self.assertEqual(body.observe("p4", 1, sample(hold_at, motion=hold)), [])
                # Braking ringdown at 300 ms, 500 ms, and exact 600 ms boundary MUST be suppressed.
                self.assertEqual(
                    body.observe("p4", 1, sample(hold_at + 300_000, rate=3.5, motion=hold)),
                    [],
                )
                body.observe("p4", 1, sample(hold_at + 400_000, motion=hold))
                self.assertEqual(
                    body.observe("p4", 1, sample(hold_at + 500_000, acceleration=9.80665 * 2.1, motion=hold)),
                    [],
                )
                body.observe("p4", 1, sample(hold_at + 550_000, motion=hold))
                self.assertEqual(
                    body.observe("p4", 1, sample(hold_at + HOLD_SETTLE_US, rate=3.5, motion=hold)),
                    [],
                )
                self.assertNotIn("p4", body.last_motion_report)

                # External pickup/nudge > 0.6 s into hold MUST fire rapid_movement immediately.
                body.observe("p4", 1, sample(hold_at + HOLD_SETTLE_US + 1, motion=hold))
                pickup_events = body.observe(
                    "p4",
                    1,
                    sample(hold_at + HOLD_SETTLE_US + 2, rate=3.5, motion=hold),
                )
                self.assertEqual([e["data"]["kind"] for e in pickup_events], ["rapid_movement"])

        # Tipping during the 0.6 s motion -> hold braking settle window MUST still report immediately.
        body = BodyEvents()
        body.configure("p4", {**DEFAULTS, "motion_cooldown_s": 0})
        active = executing("walk", "locomotion", "motion", started=20_000_000)
        body.observe("p4", 1, sample(20_000_000, rate=3.5, motion=active))
        hold_at = 20_050_000
        hold = executing("stand", "pose", "hold", started=hold_at)
        self.assertEqual(body.observe("p4", 1, sample(hold_at + 100_000, tilt=80, rate=3.5, motion=hold)), [])
        tip_events = body.observe("p4", 1, sample(hold_at + 400_000, tilt=80, rate=3.5, motion=hold))
        self.assertEqual([e["data"]["kind"] for e in tip_events], ["tipped"])

    def test_servo_release_off_gravity_settle_suppresses_rapid_only_within_window(self):
        body = BodyEvents()
        body.configure("p4", {**DEFAULTS, "motion_cooldown_s": 0})
        # Exact physical P4 telemetry replay (2026-12-09T20:31-20:33Z):
        # 401 ms (1.01G), 457 ms (1.40G), and 492 ms (1.42G) after phase="off" sampled_us.
        sampled_us = 105_716_828
        released = {
            "command": "",
            "activity": "idle",
            "phase": "off",
            "sequence": 0,
            "started_us": 0,
            "sampled_us": sampled_us,
        }
        self.assertEqual(
            body.observe("p4", 1, sample(sampled_us + 401_000, acceleration=9.80665 * 2.01, motion=released)),
            [],
        )
        body.observe("p4", 1, sample(sampled_us + 430_000, motion=released))
        self.assertEqual(
            body.observe("p4", 1, sample(sampled_us + 457_000, acceleration=9.80665 * 2.40, motion=released)),
            [],
        )
        body.observe("p4", 1, sample(sampled_us + 470_000, motion=released))
        self.assertEqual(
            body.observe("p4", 1, sample(106_209_390, acceleration=9.80665 * 2.42, motion=released)),
            [],
        )
        self.assertNotIn("p4", body.last_motion_report)

        # Tipping over during phase="off" settle window MUST still report after tip_hold_ms.
        self.assertEqual(body.observe("p4", 1, sample(106_210_000, tilt=80, motion=released)), [])
        tip_events = body.observe("p4", 1, sample(106_510_000, tilt=80, motion=released))
        self.assertEqual([e["data"]["kind"] for e in tip_events], ["tipped"])

        # After > 1.2 s (RELEASE_SETTLE_US) from sampled_us and clearing, external pickup MUST fire.
        body.observe("p4", 1, sample(sampled_us + RELEASE_SETTLE_US, tilt=0, motion=released))
        pickup_events = body.observe(
            "p4",
            1,
            sample(sampled_us + RELEASE_SETTLE_US + 1, acceleration=9.80665 * 2.42, motion=released),
        )
        self.assertEqual([e["data"]["kind"] for e in pickup_events], ["rapid_movement"])

    def test_powered_to_off_transition_suppresses_settle_and_rearming_powered_hold_clears_window(self):
        body = BodyEvents()
        body.configure("p4", {**DEFAULTS, "motion_cooldown_s": 0})
        hold = executing("stand", "pose", "hold", started=1_000_000)
        off_no_sampled = {
            "command": "",
            "activity": "idle",
            "phase": "off",
            "sequence": 0,
            "started_us": 0,
            "sampled_us": 0,
        }
        # Powered hold -> off transition sets release_settle_until_us even when sampled_us == 0.
        self.assertEqual(body.observe("p4", 1, sample(1_000_000, motion=hold)), [])
        self.assertEqual(
            body.observe("p4", 1, sample(1_100_000, acceleration=9.80665 * 2.4, motion=off_no_sampled)),
            [],
        )
        body.observe("p4", 1, sample(1_200_000, motion=off_no_sampled))
        self.assertEqual(
            body.observe("p4", 1, sample(1_100_000 + RELEASE_SETTLE_US, rate=4, motion=off_no_sampled)),
            [],
        )
        body.observe("p4", 1, sample(1_100_000 + RELEASE_SETTLE_US + 1, motion=off_no_sampled))
        events = body.observe("p4", 1, sample(1_100_000 + RELEASE_SETTLE_US + 2, rate=4, motion=off_no_sampled))
        self.assertEqual([e["data"]["kind"] for e in events], ["rapid_movement"])

        # Re-entering powered hold immediately clears any active release settle window.
        body.observe("p4", 1, sample(3_000_000, motion=hold))
        body.observe("p4", 1, sample(3_100_000, motion=off_no_sampled))
        body.observe("p4", 1, sample(3_200_000, motion=hold))
        events_hold = body.observe("p4", 1, sample(3_200_001, rate=4, motion=hold))
        self.assertEqual([e["data"]["kind"] for e in events_hold], ["rapid_movement"])

    def test_future_command_cannot_explain_an_older_measurement(self):
        body = BodyEvents()
        event = body.observe("p4", 1, sample(1, rate=4, motion=executing(started=10)))[0]
        self.assertIsNone(event["data"]["motion"])
        body = BodyEvents()
        body.observe("p4", 1, sample(1, motion=executing()))
        future = executing("stand", "pose", "hold", started=10)
        self.assertEqual(body.observe("p4", 1, sample(2, rate=4, motion=future)), [])
        # A new boot must not reuse the previous boot's motion context.
        event = body.observe("p4", 2, sample(2, rate=4, motion=future))[0]
        self.assertIsNone(event["data"]["motion"])

    def test_manual_or_freestyle_without_body_orientation_retains_tip_detection(self):
        body = BodyEvents()
        motion = {**executing("motion_plan", "freestyle"), "expected_up": None}
        body.observe("p4", 1, sample(1, 90, motion=motion))
        self.assertEqual(body.observe("p4", 1, sample(300001, 90, motion=motion))[0]["data"]["kind"], "tipped")

    def test_unverified_sensor_axes_do_not_masquerade_as_a_matching_body_pose(self):
        body = BodyEvents()
        for at in [1, 300001]:
            events = body.observe("p4", 1, {**sample(at, 70,
                motion=executing("upright", "clip", "hold", tilt=70)), "calibration_applied": False})
        self.assertEqual(events[0]["data"]["kind"], "tipped")

    def test_tilt_requires_duration_and_rearms_only_after_clearing(self):
        body = BodyEvents()
        body.configure("p4", {**DEFAULTS, "motion_cooldown_s": 0})
        self.assertEqual(body.observe("p4", 1, sample(1000, 70)), [])
        self.assertEqual(body.observe("p4", 1, sample(300999, 70)), [])
        events = body.observe("p4", 1, sample(301000, 70))
        self.assertEqual(events[0]["data"]["kind"], "tipped")
        self.assertEqual(events[0]["data"]["imu"]["timestamp_us"], 301000)
        self.assertEqual(body.observe("p4", 1, sample(900000, 70)), [])
        body.observe("p4", 1, sample(1000000, 30))
        body.observe("p4", 1, sample(1100000, 70))
        self.assertEqual(len(body.observe("p4", 1, sample(1400000, 70))), 1)

    def test_rapid_event_does_not_repeat_until_measurements_clear(self):
        body = BodyEvents()
        body.configure("p4", {**DEFAULTS, "motion_cooldown_s": 0})
        self.assertEqual(body.observe("p4", 1, sample(1)), [])
        event = body.observe("p4", 1, sample(2, rate=4))[0]
        self.assertEqual(event["data"]["kind"], "rapid_movement")
        self.assertEqual(body.observe("p4", 1, sample(3, rate=4)), [])
        body.observe("p4", 1, sample(4))
        self.assertEqual(len(body.observe("p4", 1, sample(5, acceleration=20))), 1)

    def test_rapid_cooldown_drops_crossings_without_extending_or_delaying_them(self):
        now = [0.0]
        body = BodyEvents(clock=lambda: now[0])
        self.assertEqual(len(body.observe("p4", 1, sample(1, rate=4))), 1)
        body.observe("p4", 1, sample(2))
        now[0] = 9.9
        self.assertEqual(body.observe("p4", 1, sample(3, rate=4)), [])
        now[0] = 10.0
        self.assertEqual(body.observe("p4", 1, sample(4, rate=4)), [], "No delayed event on expiry")
        body.observe("p4", 1, sample(5))
        self.assertEqual(len(body.observe("p4", 1, sample(6, rate=4))), 1)
        self.assertEqual(len(body.recent), 2)

    def test_cooldown_is_per_robot_and_survives_settings_and_connection_changes(self):
        now = [100.0]
        body = BodyEvents(clock=lambda: now[0])
        self.assertEqual(len(body.observe("p4", 1, sample(1, rate=4))), 1)
        self.assertEqual(len(body.observe("other", 1, sample(1, rate=4))), 1)
        body.configure("p4", {**DEFAULTS, "motion_cooldown_s": 2.5})
        now[0] = 102.4
        self.assertEqual(body.observe("p4", 2, sample(1, rate=4)), [])
        body.observe("p4", 2, sample(2))
        now[0] = 102.5
        self.assertEqual(len(body.observe("p4", 2, sample(3, rate=4))), 1)
        body.configure("p4", {**DEFAULTS, "motion_cooldown_s": 0})
        self.assertEqual(len(body.observe("p4", 2, sample(4, rate=4))), 1)

    def test_tip_bypasses_reaction_cooldown_without_repeating_the_episode(self):
        now = [0.0]
        body = BodyEvents(clock=lambda: now[0])
        body.observe("p4", 1, sample(1, rate=4))
        body.observe("p4", 1, sample(1000, 70))
        now[0] = 0.5
        events = body.observe("p4", 1, sample(301000, 70))
        self.assertEqual([e["data"]["kind"] for e in events], ["tipped"])
        self.assertEqual(body.wake("p4", 1, "boot")["data"]["kind"], "wake")
        now[0] = 10.0
        self.assertEqual(body.observe("p4", 1, sample(10000000, 70)), [])
        body.observe("p4", 1, sample(10000001))
        body.observe("p4", 1, sample(10000002, 70))
        self.assertEqual(body.observe("p4", 1, sample(10300002, 70))[0]["data"]["kind"], "tipped")
        # The tip now owns the same interval, suppressing another shake.
        now[0] = 19.99
        self.assertEqual(body.observe("p4", 1, sample(10300003, rate=4)), [])
        body.observe("p4", 1, sample(10300004))
        now[0] = 20.0
        self.assertEqual(body.observe("p4", 1, sample(10300005, rate=4))[0]["data"]["kind"], "rapid_movement")
        self.assertEqual([e["data"]["kind"] for e in body.recent],
                         ["rapid_movement", "tipped", "wake", "tipped", "rapid_movement"])

    def test_simultaneous_crossings_emit_one_notification_with_shared_cooldown(self):
        for interval, expected in [(10, ["tipped"]), (0, ["tipped", "rapid_movement"])]:
            body = BodyEvents(clock=lambda: 0.0)
            body.configure("p4", {**DEFAULTS, "motion_cooldown_s": interval})
            body.observe("p4", 1, sample(1, 70))
            events = body.observe("p4", 1, sample(300001, 70, rate=4))
            self.assertEqual([e["data"]["kind"] for e in events], expected)
            self.assertEqual(list(body.recent), events)

    def test_new_tip_after_upright_is_reported_during_reaction_cooldown(self):
        now = [0.0]
        body = BodyEvents(clock=lambda: now[0])
        body.observe("p4", 1, sample(1, 70))
        self.assertEqual(len(body.observe("p4", 1, sample(300001, 70))), 1)
        body.observe("p4", 1, sample(300002))
        body.observe("p4", 1, sample(300003, 70))
        now[0] = 9.9
        self.assertEqual(len(body.observe("p4", 1, sample(600003, 70))), 1)
        body.observe("p4", 1, sample(600004))
        body.observe("p4", 1, sample(600005, 70))
        now[0] = 10.0
        self.assertEqual(len(body.observe("p4", 1, sample(900005, 70))), 1)

    def test_legacy_settings_gain_default_cooldown_and_invalid_values_are_rejected(self):
        legacy = {key: value for key, value in DEFAULTS.items() if key != "motion_cooldown_s"}
        legacy["tip_degrees"] = 70
        self.assertEqual(validate_settings(legacy), {**legacy, "motion_cooldown_s": 10.0})
        self.assertNotIn("motion_cooldown_s", legacy)
        rapid_only = {**legacy, "rapid_cooldown_s": 2.5}
        self.assertEqual(validate_settings(rapid_only), {**legacy, "motion_cooldown_s": 2.5})
        self.assertEqual(rapid_only["rapid_cooldown_s"], 2.5)
        for invalid in [-1, float("nan"), float("inf"), True, "10"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_settings({**DEFAULTS, "motion_cooldown_s": invalid})

    def test_settings_and_robot_identity_are_independent(self):
        body = BodyEvents()
        body.configure("one", {**DEFAULTS, "rapid_enabled": False, "wake_enabled": False})
        self.assertEqual(body.observe("one", 1, sample(1, rate=4)), [])
        self.assertEqual(len(body.observe("two", 1, sample(1, rate=4))), 1)
        self.assertIsNone(body.wake("one", 1, "boot"))
        self.assertEqual(body.wake("two", 1, "boot")["data"]["reason"], "boot")
        with self.assertRaises(ValueError):
            validate_settings({**DEFAULTS, "tip_clear_degrees": 65})
        with self.assertRaises(ValueError):
            validate_settings({**DEFAULTS, "rapid_accel_g": float("nan")})

    def test_stale_or_repeated_samples_do_not_create_events(self):
        body = BodyEvents()
        self.assertEqual(body.observe("p4", 1, {**sample(1, rate=4), "fresh": False}), [])
        body.observe("p4", 1, sample(2))
        self.assertEqual(body.observe("p4", 1, sample(1, rate=4)), [])
        validate_control_message({"t": "event", "name": "imu", "data": sample(1)})

    def test_adapter_preserves_event_measurements(self):
        adapter = EnvironmentAdapter(FakeGateway(), EnvironmentAdapterConfig(token="test", receipt_path=":memory:"))
        event = BodyEvents().observe("p4", 1, sample(1, rate=4))[0]
        observation = adapter._observation(body_event=event)
        self.assertEqual(observation["state"]["bodyEvent"]["data"], event["data"])
        self.assertEqual(observation["state"]["bodyEvent"]["event_id"], event["event_id"])


class MotionEventRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_feedback_fault_uses_existing_bridge_without_stopping_motion(self):
        now = [0.0]
        body = BodyEvents(clock=lambda: now[0])
        connection = object.__new__(GatewayConnection)
        connection.robot_id, connection.epoch = "p4", 17
        connection.last_status = {"imu":{"face_token":"be_reaction"}}
        body.last_motion_report["p4"]=now[0]
        connection.service = SimpleNamespace(body_events=body, _publish_event=AsyncMock())
        health = {"enabled": True, "usable": False, "scan": 1, "clock_us": 1000,
                  "calibrated_mask": 4095, "unavailable_mask": 0, "clipped_mask": 0,
                  "below_calibration_mask": 4095, "above_calibration_mask": 0,
                  "adc_error": "ESP_OK", "supply_voltage_available": False,
                  "signal_millivolts": [120]*12}
        message = {"t": "event", "name": "servo_feedback", "data": health}
        validate_control_message(message)
        await connection._handle_control(message)
        event = connection.service._publish_event.call_args.args[0]
        self.assertEqual(event["data"]["kind"], "servo_feedback_fault")
        self.assertEqual(len(event["data"]["joints"]), 12)
        self.assertEqual(event["data"]["joints"][0]["signal_millivolts"], 120)
        self.assertFalse(event["data"]["outputs_released"])
        self.assertEqual(event["data"]["motion_policy"], "continue_authored_motion")
        self.assertEqual(connection.last_status["servo_feedback"], health)
        self.assertEqual(body.observe_feedback("p4", 17, {**health, "scan": 2}), [])
        clear = {**health, "scan": 3, "usable": True, "below_calibration_mask": 0}
        restored = body.observe_feedback("p4", 17, clear)
        self.assertEqual(restored[0]["data"]["kind"], "servo_feedback_restored")
        self.assertEqual(len(body.observe_feedback("p4", 17, {**health, "scan": 4})), 1)
        now[0] = DEFAULTS["motion_cooldown_s"]
        self.assertEqual(body.observe_feedback("p4", 17, {**health, "scan": 5}), [])
        # Same fault is deduplicated; changed health is never hidden by a face.
        changed={**health,"scan":6,"below_calibration_mask":1}
        self.assertEqual(len(body.observe_feedback("p4", 17, changed)), 1)
        self.assertEqual(body.observe_feedback("p4", 17, changed), [])
        # A stopped reader can change health without completing another scan.
        body.observe_feedback("p4", 17, {**clear, "scan": 6})
        now[0] += DEFAULTS["motion_cooldown_s"]
        unavailable = {**clear, "scan": 6, "usable": False,
                       "unavailable_mask": 4095, "signal_millivolts": [None]*12}
        self.assertEqual(len(body.observe_feedback("p4", 17, unavailable)), 1)
        self.assertEqual(body.observe_feedback("p4", 17, unavailable), [])
        adapter = EnvironmentAdapter(FakeGateway(), EnvironmentAdapterConfig(token="test", receipt_path=":memory:"))
        adapter._selected_robot = lambda: ("p4", 17)
        adapter._send_observation = AsyncMock()
        await adapter._handle_gateway_event(event)
        self.assertEqual(adapter._send_observation.call_args.kwargs,
            {"body_event": event, "metadata": {"perceptionEvent": "body_event"}})
        validate_control_message({"t": "done", "seq": 7, "position_verified": False})
        receipt = adapter._terminal_feedback("stand", {"t": "done", "seq": 7,
            "position_verified": False}, command="stand", sequence=7, robot_id="p4", epoch=17)
        self.assertEqual(receipt["type"], "completed")
        self.assertFalse(receipt["data"]["position_verified"])

    async def test_idle_rest_preserves_originating_command_for_freestyle_owner(self):
        connection = object.__new__(GatewayConnection)
        connection.robot_id, connection.epoch = "p4", 17
        connection.service = SimpleNamespace(_publish_event=AsyncMock())
        message = {"t":"event","name":"idle_rest","event_id":"7:1200000",
                   "clock_us":1200000,"seq":941}
        validate_control_message(message)
        await connection._handle_control(message)
        connection.service._publish_event.assert_awaited_once_with(
            {"robot_id":"p4","epoch":17,**message})

    async def test_stall_uses_the_existing_body_event_bridge_with_joint_identity(self):
        for sequence,released in ((0,True),(941,True),(0,False),(941,False)):
            connection = object.__new__(GatewayConnection)
            connection.robot_id, connection.epoch = "p4", 17
            connection.service = SimpleNamespace(body_events=BodyEvents(), _publish_event=AsyncMock(),
                clock=lambda:0.,_camera_attitude_windows={})
            connection.neural_walk=None
            connection.camera_attitudes=deque()
            message = {"t": "event", "name": "servo_stall", "event_id": "7:1200000",
                       "clock_us": 1200000, "seq": sequence, "joint_mask": 48, "outputs_released": released}
            validate_control_message(message)
            await connection._handle_control(message)
            event = connection.service._publish_event.call_args.args[0]
            self.assertEqual(event["name"], "body_event")
            self.assertEqual(event["data"]["kind"], "servo_stall")
            self.assertEqual(event["event_id"], "7:1200000")
            self.assertEqual(event["data"]["joints"], [
                {"id": 4, "name": "rear_right_carrier"}, {"id": 5, "name": "rear_right_crank"}])
            self.assertEqual(event["data"]["outputs_released"],released)
            self.assertEqual(event["data"]["command_sequence"], sequence)
            adapter = EnvironmentAdapter(FakeGateway(), EnvironmentAdapterConfig(token="test", receipt_path=":memory:"))
            adapter._selected_robot = lambda: ("p4", 17)
            adapter._send_observation = AsyncMock()
            await adapter._handle_gateway_event(event)
            if released:
                self.assertEqual(adapter._send_observation.call_args.kwargs,
                    {"body_event": event, "metadata": {"perceptionEvent": "body_event"}})
            else:
                adapter._send_observation.assert_not_awaited()

    async def test_unreleased_stall_never_reaches_environment_even_with_legacy_fields(self):
        event=BodyEvents().event("p4",17,"servo_stall",{
            "joints":[{"id":4,"name":"rear_right_carrier"}],"command_sequence":941,
            "clock_us":1200000,"outputs_released":False,"correction_failed":True,
            "release_error":"Body rejected release"})
        adapter=EnvironmentAdapter(FakeGateway(),EnvironmentAdapterConfig(token="test",receipt_path=":memory:"))
        adapter._selected_robot=lambda:("p4",17)
        adapter._send_observation=AsyncMock()
        await adapter._handle_gateway_event(event)
        adapter._send_observation.assert_not_awaited()

    async def test_reaction_face_does_not_hide_imu_or_fall_recovery_events(self):
        connection = object.__new__(GatewayConnection)
        connection.robot_id, connection.epoch, connection.last_status = "p4", 17, None
        connection.service = SimpleNamespace(body_events=BodyEvents(), _publish_event=AsyncMock(),
                clock=lambda:0.,_camera_attitude_windows={})
        connection.neural_walk=None
        connection.camera_attitudes=deque()
        for at, tilt, rate, token in [(1, 90, 4, "be_reaction"),
                                      (300001, 90, 4, "be_reaction"),
                                      (300002, 0, 0, ""), (300003, 0, 4, "")]:
            message = {"t": "event", "name": "imu", "data": {**sample(at, tilt, rate=rate), "face_token": token}}
            validate_control_message(message)
            await connection._handle_control(message)
        published = [call.args[0] for call in connection.service._publish_event.call_args_list]
        self.assertEqual(sum(e["t"] == "imu" for e in published), 4)
        events = [e for e in published if e.get("name") == "body_event"]
        self.assertEqual([e["data"]["kind"] for e in events], ["tipped"])

    async def test_only_unexpected_events_reach_the_existing_adapter_reaction_path(self):
        connection = object.__new__(GatewayConnection)
        connection.robot_id, connection.epoch, connection.last_status = "p4", 17, None
        connection.service = SimpleNamespace(body_events=BodyEvents(), _publish_event=AsyncMock(),
                clock=lambda:0.,_camera_attitude_windows={})
        connection.neural_walk=None
        connection.camera_attitudes=deque()
        movement = executing()
        await connection._handle_control({"t": "event", "name": "imu",
                                          "data": sample(1, rate=4, motion=movement)})
        calls = connection.service._publish_event.call_args_list
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[0]["t"], "imu")
        await connection._handle_control({"t": "event", "name": "imu",
                                          "data": sample(1000, 90, rate=4, motion=movement)})
        await connection._handle_control({"t": "event", "name": "imu",
                                          "data": sample(301000, 90, rate=4, motion=movement)})
        event = connection.service._publish_event.call_args_list[-1].args[0]
        self.assertEqual(event["data"]["kind"], "tipped")
        adapter = EnvironmentAdapter(FakeGateway(), EnvironmentAdapterConfig(token="test", receipt_path=":memory:"))
        observation = adapter._observation(body_event=event)
        self.assertEqual(observation["state"]["bodyEvent"]["data"]["motion"], movement)

    async def test_unarmed_servo_feedback_suppresses_gravity_range_flicker_while_reporting_reader_faults(self):
        body = BodyEvents()
        connection = object.__new__(GatewayConnection)
        connection.robot_id, connection.epoch = "p4", 17
        connection.last_status = {"output_armed": False}
        connection.service = SimpleNamespace(body_events=body, _publish_event=AsyncMock())
        base = {
            "enabled": True,
            "usable": False,
            "scan": 1,
            "clock_us": 1000,
            "calibrated_mask": 4095,
            "unavailable_mask": 0,
            "clipped_mask": 0,
            "below_calibration_mask": 517,
            "above_calibration_mask": 2152,
            "adc_error": "ESP_OK",
            "supply_voltage_available": False,
            "signal_millivolts": [410] * 12,
        }
        # Flickering range masks while output_armed=False must not emit servo_feedback_fault spam.
        for scan, below, above in ((1, 517, 2152), (2, 516, 2152), (3, 517, 2153)):
            await connection._handle_control({
                "t": "event",
                "name": "servo_feedback",
                "data": {**base, "scan": scan, "below_calibration_mask": below, "above_calibration_mask": above},
            })
        published = [call.args[0] for call in connection.service._publish_event.call_args_list]
        self.assertEqual([e for e in published if e.get("name") == "body_event"], [])

        # Hardware reader faults (unavailable/clipped) still report while unarmed.
        await connection._handle_control({
            "t": "event",
            "name": "servo_feedback",
            "data": {**base, "scan": 4, "unavailable_mask": 1, "signal_millivolts": [None] + [410] * 11},
        })
        fault = connection.service._publish_event.call_args.args[0]
        self.assertEqual(fault["data"]["kind"], "servo_feedback_fault")
        self.assertEqual(fault["data"]["joint_mask"], 1)
        self.assertEqual(fault["data"]["joints"][0]["reasons"], ["unavailable"])

        # Reader recovery emits servo_feedback_restored even while unarmed.
        await connection._handle_control({
            "t": "event",
            "name": "servo_feedback",
            "data": {**base, "scan": 5, "unavailable_mask": 0},
        })
        restored = connection.service._publish_event.call_args.args[0]
        self.assertEqual(restored["data"]["kind"], "servo_feedback_restored")

        # Once output_armed=True, calibration range faults report immediately.
        connection.last_status = {"output_armed": True}
        await connection._handle_control({
            "t": "event",
            "name": "servo_feedback",
            "data": {**base, "scan": 6},
        })
        armed_fault = connection.service._publish_event.call_args.args[0]
        self.assertEqual(armed_fault["data"]["kind"], "servo_feedback_fault")
        self.assertEqual(armed_fault["data"]["joint_mask"], 517 | 2152)

    def test_mid_gait_pickup_yaw_wrench_and_snatch_emit_rapid_movement_while_commanded_turns_do_not(self):
        def yaw_sample(at, yaw_deg, accel=9.80665, gz_dps=0.0, motion=None):
            half = math.radians(yaw_deg) / 2.0
            s = sample(at, tilt=0, acceleration=accel, rate=0, motion=motion)
            s["orientation_wxyz"] = [math.cos(half), 0.0, 0.0, math.sin(half)]
            s["angular_rate_rad_s"] = [0.0, 0.0, math.radians(gz_dps)]
            return s

        now = [0.0]
        body = BodyEvents(clock=lambda: now[0])
        straight_cmd = {"t": "intent", "name": "walk", "dir": "fwd", "seq": 71}
        straight_motion = {**executing("walk", "locomotion", "motion", started=1_000_000), "sequence": 71}

        # 1. Normal straight-walk gait vibration (<=3.0g footstrike, <=28 deg yaw wander) stays suppressed.
        self.assertEqual(
            body.observe("p4", 5, yaw_sample(1_050_000, -28.2, accel=9.80665 * 2.5, gz_dps=45.0, motion=straight_motion),
                         body_command=straight_cmd, body_command_sequence=71),
            [],
        )
        self.assertEqual(
            body.observe("p4", 5, yaw_sample(1_250_000, -2.0, accel=9.80665 * 3.1, gz_dps=140.0, motion=straight_motion),
                         body_command=straight_cmd, body_command_sequence=71),
            [],
        )

        # 2. Physical pickup twist (+85.2 deg total uncommanded yaw rotation from -28.2 to +57.0 during straight walk) emits rapid_movement.
        pickup_mid_gait = body.observe(
            "p4", 5, yaw_sample(1_600_000, 57.0, accel=9.80665 * 1.3, gz_dps=85.0, motion=straight_motion),
            body_command=straight_cmd, body_command_sequence=71,
        )
        self.assertEqual([e["data"]["kind"] for e in pickup_mid_gait], ["rapid_movement"])
        self.assertGreaterEqual(pickup_mid_gait[0]["data"]["uncommanded_yaw_degrees"], 80.0)

        # 3. Gentle human carry/rotation in standing hold (-144.6 deg yaw rotation at 125 dps < 180 dps) also emits rapid_movement.
        now[0] = 15.0
        hold_motion = {**executing("walk", "locomotion", "hold", started=2_000_000), "sequence": 35, "sampled_us": 2_000_000}
        self.assertEqual(body.observe("p4", 5, yaw_sample(2_000_000, 127.8, gz_dps=0.4, motion=hold_motion)), [])
        self.assertEqual(body.observe("p4", 5, yaw_sample(2_000_000 + HOLD_SETTLE_US + 10_000, 127.8, gz_dps=0.4, motion=hold_motion)), [])
        self.assertEqual(body.observe("p4", 5, yaw_sample(2_900_000, 95.0, gz_dps=-115.0, motion=hold_motion)), [])
        carry_events = body.observe("p4", 5, yaw_sample(3_300_000, -16.8, gz_dps=-125.0, motion=hold_motion))
        self.assertEqual([e["data"]["kind"] for e in carry_events], ["rapid_movement"])
        self.assertLessEqual(carry_events[0]["data"]["uncommanded_yaw_degrees"], -140.0)

        # 4. Commanded turns (dir='left' or composed steering turn != 0) rotating 120 deg do NOT emit rapid_movement.
        now[0] = 30.0
        turn_cmd = {"t": "intent", "name": "walk", "dir": "fwd", "turn": 45, "seq": 80}
        turn_motion = {**executing("walk", "locomotion", "motion", started=4_000_000), "sequence": 80}
        for step_idx, heading in enumerate((0.0, 45.0, 90.0, 135.0)):
            self.assertEqual(
                body.observe(
                    "p4", 5,
                    yaw_sample(4_100_000 + step_idx * 200_000, heading, gz_dps=140.0, motion=turn_motion),
                    body_command=turn_cmd, body_command_sequence=80,
                ),
                [],
            )

        # 5. Extreme >4g snatch impact mid-gait emits rapid_movement immediately.
        now[0] = 45.0
        snatch_motion = {**executing("walk", "locomotion", "motion", started=6_000_000), "sequence": 90}
        snatch_events = body.observe(
            "p4", 5,
            yaw_sample(6_100_000, 10.0, accel=9.80665 * 6.14, gz_dps=31.0, motion=snatch_motion),
            body_command={"t": "intent", "name": "walk", "dir": "fwd", "seq": 90},
            body_command_sequence=90,
        )
        self.assertEqual([e["data"]["kind"] for e in snatch_events], ["rapid_movement"])
