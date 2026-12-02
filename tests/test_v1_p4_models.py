"""Durable unit tests for redesigned V1-on-P4 protocol, kinematics, and neural pose contract."""
from __future__ import annotations

import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT / "Master"), str(ROOT / "Slave/software"), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from protocol.control_v1 import ProtocolValidationError, validate_control_message
from experiments.freestyle.neural_pose.v1_contract import (
    V1_CANONICAL_POSTURES_DEG,
    V1_CANONICAL_SUPPORT,
    V1_POSE_FEATURES,
    V1_POSE_OBS_SIZE,
    V1_POSE_SAMPLES,
    V1PoseObservationHistory,
    assemble_v1_pose_features,
    deg_to_norm,
    norm_to_deg,
    v1_pose_mirror_tables,
)


class V1P4ProtocolTests(unittest.TestCase):
    def test_v1_motion_plan_targets_validates_signed_8dof(self):
        msg = {
            "t": "motion_plan",
            "seq": 12,
            "map": 1,
            "control": "targets",
            "frames": [[60000, [-2500, 1500, -2500, 1500, 6500, -500, -500, 6500]]],
            "end": "hold",
        }
        validate_control_message(msg)
        bad_len = {**msg, "frames": [[60000, [0] * 12]]}
        with self.assertRaises(ProtocolValidationError):
            validate_control_message(bad_len)

    def test_v1_calibration_status_accepts_8_joints(self):
        msg = {
            "t": "calibration_status",
            "seq": 3,
            "dirty": False,
            "saved": True,
            "ready": True,
            "servo_profile_id": "mg90s-v1-p4",
            "provisional_us_per_degree": 11.111,
            "joints": [
                {
                    "id": i,
                    "channel": i,
                    "home_us": 1500,
                    "invert": False,
                    "home_cd": 0,
                    "recommended_home_us": 1500,
                    "recommended_home_cd": 0,
                    "us_per_degree": 11.111,
                    "pulse_us": 1500,
                }
                for i in range(8)
            ],
        }
        validate_control_message(msg)

    def test_v1_imu_joint_feedback_map1_validates(self):
        msg = {
            "t": "event",
            "name": "imu",
            "data": {
                "boot_id": 1,
                "timestamp_us": 100000,
                "age_us": 500,
                "accepted_samples": 50,
                "rejected_samples": 0,
                "gap_restarts": 0,
                "available": True,
                "fresh": True,
                "startup": False,
                "calibration_applied": True,
                "gyro_recovery": False,
                "acceleration_recovery": False,
                "accelerometer_ignored": False,
                "frame": "body_nominal",
                "orientation_wxyz": [1.0, 0.0, 0.0, 0.0],
                "acceleration_m_s2": [0.0, 0.0, 9.81],
                "angular_rate_rad_s": [0.0, 0.0, 0.0],
                "acquisition": {"io_errors": 0, "no_data_polls": 0},
                "face_token": "",
                "joint_feedback": {
                    "map": 1,
                    "device_us": 100000,
                    "scan": 5,
                    "scan_us": 420,
                    "revision": 1,
                    "enabled": True,
                    "usable_mask": 0xFF,
                    "commanded_mask": 0xFF,
                    "stalled_joints": 0,
                    "calibrated_mask": 0xFF,
                    "unavailable_mask": 0,
                    "clipped_mask": 0,
                    "below_calibration_mask": 0,
                    "above_calibration_mask": 0,
                    "sampled_us": [99500] * 8,
                    "raw_adc": [2048] * 8,
                    "signal_millivolts": [1650] * 8,
                    "filtered_model_deg": [0.0] * 8,
                    "velocity_deg_s": [0.0] * 8,
                    "commanded_model_deg": [0.0] * 8,
                },
            },
        }
        validate_control_message(msg)


class V1NeuralPoseContractTests(unittest.TestCase):
    def test_deg_norm_round_trip(self):
        for name, angles in V1_CANONICAL_POSTURES_DEG.items():
            norm = deg_to_norm(angles)
            recovered = norm_to_deg(norm)
            for a, b in zip(angles, recovered):
                self.assertAlmostEqual(a, b, places=4, msg=f"mismatch in {name}")

    def test_mirror_tables_are_exact_involution(self):
        obs_p, obs_s, act_p, act_s = v1_pose_mirror_tables()
        self.assertEqual(len(obs_p), V1_POSE_OBS_SIZE)
        self.assertEqual(len(obs_s), V1_POSE_OBS_SIZE)
        self.assertEqual(len(act_p), 8)
        self.assertEqual(len(act_s), 8)
        # Double mirror must equal identity
        for i in range(V1_POSE_OBS_SIZE):
            j = obs_p[i]
            self.assertEqual(obs_p[j], i)
            self.assertEqual(obs_s[i] * obs_s[j], 1.0)
        for i in range(8):
            j = act_p[i]
            self.assertEqual(act_p[j], i)
            self.assertEqual(act_s[i] * act_s[j], 1.0)

    def test_wave_postures_are_exact_left_right_mirrors(self):
        _, _, act_p, act_s = v1_pose_mirror_tables()
        wfr = V1_CANONICAL_POSTURES_DEG["wave_fr"]
        wfl = V1_CANONICAL_POSTURES_DEG["wave_fl"]
        mirrored = [wfr[act_p[i]] * act_s[i] for i in range(8)]
        self.assertEqual(mirrored, list(wfl))

    def test_feature_assembly_and_history_buffer(self):
        hist = V1PoseObservationHistory()
        row0 = assemble_v1_pose_features(
            measured_deg=[0.0] * 8,
            commanded_deg=[0.0] * 8,
            velocity_deg_s=[0.0] * 8,
            usable_flags=[True] * 8,
            orientation_wxyz=[1.0, 0.0, 0.0, 0.0],
            angular_rate_rad_s=[0.0, 0.0, 0.0],
            acceleration_m_s2=[0.0, 0.0, 9.81],
            goal_joint_deg=V1_CANONICAL_POSTURES_DEG["bow"],
            leg_support=V1_CANONICAL_SUPPORT["bow"],
            speed_scale=1.0,
            previous_action=deg_to_norm([0.0] * 8),
        )
        self.assertEqual(len(row0), V1_POSE_FEATURES)
        obs = hist.push_and_project(0.0, row0)
        self.assertEqual(len(obs), V1_POSE_OBS_SIZE)
        self.assertEqual(obs[:V1_POSE_FEATURES], row0)

    def test_exported_v1_onnx_policies_if_present(self):
        try:
            import numpy as np
            import onnx
            from onnx.reference import ReferenceEvaluator
        except ImportError:
            self.skipTest("onnx/numpy not installed in this venv")

        gait_onnx = ROOT / "build" / "neural-gait" / "v1-microduck-p4" / "policy.onnx"
        if gait_onnx.exists():
            gait_model = onnx.load(str(gait_onnx))
            sess = ReferenceEvaluator(gait_model)
            inp = gait_model.graph.input[0]
            in_dim = inp.type.tensor_type.shape.dim[-1].dim_value
            self.assertEqual(in_dim, 304)
            out = sess.run(None, {inp.name: np.zeros((1, 304), dtype=np.float32)})[0]
            self.assertEqual(out.shape, (1, 8))
            self.assertTrue(np.all(np.isfinite(out)))
            self.assertLessEqual(float(np.max(np.abs(out))), 1.0001)

        pose_onnx = ROOT / "experiments" / "freestyle" / "artifacts" / "neural_pose_v1" / "policy.onnx"
        if pose_onnx.exists():
            pose_model = onnx.load(str(pose_onnx))
            sess = ReferenceEvaluator(pose_model)
            inp = pose_model.graph.input[0]
            in_dim = inp.type.tensor_type.shape.dim[-1].dim_value
            self.assertEqual(in_dim, V1_POSE_OBS_SIZE)
            rng = np.random.default_rng(13)
            obs_p, obs_s, act_p, act_s = v1_pose_mirror_tables()
            for _ in range(4):
                x = rng.uniform(-0.5, 0.5, size=(1, V1_POSE_OBS_SIZE)).astype(np.float32)
                y = sess.run(None, {inp.name: x})[0]
                self.assertEqual(y.shape, (1, 8))
                self.assertTrue(np.all(np.isfinite(y)))
                xm = x[:, obs_p] * np.asarray(obs_s, dtype=np.float32)
                ym = sess.run(None, {inp.name: xm})[0]
                ym_un = ym[:, act_p] * np.asarray(act_s, dtype=np.float32)
                self.assertLess(float(np.max(np.abs(y - ym_un))), 1e-4)


class V1BodyControlIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_virtual_and_physical_v1_p4_support_variable_and_steered_walking(self):
        try:
            from gateway.server.service import GatewayConnection, GatewayError, GatewayService, GatewayServiceConfig
            from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
            from tests.test_p4_foundation import Socket
        except ImportError:
            self.skipTest("gateway dependencies unavailable in this venv")

        for label, fw, features in (
            (
                "virtual-v1-sim",
                "virtual-v1-sim",
                (
                    "body_capabilities_v1",
                    "body_commands_v1",
                    "command_deadline_v1",
                    "walk_controls_v2",
                    "walk_steering_v1",
                    "walk_lateral_v1",
                    "room_chat_v1",
                ),
            ),
            (
                "physical-v1-p4",
                "p4-v1",
                (
                    "body_calibration_v2",
                    "body_capabilities_v1",
                    "body_commands_v1",
                    "command_deadline_v1",
                    "walk_controls_v2",
                    "walk_steering_v1",
                    "walk_lateral_v1",
                ),
            ),
        ):
            with self.subTest(body=label):
                gw = GatewayService(GatewayServiceConfig(tokens={"v1-bot": "secret"}), clock=lambda: 100.0)
                sock = Socket()
                conn = GatewayConnection(
                    gw,
                    sock,
                    "v1-bot",
                    3,
                    features,
                    model="v1-8servo",
                    firmware=fw,
                    capabilities={
                        "motion": True,
                        "camera": True,
                        "speaker": True,
                        "microphone": True,
                        "display": True,
                        "commands": ["stand", "walk", "backward", "left", "right", "crawl", "stop"],
                    },
                )
                conn.observe_body_clock({"clock_ms": 5000})
                gw._connections["v1-bot"] = conn
                self.assertTrue(conn.is_p4_body)

                seq = await gw.queue_intent(
                    "walk",
                    {"dir": "fwd", "steps": 0, "gait": "walk", "speed": 100, "forward": 85, "turn": -25, "lateral": 15},
                    robot_id="v1-bot",
                    received_at=100.0,
                )
                await conn._handle_control({"t": "ack", "seq": seq})
                upd = await gw.queue_intent(
                    "walk",
                    {"dir": "fwd", "steps": 0, "gait": "walk", "speed": 60, "forward": 50, "turn": 30, "lateral": 0, "update": seq},
                    robot_id="v1-bot",
                    received_at=100.0,
                )
                await conn._handle_control({"t": "ack", "seq": upd})
                fin = await gw.queue_intent(
                    "walk",
                    {"dir": "fwd", "steps": 0, "gait": "walk", "speed": 0, "update": seq},
                    robot_id="v1-bot",
                    received_at=100.0,
                )
                await conn._handle_control({"t": "ack", "seq": fin})
                self.assertIn(seq, conn.pending)
                await conn._handle_control({"t": "done", "seq": seq})
                self.assertNotIn(seq, conn.pending)

                adapter = EnvironmentAdapter(gw, EnvironmentAdapterConfig(receipt_path=":memory:", token="tok"))
                self.addCleanup(adapter.receipts.close)
                obs = adapter._observation()
                self.assertTrue(obs["state"]["activeMovementUpdates"]["available"])
                self.assertIn("lateral", obs["state"]["activeMovementUpdates"]["controls"])

        # Legacy ESP32-S3 V1 without P4 capabilities must still reject variable/steered walking
        gw_legacy = GatewayService(GatewayServiceConfig(tokens={"v1-s3": "secret"}), clock=lambda: 100.0)
        sock_legacy = Socket()
        legacy = GatewayConnection(gw_legacy, sock_legacy, "v1-s3", 1, (), model="v1-8servo")
        gw_legacy._connections["v1-s3"] = legacy
        self.assertFalse(legacy.is_p4_body)
        with self.assertRaises(GatewayError):
            await legacy.send_command({"t": "intent", "name": "walk", "dir": "fwd", "steps": 0, "speed": 80}, received_at=100.0)

    def test_neural_gait_catalog_includes_v1_microduck_p4_with_scenario_metrics(self):
        import tempfile

        v1_dir = ROOT / "build" / "neural-gait" / "v1-microduck-p4"
        if not (v1_dir / "manifest.json").is_file():
            self.skipTest("v1-microduck-p4 artifact directory not present")
        try:
            from gateway.neural_gait.server import Runtime
        except ImportError:
            self.skipTest("neural_gait dependencies unavailable in this venv")

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "v1-microduck-p4").symlink_to(v1_dir, target_is_directory=True)
            rt = Runtime(tmp)
            status = rt.status()
        v1_run = next((r for r in status["runs"] if r["id"] == "v1-microduck-p4"), None)
        self.assertIsNotNone(v1_run)
        self.assertEqual(v1_run["kind"], "v1-microduck-mjlab")
        self.assertEqual(v1_run["model"], "v1-8servo")
        self.assertAlmostEqual(float(v1_run["gait_hz"]), 1.8)
        self.assertTrue(v1_run["has_policy"])
        self.assertFalse(v1_run["host_loadable"])
        cmd_results = v1_run["evaluation"]["command_results"]
        self.assertGreaterEqual(len(cmd_results), 10)


if __name__ == "__main__":
    unittest.main()
