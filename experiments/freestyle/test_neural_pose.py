"""Unit, lifecycle, and closed-loop 50 Hz MuJoCo qualification tests for Neural Pose & Emote."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
import json
import math
from pathlib import Path
import sys
import unittest

import numpy as np
import torch

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "Master"), str(ROOT / "Slave/software")):
    if p not in sys.path:
        sys.path.insert(0, p)

from experiments.freestyle.bridge import Bridge
from experiments.freestyle.neural_pose.actor import NeuralPoseActor
from experiments.freestyle.neural_pose.contract import (
    JOINTS,
    POSE_FEATURES,
    POSE_OBS_SIZE,
    POSE_FOOT_SCALE_MM,
    POSE_SCHEMA,
    PoseObservationHistory,
    assemble_pose_features,
    pose_foot_offsets,
    pose_mirror_tables,
    projected_gravity_from_wxyz,
)
from experiments.freestyle.neural_pose.executor import NeuralPoseRuntime, resolve_active_policy_path
from experiments.freestyle.neural_pose.goals import (
    STAND_ANGLES_DEG,
    PoseManifold,
    compile_goal_segments,
    usable_joint_angles_deg,
)


def _mock_folded_faulted_observation() -> dict:
    """Reproduce the exact unloaded/folded + clipped-ADC posture that broke legacy IK."""
    folded_deg = [-2.2, -44.61, -58.6, 2.1, -41.07, -55.2, -2.9, 16.8, -70.5, -0.7, 19.4, -96.7]
    faulted = {1, 4}  # Rear-left & rear-right carriers clipped at 3309 mV / 0 mV
    joints = {}
    for idx, name in enumerate(JOINTS):
        ok = idx not in faulted
        joints[name] = {
            "home_deg": STAND_ANGLES_DEG[idx],
            "model_deg": (180.0 if idx == 1 else -180.0) if not ok else folded_deg[idx],
            "filtered_model_deg": (180.0 if idx == 1 else -180.0) if not ok else folded_deg[idx],
            "commanded_model_deg": folded_deg[idx],
            "velocity_deg_s": 0.0,
            "feedback_usable": ok,
            "feedback_faults": ["clipped"] if not ok else [],
        }
    return {
        "epoch": 1,
        "model": "v2-12servo",
        "features": ["walk_nominal_v1", "motion_targets_v1", "face_feedback_v1"],
        "joints": joints,
        "joint_speed_limit_deg_s": 545.45,
        "feedback": {"device_us": 1_000_000, "scan": 1, "enabled": True, "stalled_joints": 0},
        "imu": {
            "orientation_wxyz": [1.0, 0.0, 0.0, 0.0],
            "angular_rate_rad_s": [0.0, 0.0, 0.0],
            "acceleration_m_s2": [0.0, 0.0, 9.81],
            "motion": {"sequence": 0, "nominal_sample": 0},
        },
    }


class NeuralPoseContractAndGoalsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifold = PoseManifold(device="cpu")

    def test_contract_and_history_parity_with_faulted_4th_wire(self):
        # Upright wxyz=[1,0,0,0] -> projected gravity = [0, 0, -1]
        self.assertEqual(projected_gravity_from_wxyz([1.0, 0.0, 0.0, 0.0]), [0.0, 0.0, -1.0])

        usable = [True] * 12
        usable[1] = False
        usable[4] = False
        measured = [0.0] * 12
        measured[1] = 999.0  # Clipped ADC garbage must be ignored when usable=False
        measured[4] = -999.0
        commanded = list(STAND_ANGLES_DEG)
        vel = [5.0] * 12

        row = assemble_pose_features(
            measured_deg=measured,
            commanded_deg=commanded,
            velocity_deg_s=vel,
            usable_flags=usable,
            orientation_wxyz=[1.0, 0.0, 0.0, 0.0],
            angular_rate_rad_s=[0.1, -0.1, 0.05],
            acceleration_m_s2=[0.0, 0.0, 9.81],
            goal_joint_deg=STAND_ANGLES_DEG,
            goal_foot_norm=[0.0] * 12,
            leg_support=[1.0, 1.0, 1.0, 1.0],
            speed_scale=0.8,
            previous_action=[0.0] * 12,
        )
        self.assertEqual(len(row), POSE_FEATURES)
        # Faulted joints 1 & 4 use commanded_deg (STAND_ANGLES_DEG[1]) and zero velocity
        self.assertAlmostEqual(row[1], math.radians(STAND_ANGLES_DEG[1]), places=5)
        self.assertAlmostEqual(row[4], math.radians(STAND_ANGLES_DEG[4]), places=5)
        self.assertEqual(row[12 + 1], 0.0)
        self.assertEqual(row[12 + 4], 0.0)
        self.assertEqual(row[24 + 1], 0.0)
        self.assertEqual(row[24 + 4], 0.0)
        self.assertEqual(row[24 + 0], 1.0)

        hist = PoseObservationHistory()
        vec0 = hist.push_and_project(1.00, row)
        self.assertEqual(len(vec0), POSE_OBS_SIZE)
        # Step 0 primes all 15 frames with earliest real scan
        self.assertEqual(vec0[:POSE_FEATURES], row)
        self.assertEqual(vec0[-POSE_FEATURES:], row)

        row2 = list(row)
        row2[0] = 0.25
        vec1 = hist.push_and_project(1.02, row2)
        self.assertEqual(vec1[:POSE_FEATURES], row2)
        self.assertEqual(vec1[POSE_FEATURES : 2 * POSE_FEATURES], row)

    def test_pose_mirror_tables_match_four_bar_sagittal_reflection(self):
        obs_p, obs_s, act_p, act_s = pose_mirror_tables()
        self.assertEqual(len(obs_p), POSE_OBS_SIZE)
        self.assertEqual(len(obs_s), POSE_OBS_SIZE)
        self.assertEqual(len(act_p), 12)
        self.assertEqual(len(act_s), 12)
        # Involution: mirroring twice returns the exact original observation and action
        rng = np.random.default_rng(17)
        x = rng.standard_normal(POSE_OBS_SIZE)
        x_m = x[obs_p] * np.asarray(obs_s)
        np.testing.assert_allclose(x_m[obs_p] * np.asarray(obs_s), x, atol=1e-7)

        # Asymmetric 4-leg pose mirrors RL<->RR and FL<->FR with dy negated in foot_norm
        asym_deg = [12.0, 20.0, -10.0, -5.0, -8.0, -25.0, 18.0, 50.0, 30.0, -7.0, 10.0, -15.0]
        q_a, f_a = self.manifold.project_angles_deg(asym_deg)
        mir_deg = q_a[3:6] + q_a[0:3] + q_a[9:12] + q_a[6:9]
        _, f_b = self.manifold.project_angles_deg(mir_deg)
        f_a_mir = (np.asarray(f_a)[act_p] * np.asarray(act_s)).tolist()
        for a, b in zip(f_b, f_a_mir):
            self.assertAlmostEqual(a, b, places=4)

    def test_goals_compile_from_folded_faulted_posture_without_blocking(self):
        obs = _mock_folded_faulted_observation()
        angles = usable_joint_angles_deg(obs)
        self.assertAlmostEqual(angles[1], -44.61, places=2)
        self.assertAlmostEqual(angles[4], -41.07, places=2)

        # Include exact spatial `body` + `feet` + `pose` + `move` + `oscillate` + `stand`
        program = [
            {"name": "face", "arguments": {"expr": "curious"}},
            {
                "name": "body",
                "arguments": {
                    "translation_mm": [18.0, 0.0, 12.0],
                    "rotation_deg": [0.0, -4.0, 0.0],
                    "legs": ["front_right"],
                    "foot_offsets_mm": [[25.0, -10.0, 38.0]],
                    "speed_pct": 75,
                },
            },
            {
                "name": "oscillate",
                "arguments": {
                    "joints": ["front_right_shoulder"],
                    "reference": "absolute",
                    "center_deg": [0.0],
                    "amplitude_deg": [22.0],
                    "hz": 1.8,
                    "cycles": 2.0,
                    "speed_pct": 80,
                },
            },
            {
                "name": "pose",
                "arguments": {
                    "joints": ["front_right_shoulder", "front_right_carrier", "front_right_crank"],
                    "reference": "absolute",
                    "angles_deg": list(STAND_ANGLES_DEG[9:12]),
                    "speed_pct": 70,
                },
            },
            {
                "name": "move",
                "arguments": {
                    "joint": "front_left_carrier",
                    "reference": "absolute",
                    "angle_deg": 42.0,
                    "speed_pct": 75,
                },
            },
            {"name": "hold", "arguments": {"seconds": 0.4}},
            {"name": "stand", "arguments": {}},
        ]
        segments = compile_goal_segments(program, obs, self.manifold)
        self.assertEqual(len(segments), len(program))
        for seg in segments:
            if seg["kind"] == "pose_goal":
                self.assertEqual(len(seg["goal_deg"]), 12)
                self.assertEqual(len(seg["goal_foot_norm"]), 12)
                self.assertTrue(all(math.isfinite(v) for v in seg["goal_deg"]))
                self.assertTrue(all(-1.0 <= v <= 1.0 for v in seg["goal_foot_norm"]))

    def test_continuous_host_step_eliminates_binary_halving_cliffs_and_matches_p4_roundtrip(self):
        # Downward extension sweep crossing s ~= 0.500 on Study A (previously snapped 0.5 -> 0.25 by >20 deg)
        z_sweep = np.linspace(-0.13, -0.18, 16)
        legacy_degs = []
        cont_degs = []
        cmd_q = torch.tensor(STAND_ANGLES_DEG, dtype=torch.float64).reshape(1, 12) * (math.pi / 180.0)
        cmd_q, _ = self.manifold.body.pwm(cmd_q)

        for z_val in z_sweep:
            act = [0.0, 0.0, float(z_val)] * 4
            act_t = torch.tensor(act, dtype=torch.float64).reshape(1, 12)
            q_leg = (self.manifold.body.decode(act_t)[0] * 180.0 / math.pi).tolist()
            q_cnt = (self.manifold.continuous_decode_rad(act_t)[0] * 180.0 / math.pi).tolist()
            legacy_degs.append(q_leg)
            cont_degs.append(q_cnt)

            prev_deg = (cmd_q[0] * 180.0 / math.pi).tolist()
            cmd_q, applied_act, feet_mm = self.manifold.step_host_command(act, cmd_q, speed_scale=0.7)
            next_deg = (cmd_q[0] * 180.0 / math.pi).tolist()
            step_jump = max(abs(a - b) for a, b in zip(next_deg, prev_deg))
            self.assertLessEqual(step_jump, 7.75)
            self.assertEqual(len(applied_act), 12)
            self.assertEqual(len(feet_mm), 12)

            # Verify P4 `ainekio_v2_nominal_foot_pose` accepts `feet_mm` at fraction=1.0 with 0.0 deg error
            sent_norm = torch.tensor(feet_mm, dtype=torch.float64).reshape(1, 12) / self.manifold.body.scale.repeat(4)
            q_p4 = self.manifold.body.decode(sent_norm)
            p4_err_deg = float((q_p4 - cmd_q).abs().max().item() * 180.0 / math.pi)
            self.assertLess(p4_err_deg, 0.05)

        max_legacy_cliff = max(
            max(abs(a - b) for a, b in zip(legacy_degs[i], legacy_degs[i - 1]))
            for i in range(1, len(legacy_degs))
        )
        max_cont_step = max(
            max(abs(a - b) for a, b in zip(cont_degs[i], cont_degs[i - 1]))
            for i in range(1, len(cont_degs))
        )
        self.assertGreater(max_legacy_cliff, 18.0)
        self.assertLess(max_cont_step, 3.0)

        # Upper hip dead-zone graze (step 4..6 from live telemetry) must stay smooth without 60+ deg shoulder flip
        upper_vecs = ([0.134, 0.040, 0.553], [0.127, 0.027, 0.569], [0.152, -0.001, 0.626])
        upper_q = [
            (self.manifold.continuous_decode_rad(torch.tensor(v * 4, dtype=torch.float64).reshape(1, 12))[0] * 180.0 / math.pi).tolist()
            for v in upper_vecs
        ]
        for i in range(1, len(upper_q)):
            self.assertLess(max(abs(a - b) for a, b in zip(upper_q[i], upper_q[i - 1])), 15.0)

    def test_spatial_body_pivot_matches_authoritative_four_bar_kinematics(self):
        from experiments.freestyle.kinematics import reference, target_for_spatial

        ref_mod = reference()
        _, _, qs, _ = ref_mod.stand(ref_mod.load())
        init_deg = np.rad2deg(qs[[2, 3, 0, 1]]).reshape(-1).tolist()
        positions = {JOINTS[i]: init_deg[i] for i in range(12)}
        body_op = {
            "name": "body",
            "arguments": {
                "translation_mm": [4.0, -2.0, -2.0],
                "rotation_deg": [1.5, -2.0, 2.0],
                "legs": [],
                "foot_offsets_mm": [],
            },
        }
        ref_deg = [c / 100.0 for c in target_for_spatial(body_op, positions)]
        ours_deg = self.manifold.resolve_spatial_deg(body_op, init_deg)
        max_diff = max(abs(a - b) for a, b in zip(ref_deg, ours_deg))
        self.assertLess(max_diff, 0.05)

    def test_segment_durations_ignore_2000_deg_s_nvs_ramp_and_allow_full_servo_travel(self):
        obs = _mock_folded_faulted_observation()
        obs["joint_speed_limit_deg_s"] = 2000.0
        segs = compile_goal_segments(
            [
                {"name": "stand", "arguments": {}},
                {"name": "feet", "arguments": {"legs": ["front_right"], "offsets_mm": [[24.0, -14.0, 36.0]], "speed_pct": 75}},
            ],
            obs,
            self.manifold,
        )
        self.assertGreaterEqual(segs[0]["duration_s"], 1.75)
        self.assertGreaterEqual(segs[1]["duration_s"], 0.32)
        self.assertLess(segs[1]["duration_s"], 0.90)

    def test_host_step_meets_50hz_realtime_budget_and_matches_tensor_body(self):
        import time

        from experiments.freestyle.neural_pose.goals import STAND_ANGLES_DEG, _fast_numpy_body

        rng = np.random.default_rng(7)
        acts = torch.tensor(rng.uniform(-1.0, 1.0, size=(16, 12)), dtype=torch.float64)
        fb = _fast_numpy_body(self.manifold.body)
        q_init = torch.deg2rad(torch.tensor(STAND_ANGLES_DEG, dtype=torch.float64)).reshape(1, 12)
        # Warm up once
        q = q_init
        q, _, _ = self.manifold.step_host_command(acts[0], q, speed_scale=0.75)

        t0 = time.perf_counter()
        for i in range(16):
            q, _, _ = self.manifold.step_host_command(acts[i], q, speed_scale=0.75)
        mean_ms = (time.perf_counter() - t0) / 16.0 * 1000.0
        # Must stay well below 20.0 ms (50 Hz period) so the gateway WebSocket heartbeat never starves
        self.assertLess(mean_ms, 5.0)

        # Verify exact four-bar inverse/bounded parity with TensorBody
        target = self.manifold.body.origin.unsqueeze(0) + acts.reshape(16, 4, 3) * self.manifold.body.scale
        qt, vt = self.manifold.body.inverse(target)
        qn, vn = fb.inverse(target.numpy())
        self.assertTrue(np.array_equal(vt.numpy(), vn))
        self.assertLess(float(np.max(np.abs(qt.numpy()[vt.numpy()] - qn[vn]))), 1e-10)

    def test_multistep_spatial_wave_from_sitting_posture_never_resets_mid_program(self):
        from experiments.freestyle.kinematics import target_for_spatial
        from experiments.freestyle.neural_pose.goals import STAND_ANGLES_DEG

        # Exact sitting/folded start posture recorded in live job 85ed11be
        sitting_angles = [
            2.94516, -17.5064, 14.3611,
            6.17927, -11.5939, 31.6920,
            -27.6686, 14.6320, -13.9340,
            11.2241, 39.6952, 37.3274,
        ]
        obs = {
            "joint_speed_limit_deg_s": 1000.0,
            "joints": {
                j: {
                    "home_deg": 0.0,
                    "model_deg": sitting_angles[i],
                    "filtered_model_deg": sitting_angles[i],
                    "commanded_model_deg": sitting_angles[i],
                    "feedback_usable": True,
                }
                for i, j in enumerate(JOINTS)
            },
        }
        program = [
            {"name": "body", "arguments": {"translation_mm": [-10, -10, 0], "rotation_deg": [0, 0, 0], "legs": [], "foot_offsets_mm": [], "speed_pct": 75}},
            {"name": "feet", "arguments": {"legs": ["front_left"], "offsets_mm": [[26, 10, 34]], "speed_pct": 75}},
            {"name": "feet", "arguments": {"legs": ["front_left"], "offsets_mm": [[-16, 0, 14]], "speed_pct": 75}},
            {"name": "feet", "arguments": {"legs": ["front_left"], "offsets_mm": [[16, 0, -14]], "speed_pct": 75}},
            {"name": "feet", "arguments": {"legs": ["front_left"], "offsets_mm": [[-16, 0, 14]], "speed_pct": 75}},
            {"name": "feet", "arguments": {"legs": ["front_left"], "offsets_mm": [[-26, -10, -34]], "speed_pct": 75}},
            {"name": "body", "arguments": {"translation_mm": [10, 10, 0], "rotation_deg": [0, 0, 0], "legs": [], "foot_offsets_mm": [], "speed_pct": 75}},
        ]
        segs = compile_goal_segments(program, obs, self.manifold)
        self.assertEqual(len(segs), len(program))
        # First segment must allow full travel time from sitting posture (`max_delta > 45 deg` -> >= 1.75 s)
        self.assertGreaterEqual(segs[0]["duration_s"], 1.75)

        ref_pos = dict(zip(JOINTS, STAND_ANGLES_DEG))
        stance_ref = segs[0]["goal_deg"][:6] + segs[0]["goal_deg"][9:12]
        for idx, (act, seg) in enumerate(zip(program, segs)):
            ref_cd = target_for_spatial(act, ref_pos)
            ref_pos = {j: v / 100.0 for j, v in zip(JOINTS, ref_cd)}
            ref_list = [ref_pos[j] for j in JOINTS]
            if idx < 6:
                max_raw_diff = max(abs(a - b) for a, b in zip(seg["goal_deg"], ref_list))
                self.assertLess(max_raw_diff, 0.08, f"step {idx} diverged from authoritative spatial IK by {max_raw_diff:.4f} deg")
            else:
                # Step 6 of unbalanced wave job 85ed11be requests front_left_carrier=-34.25 deg
                # (past home_cd=-30.87 deg); PoseManifold projects front_left onto the nearest
                # valid closed-chain pose inside the calibrated floor while keeping all other legs exact.
                self.assertLess(ref_list[7], -30.87)
                self.assertGreaterEqual(seg["goal_deg"][7], -27.87 - 1e-3)
                rt_deg, _ = self.manifold.project_angles_deg(seg["goal_deg"])
                self.assertLess(max(abs(a - b) for a, b in zip(seg["goal_deg"], rt_deg)), 0.08)
                for j_idx in (0, 1, 2, 3, 4, 5, 6, 9, 10, 11):
                    self.assertLess(abs(seg["goal_deg"][j_idx] - ref_list[j_idx]), 0.08)
            if act["name"] == "feet":
                # Support legs must stay rock-steady at the shifted body stance without resetting to STAND_ANGLES_DEG
                stance_now = seg["goal_deg"][:6] + seg["goal_deg"][9:12]
                np.testing.assert_allclose(stance_now, stance_ref, atol=1e-4)

    def test_canonical_single_joint_oscillate_and_quadruped_leg_lift_support(self):
        from experiments.freestyle.freestyle_curriculum import prog_lift_leg, prog_standing_hand
        from experiments.freestyle.neural_pose.goals import STAND_ANGLES_DEG

        obs = {
            "joint_speed_limit_deg_s": 1000.0,
            "joints": {
                j: {
                    "home_deg": 0.0,
                    "model_deg": STAND_ANGLES_DEG[i],
                    "filtered_model_deg": STAND_ANGLES_DEG[i],
                    "commanded_model_deg": STAND_ANGLES_DEG[i],
                    "feedback_usable": True,
                }
                for i, j in enumerate(JOINTS)
            },
        }
        # Verify quadruped leg lifts mark only the lifted leg as free (0.0) and the 3 stance legs as grounded (1.0)
        expected_support = {
            "rear_left": [0.0, 1.0, 1.0, 1.0],
            "rear_right": [1.0, 0.0, 1.0, 1.0],
            "front_left": [1.0, 1.0, 0.0, 1.0],
            "front_right": [1.0, 1.0, 1.0, 0.0],
        }
        for leg, exp_sup in expected_support.items():
            segs = compile_goal_segments(prog_lift_leg(leg, "normal", 1.0, 65), obs, self.manifold)
            lift_seg = next(s for s in segs if s["action"]["name"] == "feet")
            self.assertEqual(lift_seg["leg_support"], exp_sup, f"wrong support mask for {leg}")

        # Verify canonical single-joint `oscillate` (`joint`, scalar `amplitude_deg`, `cycles`, `speed_pct`) compiles cleanly
        wiggle_segs = compile_goal_segments(prog_standing_hand("right", "wiggle", 1.0, 75), obs, self.manifold)
        osc_seg = next(s for s in wiggle_segs if s["kind"] == "oscillate_goal")
        self.assertEqual(osc_seg["joint_indices"], [JOINTS.index("front_right_crank")])
        self.assertEqual(osc_seg["amplitudes_deg"], [14.0])
        self.assertEqual(osc_seg["leg_support"], [1.0, 1.0, 1.0, 0.0])


class _DummyPending:
    def __init__(self, seq: int, cmd: dict):
        self.command = cmd
        self.acknowledgement = asyncio.get_running_loop().create_future()
        self.acknowledgement.set_result({"t": "ack", "seq": seq})
        self.future = asyncio.get_running_loop().create_future()
        self.producer_error = None


class _MockConnection:
    def __init__(self, gateway):
        self.gateway = gateway
        self.robot_id = "ainekio-p4-test"
        self.epoch = 1
        self.model = "v2-12servo"
        self.features = ("walk_nominal_v1", "motion_targets_v1", "face_feedback_v1")
        self.pending: dict[int, _DummyPending] = {}
        self.body_command_sequence: int | None = None
        self.body_command: dict | None = None
        self.sent: list[dict] = []
        self._next_seq = 1
        self.latest_sample = 0

    def _owns_walk(self, seq: int) -> bool:
        return self.body_command_sequence == seq

    async def send_command(self, command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
        from protocol.control_v1 import validate_control_message

        seq = self._next_seq
        self._next_seq += 1
        msg = {**dict(command), "seq": seq}
        validate_control_message(msg)
        guard = on_sequence(seq) if on_sequence is not None else None
        if guard is not None:
            async with guard:
                pass
        if msg.get("t") == "walk_target":
            self.latest_sample = int(msg["sample"])
        elif msg.get("t") in ("stop", "motion_plan", "pose_program") or (
            msg.get("t") == "intent" and msg.get("name") not in ("face", "say")
        ):
            self.body_command_sequence = seq
            self.body_command = dict(msg)
        self.pending[seq] = _DummyPending(seq, msg)
        self.sent.append(msg)
        for cb in list(self.gateway._command_cbs):
            res = cb({"robot_id": self.robot_id, **msg})
            if asyncio.iscoroutine(res):
                await res
        return seq


class _MockGateway:
    def __init__(self):
        self._t = 10.0
        self.conn = _MockConnection(self)
        self._connections = {self.conn.robot_id: self.conn}
        self._event_cbs = []
        self._command_cbs = []
        self.obs = _mock_folded_faulted_observation()

    def clock(self) -> float:
        self._t += 0.02
        return self._t

    def _connection(self, robot_id):
        return self.conn

    def subscribe_events(self, cb):
        self._event_cbs.append(cb)

    def unsubscribe_events(self, cb):
        if cb in self._event_cbs:
            self._event_cbs.remove(cb)

    def subscribe_commands(self, cb):
        self._command_cbs.append(cb)

    def unsubscribe_commands(self, cb):
        if cb in self._command_cbs:
            self._command_cbs.remove(cb)

    async def status_snapshot(self):
        return {
            "robots": {
                self.conn.robot_id: {
                    "connected": True,
                    "epoch": 1,
                    "model": "v2-12servo",
                    "features": list(self.conn.features),
                    "body_command": self.conn.body_command,
                    "body_command_sequence": self.conn.body_command_sequence,
                    "calibration": {
                        "joints": [
                            {
                                "id": i,
                                "home_cd": round(STAND_ANGLES_DEG[i] * 100),
                                "home_us": 1500,
                                "pulse_us": 1500,
                                "us_per_degree": 10.0,
                                "invert": False,
                            }
                            for i in range(12)
                        ]
                    },
                    "motion_speed": {"joint_speed_limit_deg_s": 545.45},
                    "status": {"imu": self.obs["imu"]},
                }
            }
        }

    def body_sensor_observation(self, robot_id: str) -> dict:
        self.obs["feedback"]["device_us"] += 20_000
        self.obs["imu"]["motion"] = {"sequence": self.conn.body_command_sequence, "nominal_sample": self.conn.latest_sample}
        return self.obs

    async def queue_intent(self, name: str, params=None, *, robot_id=None, on_sequence=None, **kw):
        cmd = {"t": "intent", "name": name, **(params or {})}
        return await self.conn.send_command(cmd, received_at=self.clock(), on_sequence=on_sequence)

    async def estop(self, *, robot_id=None, detach=False, on_sequence=None, **kw):
        cmd = {"t": "stop", **({"detach": True} if detach else {})}
        return await self.conn.send_command(cmd, received_at=self.clock(), on_sequence=on_sequence)

    async def wait_terminal(self, seq: int, *, robot_id=None, epoch=None, timeout=None):
        pending = self.conn.pending.get(seq)
        if pending is not None and pending.future.done():
            return pending.future.result()
        return {"t": "ack", "seq": seq}


class _MockTransport:
    async def request(self, robot, kind, payload):
        return {"device_us": 1_000_000, "scan_us": 1_000_000, "enabled": True, "joints": []}

    async def close(self):
        pass


class _DummyActor:
    foot_scale_mm = POSE_FOOT_SCALE_MM

    def infer_feet_mm(self, obs_vec):
        assert len(obs_vec) == POSE_OBS_SIZE
        act = [0.0] * 12
        return act, pose_foot_offsets(act, self.foot_scale_mm)


class _DummyRuntime(NeuralPoseRuntime):
    def __init__(self):
        super().__init__()
        self._m = PoseManifold(device="cpu")
        self._a = _DummyActor()

    def load(self):
        return self._a, self._m


class BridgeNeuralPoseLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_streams_50hz_targets_and_holds_final_posture(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()

        async def fake_gen(endpoint, req, **kw):
            return {
                "program": [
                    {"name": "face", "arguments": {"expr": "excited"}},
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": ["front_right_carrier", "front_right_crank"],
                            "reference": "absolute",
                            "angles_deg": [45.0, 20.0],
                            "speed_pct": 80,
                        },
                    },
                    {
                        "name": "oscillate",
                        "arguments": {
                            "joints": ["front_right_shoulder"],
                            "reference": "absolute",
                            "center_deg": [0.0],
                            "amplitude_deg": [18.0],
                            "hz": 2.0,
                            "cycles": 1.0,
                            "speed_pct": 80,
                        },
                    },
                ]
            }

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "wave front right paw", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")

            walk_starts = [c for c in gw.conn.sent if c.get("t") == "intent" and c.get("name") == "walk"]
            walk_targets = [c for c in gw.conn.sent if c.get("t") == "walk_target"]
            faces = [c for c in gw.conn.sent if c.get("t") == "intent" and c.get("name") == "face"]
            stops = [c for c in gw.conn.sent if c.get("t") == "stop"]

            self.assertEqual(len(walk_starts), 1)
            self.assertEqual(walk_starts[0]["source"], "host")
            self.assertGreaterEqual(len(walk_targets), 20)
            self.assertEqual(len(faces), 2)  # acquire + release
            self.assertEqual(len(stops), 1)  # final posture hold
            self.assertNotIn("detach", stops[0])
        finally:
            await bridge.close()

    async def test_bridge_disables_c_side_stand_enabled_while_keeping_jam_enabled_armed(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        calls = []

        class _FeedbackTransport(_MockTransport):
            async def request(self, robot, kind, payload):
                calls.append((robot, kind, copy.deepcopy(payload)))
                if payload is None:
                    return {
                        "device_us": 1_000_000,
                        "scan_us": 1_000_000,
                        "enabled": True,
                        "stand_enabled": True,
                        "jam_enabled": True,
                        "tolerance_us": 400,
                        "arrival_tolerance_us": 30,
                        "no_progress_ms": 9000,
                        "progress_us": 25,
                        "joints": [],
                    }
                return payload

        gw.obs["features"] = ["walk_nominal_v1", "servo_feedback_v1"]
        snap_orig = gw.status_snapshot

        async def snap_with_feedback():
            res = await snap_orig()
            res["robots"][gw.conn.robot_id]["features"] = ["walk_nominal_v1", "servo_feedback_v1"]
            return res

        gw.status_snapshot = snap_with_feedback
        bridge = Bridge(gw, _FeedbackTransport(), generate=lambda *a, **k: {"program": []}, neural_pose_runtime=runtime)
        try:
            await bridge.event({"t": "connection", "robot_id": gw.conn.robot_id, "epoch": 1, "status": "connected"})
            for task in list(bridge.feedback_syncs):
                await task
            self.assertEqual(len(calls), 2)
            self.assertIsNone(calls[0][2])
            self.assertEqual(
                calls[1][2],
                {
                    "op": "configure",
                    "enabled": True,
                    "stand_enabled": False,
                    "jam_enabled": True,
                    "tolerance_us": 400,
                    "arrival_tolerance_us": 30,
                    "no_progress_ms": 9000,
                    "progress_us": 25,
                },
            )
        finally:
            await bridge.close()

    async def test_bridge_stops_host_stream_when_midstream_error_occurs(self):
        gw = _MockGateway()

        class _ExplodingActor(_DummyActor):
            def __init__(self):
                self.calls = 0

            def infer_feet_mm(self, obs_vec):
                self.calls += 1
                if self.calls >= 2:
                    raise RuntimeError("simulated midstream policy fault")
                return super().infer_feet_mm(obs_vec)

        runtime = _DummyRuntime()
        runtime._a = _ExplodingActor()

        async def fake_gen(endpoint, req, **kw):
            return {"program": [{"name": "stand", "arguments": {}}]}

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "stand up", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "error")
            self.assertIn("simulated midstream policy fault", res["error"])
            # Must have stopped the open-ended host walk so the P4 does not stay armed at reference_cd
            self.assertIsNotNone(gw.conn.body_command)
            self.assertEqual(gw.conn.body_command["t"], "stop")
        finally:
            await bridge.close()

    async def test_early_settle_tolerates_stance_balance_residual_and_adc_velocity_noise(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, _ = manifold.project_angles_deg(STAND_ANGLES_DEG)
        lift_op = {
            "name": "feet",
            "arguments": {"legs": ["front_right"], "offsets_mm": [[20.0, -22.0, 56.0]], "speed_pct": 35},
        }
        goal_deg, _ = manifold.project_angles_deg(manifold.resolve_spatial_deg(lift_op, stand_proj))

        # Standing start with usable feedback across all 12 joints
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": stand_proj[i],
                "filtered_model_deg": stand_proj[i],
                "commanded_model_deg": stand_proj[i],
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.obs["imu"]["angular_rate_rad_s"] = [0.02, -0.01, 0.01]

        tick_counter = {"n": 0}
        orig_obs = gw.body_sensor_observation

        def live_obs(robot_id: str) -> dict:
            obs = orig_obs(robot_id)
            tick_counter["n"] += 1
            # Converge lifted FR leg within 2.5 deg and hold 9.5 deg active balance residual on stance legs,
            # plus a synthetic 38 deg/s ADC mux velocity spike that previously blocked early-settle.
            frac = min(1.0, tick_counter["n"] / 8.0)
            for i, j in enumerate(JOINTS):
                leg_is_fr = (i // 3) == 1
                settled_target = goal_deg[i] + (2.2 if leg_is_fr else (9.5 if i % 3 == 2 else -4.0))
                val = stand_proj[i] + frac * (settled_target - stand_proj[i])
                obs["joints"][j]["filtered_model_deg"] = val
                obs["joints"][j]["model_deg"] = val
                obs["joints"][j]["velocity_deg_s"] = 38.0 if i == 0 else 4.0
            return obs

        gw.body_sensor_observation = live_obs

        async def fake_gen(endpoint, req, **kw):
            return {"program": [lift_op]}

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "lift right paw slowly", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            walk_targets = [c for c in gw.conn.sent if c.get("t") == "walk_target"]
            # Without early-settle, speed_pct=35 on ~57 deg crank travel waits ~0.90s (~45+ ticks);
            # with early-settle once converged (~0.38s), it finishes well under 30 ticks.
            self.assertLess(len(walk_targets), 30)
            self.assertGreaterEqual(len(walk_targets), 12)
        finally:
            await bridge.close()

    async def test_stand_arms_disarmed_faulted_body_and_waits_for_tight_symmetric_settle(self):
        gw = _MockGateway()
        gw.conn.last_status = {"output_armed": False, "output_fault": 1, "output_ready": False}
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, _ = manifold.project_angles_deg(STAND_ANGLES_DEG)

        # Start asymmetric (`front_left_crank = -31.5` vs `front_right_crank = -13.9`, ~10.3 deg max error)
        asym_start = [11.2, -3.8, -27.7, -5.9, 0.8, -19.5, -8.0, -2.2, -31.5, -1.2, 5.0, -13.9]
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": asym_start[i],
                "filtered_model_deg": asym_start[i],
                "commanded_model_deg": asym_start[i],
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.obs["imu"]["angular_rate_rad_s"] = [0.02, -0.01, 0.01]

        tick_counter = {"n": 0}
        orig_obs = gw.body_sensor_observation

        def live_obs(robot_id: str) -> dict:
            obs = orig_obs(robot_id)
            tick_counter["n"] += 1
            # Stay at ~10.2 deg error (which prematurely passed the old <= 13 deg check) until call 14,
            # then settle symmetrically within 1.5 deg of STAND_ANGLES_DEG.
            for i, j in enumerate(JOINTS):
                val = asym_start[i] if tick_counter["n"] < 14 else stand_proj[i] + (1.5 if i % 2 == 0 else -1.5)
                obs["joints"][j]["filtered_model_deg"] = val
                obs["joints"][j]["model_deg"] = val
            return obs

        gw.body_sensor_observation = live_obs

        async def fake_gen(endpoint, req, **kw):
            return {"program": [{"name": "stand", "arguments": {}}]}

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "stand", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            intents = [c["name"] for c in gw.conn.sent if c.get("t") == "intent"]
            self.assertEqual(intents[:2], ["stand", "walk"], "Disarmed/faulted body must arm via stand before walk stream")
            final_errs = [
                abs(gw.obs["joints"][j]["filtered_model_deg"] - stand_proj[i])
                for i, j in enumerate(JOINTS)
            ]
            self.assertLessEqual(max(final_errs), 5.0, "Stand must not exit prematurely while asymmetric error > 5 deg")
        finally:
            await bridge.close()

    async def test_stand_pose_after_stretch_waits_for_command_and_shoulder_convergence_before_stop(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, stand_foot = manifold.project_angles_deg(STAND_ANGLES_DEG)
        skewed_cmd = [7.65, -1.35, -21.11, -1.89, 3.42, -22.19, 0.90, 1.35, -21.20, -3.78, 6.75, -19.40]
        _, skewed_foot = manifold.project_angles_deg(skewed_cmd)
        stretched_start = [4.57, -12.17, -21.09, -9.33, -7.35, -20.28, -5.06, 93.55, 56.34, 2.38, 96.97, 56.19]

        class _TransientShoulderSkewActor(_DummyActor):
            def __init__(self):
                self.calls = 0

            def infer_feet_mm(self, obs_vec):
                assert len(obs_vec) == POSE_OBS_SIZE
                self.calls += 1
                # Reproduce 18:31 telemetry: policy holds +7.65 deg RL_shoulder command through 0.56 s (28 ticks)
                # before converging cleanly to stand_foot.
                act = list(skewed_foot if self.calls <= 28 else stand_foot)
                return act, pose_foot_offsets(act, self.foot_scale_mm)

        runtime._a = _TransientShoulderSkewActor()
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": stretched_start[i],
                "filtered_model_deg": stretched_start[i],
                "commanded_model_deg": stretched_start[i],
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.obs["imu"]["angular_rate_rad_s"] = [0.01, -0.01, 0.01]
        gw.clock = lambda: gw._t
        orig_send = gw.conn.send_command
        phys_deg = list(stretched_start)

        async def sim_send_command(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if command.get("t") == "walk_target":
                gw._t += 0.020
                gw.obs["feedback"]["device_us"] += 20_000
                sent_norm = (
                    torch.tensor(command["feet_mm"], dtype=torch.float64).reshape(1, 12)
                    / manifold.body.scale.repeat(4)
                )
                cmd_deg = (manifold.body.decode(sent_norm)[0] * 180.0 / math.pi).tolist()
                for idx_j, name_j in enumerate(JOINTS):
                    prev_v = phys_deg[idx_j]
                    step = max(-8.0, min(8.0, cmd_deg[idx_j] - prev_v))
                    new_v = prev_v + step
                    phys_deg[idx_j] = new_v
                    gw.obs["joints"][name_j]["filtered_model_deg"] = new_v
                    gw.obs["joints"][name_j]["model_deg"] = new_v
                    gw.obs["joints"][name_j]["commanded_model_deg"] = cmd_deg[idx_j]
                    gw.obs["joints"][name_j]["velocity_deg_s"] = (new_v - prev_v) / 0.020
            return seq

        gw.conn.send_command = sim_send_command
        gw.body_sensor_observation = lambda robot_id: gw.obs

        async def fake_gen(endpoint, req, **kw):
            return {
                "program": [
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": list(JOINTS),
                            "reference": "absolute",
                            "angles_deg": list(STAND_ANGLES_DEG),
                            "speed_pct": 50,
                        },
                    },
                    {"name": "face", "arguments": {"expr": "stand"}},
                ]
            }

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "return to stand pose", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            # Must NOT freeze via `stop` while RL_shoulder command is still +7.65 deg at 0.52 s
            self.assertGreater(runtime._a.calls, 30)
            self.assertLessEqual(abs(gw.obs["joints"]["rear_left_shoulder"]["commanded_model_deg"]), 3.5)
            self.assertLessEqual(abs(gw.obs["joints"]["rear_left_shoulder"]["filtered_model_deg"]), 3.5)
            final_errs = [abs(phys_deg[i] - stand_proj[i]) for i in range(12)]
            self.assertLessEqual(max(final_errs), 5.0)
        finally:
            await bridge.close()

    async def test_blocked_joint_recoils_in_280ms_finishes_sequence_and_returns_to_ready_without_llm_retry(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, _ = manifold.project_angles_deg(STAND_ANGLES_DEG)

        class _GoalTrackingActor(_DummyActor):
            def infer_feet_mm(self, obs_vec):
                assert len(obs_vec) == POSE_OBS_SIZE
                act = list(obs_vec[57:69])
                return act, pose_foot_offsets(act, self.foot_scale_mm)

        runtime._a = _GoalTrackingActor()

        # Seed standing posture with usable 4th-wire feedback on all 12 joints
        phys_deg = list(stand_proj)
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": phys_deg[i],
                "filtered_model_deg": phys_deg[i],
                "commanded_model_deg": phys_deg[i],
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.obs["imu"]["angular_rate_rad_s"] = [0.01, -0.01, 0.01]

        # Pace clock strictly at 20 ms per 50 Hz host sample and simulate servo tracking + obstacles:
        # - front_right_carrier (idx 10) physically blocked at <= 15.0 deg (jams mid-program segment 0)
        # - front_left_carrier (idx 7) physically blocked at <= 12.0 deg (jams final segment 2)
        obstacles_max_deg = {10: 15.0, 7: 12.0}
        fr_carrier_trace: list[float] = []
        fl_carrier_trace: list[float] = []
        rl_shoulder_trace: list[float] = []

        gw.clock = lambda: gw._t
        orig_send = gw.conn.send_command

        async def sim_send_command(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if command.get("t") == "walk_target":
                gw._t += 0.020
                gw.obs["feedback"]["device_us"] += 20_000
                sent_norm = (
                    torch.tensor(command["feet_mm"], dtype=torch.float64).reshape(1, 12)
                    / manifold.body.scale.repeat(4)
                )
                cmd_deg = (manifold.body.decode(sent_norm)[0] * 180.0 / math.pi).tolist()
                for idx_j, name_j in enumerate(JOINTS):
                    prev_v = phys_deg[idx_j]
                    desired_v = cmd_deg[idx_j]
                    if idx_j in obstacles_max_deg:
                        desired_v = min(desired_v, obstacles_max_deg[idx_j])
                    # Servo slews toward desired_v up to 8 deg/tick
                    step = max(-8.0, min(8.0, desired_v - prev_v))
                    new_v = prev_v + step
                    phys_deg[idx_j] = new_v
                    gw.obs["joints"][name_j]["filtered_model_deg"] = new_v
                    gw.obs["joints"][name_j]["model_deg"] = new_v
                    gw.obs["joints"][name_j]["commanded_model_deg"] = cmd_deg[idx_j]
                    gw.obs["joints"][name_j]["velocity_deg_s"] = (new_v - prev_v) / 0.020
                fr_carrier_trace.append(phys_deg[10])
                fl_carrier_trace.append(phys_deg[7])
                rl_shoulder_trace.append(phys_deg[0])
            return seq

        gw.conn.send_command = sim_send_command
        gw.body_sensor_observation = lambda robot_id: gw.obs

        gen_calls: list[dict] = []

        async def fake_gen(endpoint, req, **kw):
            gen_calls.append(req)
            return {
                "program": [
                    {
                        "name": "move",
                        "arguments": {
                            "joint": "front_right_carrier",
                            "reference": "absolute",
                            "angle_deg": 35.0,
                            "speed_pct": 60,
                        },
                    },
                    {
                        "name": "move",
                        "arguments": {
                            "joint": "rear_left_shoulder",
                            "reference": "absolute",
                            "angle_deg": -12.0,
                            "speed_pct": 75,
                        },
                    },
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": ["rear_left_shoulder", "front_left_carrier"],
                            "reference": "absolute",
                            "angles_deg": [0.0, 32.0],
                            "speed_pct": 60,
                        },
                    },
                ]
            }

        class _ListRecorder:
            def __init__(self):
                self.events = []

            def status(self):
                return {"enabled": True}

            def record(self, kind, payload, **meta):
                self.events.append((kind, payload))

        rec = _ListRecorder()
        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, recorder=rec, neural_pose_runtime=runtime)
        try:
            await bridge.configure(gw.conn.robot_id, "http://127.0.0.1:8794")
            sub = await bridge.submit(gw.conn.robot_id, "lift right paw, sway, lift left paw", execute=True)
            # Even if P4 emits non-releasing body events (servo_stall, tipped, rapid_movement, slip), Bridge must NEVER invoke LLM recalculation
            for kind in ("servo_stall", "tipped", "rapid_movement", "slip"):
                await bridge.event(
                    {
                        "robot_id": gw.conn.robot_id,
                        "epoch": 1,
                        "name": "body_event",
                        "data": {"kind": kind, "outputs_released": False, "joints": [{"id": 10}, {"id": 11}]},
                    }
                )
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            self.assertEqual(len(gen_calls), 1, "Must never call freestyle-0.8b LLM on body events")

            recoils = [payload for kind, payload in rec.events if kind == "joint_recoil"]
            self.assertEqual(recoils, [], "Executor must never mutate cmd_q_rad or later segment goals via hardcoded joint_recoil")

            # Verify executor did NOT hijack/mutate goal_deg prematurely mid-segment
            first_hit_15 = next(i for i, v in enumerate(fr_carrier_trace) if abs(v - 15.0) < 0.05)
            self.assertGreaterEqual(len(fr_carrier_trace) - first_hit_15, 16)

            # Verify middle unblocked segment (rear_left_shoulder -> -12 deg outward) and final return (0 deg) executed cleanly
            self.assertLess(min(rl_shoulder_trace), -10.5)
            self.assertLessEqual(abs(rl_shoulder_trace[-1]), 1.5)

            # Verify final-pose stall settled safely (~10.0 deg) without forcing an unwanted return to STAND_ANGLES_DEG
            ready_events = [kind for kind, _ in rec.events if kind in ("return_to_ready_started", "return_to_ready_completed")]
            self.assertEqual(ready_events, [])
            stops = [c for c in gw.conn.sent if c.get("t") == "stop"]
            self.assertEqual(len(stops), 1)
            self.assertNotIn("detach", stops[0])
        finally:
            await bridge.close()

    async def test_released_servo_stall_aborts_active_neural_pose_job_with_failed_error(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        entered = asyncio.Event()
        orig_obs = gw.body_sensor_observation

        def slow_obs(robot_id: str) -> dict:
            obs = orig_obs(robot_id)
            if gw.conn.latest_sample >= 2:
                entered.set()
            return obs

        gw.body_sensor_observation = slow_obs

        async def fake_gen(endpoint, req, **kw):
            return {"program": [{"name": "hold", "arguments": {"seconds": 5.0}}]}

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "long hold", execute=True)
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            await bridge.event(
                {
                    "robot_id": gw.conn.robot_id,
                    "epoch": 1,
                    "name": "body_event",
                    "data": {
                        "kind": "servo_stall",
                        "outputs_released": True,
                        "command_sequence": gw.conn.body_command_sequence,
                        "joints": [{"id": 10, "name": "front_right_carrier"}],
                    },
                }
            )
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "error")
            self.assertIn("servo_stall", res["error"])
            self.assertTrue(res["error_evidence"]["outputs_released"])
        finally:
            await bridge.close()

    async def test_adaptive_neural_unloading_runs_uninterrupted_without_hardcoded_stand_handoff(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, stand_foot = manifold.project_angles_deg(STAND_ANGLES_DEG)
        splayed_start = [-38.0, 16.0, 12.0, 2.0, -22.0, -18.0, -3.0, 18.0, -14.0, -14.0, 0.0, -28.0]

        class _AdaptiveMicrostepActor(_DummyActor):
            def __init__(self):
                self.calls = 0

            def infer_feet_mm(self, obs_vec):
                assert len(obs_vec) == POSE_OBS_SIZE
                self.calls += 1
                # Simulate neural micro-step: first 24 ticks (0.48s > old 0.28s cutoff) lift Z on rear_left,
                # then swing to stand_foot.
                if self.calls <= 24:
                    lift_act = list(stand_foot)
                    lift_act[1] = 0.42
                    lift_act[2] = 0.28
                    return lift_act, pose_foot_offsets(lift_act, self.foot_scale_mm)
                return list(stand_foot), pose_foot_offsets(stand_foot, self.foot_scale_mm)

        runtime._a = _AdaptiveMicrostepActor()
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": splayed_start[i],
                "filtered_model_deg": splayed_start[i],
                "commanded_model_deg": splayed_start[i],
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.clock = lambda: gw._t
        orig_send = gw.conn.send_command
        phys_deg = list(splayed_start)
        tick_n = {"n": 0}

        async def sim_send_command(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if command.get("t") == "walk_target":
                gw._t += 0.020
                gw.obs["feedback"]["device_us"] += 20_000
                tick_n["n"] += 1
                sent_norm = (
                    torch.tensor(command["feet_mm"], dtype=torch.float64).reshape(1, 12)
                    / manifold.body.scale.repeat(4)
                )
                cmd_deg = (manifold.body.decode(sent_norm)[0] * 180.0 / math.pi).tolist()
                for idx_j, name_j in enumerate(JOINTS):
                    prev_v = phys_deg[idx_j]
                    # Shoulder stays snagged at -38 deg for first 20 ticks (0.40s) until foot unloads Z, then tracks cleanly
                    if idx_j == 0 and tick_n["n"] <= 20:
                        new_v = -38.0
                    else:
                        step = max(-8.0, min(8.0, cmd_deg[idx_j] - prev_v))
                        new_v = prev_v + step
                    phys_deg[idx_j] = new_v
                    gw.obs["joints"][name_j]["filtered_model_deg"] = new_v
                    gw.obs["joints"][name_j]["model_deg"] = new_v
                    gw.obs["joints"][name_j]["commanded_model_deg"] = cmd_deg[idx_j]
                    gw.obs["joints"][name_j]["velocity_deg_s"] = (new_v - prev_v) / 0.020
            return seq

        gw.conn.send_command = sim_send_command
        gw.body_sensor_observation = lambda robot_id: gw.obs

        async def fake_gen(endpoint, req, **kw):
            return {
                "program": [
                    {"name": "body", "arguments": {"translation_mm": [0.0, 0.0, 0.0], "rotation_deg": [0.0, 0.0, 0.0], "legs": [], "foot_offsets_mm": [], "speed_pct": 65}},
                    {"name": "face", "arguments": {"expr": "stand"}},
                ]
            }

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "center smoothly", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            stand_intents = [c for c in gw.conn.sent if c.get("t") == "intent" and c.get("name") == "stand"]
            self.assertEqual(stand_intents, [], "Must never interrupt 50 Hz neural policy with hardcoded stand intent")
            self.assertLessEqual(abs(gw.obs["joints"]["rear_left_shoulder"]["filtered_model_deg"] - stand_proj[0]), 3.5)
        finally:
            await bridge.close()

    async def test_stance_deflection_completes_program_without_synthetic_jam_or_replan(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, _ = manifold.project_angles_deg(STAND_ANGLES_DEG)
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": stand_proj[i],
                "filtered_model_deg": stand_proj[i],
                "commanded_model_deg": stand_proj[i],
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.obs["imu"]["angular_rate_rad_s"] = [0.01, -0.01, 0.01]
        gw.clock = lambda: gw._t
        orig_send = gw.conn.send_command

        async def sim_send_command(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if command.get("t") == "walk_target":
                gw._t += 0.020
                gw.obs["feedback"]["device_us"] += 20_000
                sent_norm = (
                    torch.tensor(command["feet_mm"], dtype=torch.float64).reshape(1, 12)
                    / manifold.body.scale.repeat(4)
                )
                cmd_deg = (manifold.body.decode(sent_norm)[0] * 180.0 / math.pi).tolist()
                for idx_j, name_j in enumerate(JOINTS):
                    # Deflect rear_left_shoulder and rear_right leg under static carpet friction
                    if idx_j in (0, 4, 5):
                        new_v = -18.5 if idx_j == 0 else STAND_ANGLES_DEG[idx_j]
                    else:
                        new_v = cmd_deg[idx_j]
                    prev_v = gw.obs["joints"][name_j]["filtered_model_deg"]
                    gw.obs["joints"][name_j]["filtered_model_deg"] = new_v
                    gw.obs["joints"][name_j]["model_deg"] = new_v
                    gw.obs["joints"][name_j]["commanded_model_deg"] = cmd_deg[idx_j]
                    gw.obs["joints"][name_j]["velocity_deg_s"] = (new_v - prev_v) / 0.020
            return seq

        gw.conn.send_command = sim_send_command
        gw.body_sensor_observation = lambda robot_id: gw.obs

        gen_requests = []

        async def fake_gen(endpoint, req, **kw):
            gen_requests.append(copy.deepcopy(req))
            return {
                "program": [
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": list(JOINTS),
                            "reference": "absolute",
                            "angles_deg": [0.0, -21.8, 19.98] * 4,
                            "speed_pct": 60,
                        },
                    },
                    {"name": "hold", "arguments": {"seconds": 0.4}},
                ]
            }

        class _GoalTrackingActor(_DummyActor):
            def infer_feet_mm(self, obs_vec):
                assert len(obs_vec) == POSE_OBS_SIZE
                goal_norm = list(obs_vec[57:69])
                return goal_norm, pose_foot_offsets(goal_norm, self.foot_scale_mm)

        runtime._a = _GoalTrackingActor()
        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            await bridge.configure(gw.conn.robot_id, "http://127.0.0.1:8794")
            sub = await bridge.submit(gw.conn.robot_id, "rest down", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            self.assertIsNone(res.get("error"))
            self.assertEqual(len(gen_requests), 1, "Must complete program directly without synthetic stance_transition_jam replan")
        finally:
            await bridge.close()

    async def test_active_mid_step_past_nominal_budget_finishes_planting_before_stop(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, _ = manifold.project_angles_deg(STAND_ANGLES_DEG)
        init_deg = list(stand_proj)
        init_deg[0] = -24.0
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": init_deg[i],
                "filtered_model_deg": init_deg[i],
                "commanded_model_deg": init_deg[i],
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.obs["imu"]["angular_rate_rad_s"] = [0.01, -0.01, 0.01]
        gw.clock = lambda: gw._t
        orig_send = gw.conn.send_command
        t0 = gw._t

        class _LateLandingActor(_DummyActor):
            def infer_feet_mm(self, obs_vec):
                goal_norm = list(obs_vec[57:69])
                dt = gw._t - t0
                # Simulate an active carpet step still airborne at t=4.4s and landing cleanly at t=5.0s
                if dt < 4.95:
                    goal_norm[2] = min(1.0, goal_norm[2] + 0.28)
                return goal_norm, pose_foot_offsets(goal_norm, self.foot_scale_mm)

        async def sim_send_command(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if command.get("t") == "walk_target":
                gw._t += 0.020
                gw.obs["feedback"]["device_us"] += 20_000
                sent_norm = (
                    torch.tensor(command["feet_mm"], dtype=torch.float64).reshape(1, 12)
                    / manifold.body.scale.repeat(4)
                )
                cmd_deg = (manifold.body.decode(sent_norm)[0] * 180.0 / math.pi).tolist()
                dt = gw._t - t0
                for idx_j, name_j in enumerate(JOINTS):
                    prev_v = gw.obs["joints"][name_j]["filtered_model_deg"]
                    if dt < 4.95 and idx_j == 0:
                        new_v = max(stand_proj[0], prev_v + 0.42)
                    elif dt < 4.95 and idx_j == 1:
                        # Carrier lags +16 deg lifted command while paw is swinging
                        new_v = prev_v + 0.45 * math.sin(dt * 6.0)
                    else:
                        new_v = prev_v + 0.35 * (cmd_deg[idx_j] - prev_v)
                    gw.obs["joints"][name_j]["filtered_model_deg"] = new_v
                    gw.obs["joints"][name_j]["model_deg"] = new_v
                    gw.obs["joints"][name_j]["commanded_model_deg"] = cmd_deg[idx_j]
                    gw.obs["joints"][name_j]["velocity_deg_s"] = (new_v - prev_v) / 0.020
            return seq

        gw.conn.send_command = sim_send_command
        gw.body_sensor_observation = lambda robot_id: gw.obs
        runtime._a = _LateLandingActor()

        async def fake_gen(endpoint, req, **kw):
            return {"program": [{"name": "stand", "arguments": {}}]}

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "stand", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            self.assertGreater(gw._t - t0, 4.95, "Executor must not sever an active mid-swing step at 4.4s")
            final_carrier_gap = abs(
                gw.obs["joints"]["rear_left_carrier"]["commanded_model_deg"]
                - gw.obs["joints"]["rear_left_carrier"]["filtered_model_deg"]
            )
            self.assertLessEqual(final_carrier_gap, 5.0, "Final command before stop must be planted, not mid-air")
        finally:
            await bridge.close()

    async def test_adc_jitter_on_pinned_shoulder_recoils_cleanly_before_hold_and_refreshes_post_stand_start(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, _ = manifold.project_angles_deg(STAND_ANGLES_DEG)

        # Cold-boot disarmed state with splayed RL shoulder (-32.75 deg) before native `stand` arms servos
        gw.conn.last_status = {"output_armed": False, "output_fault": 0, "imu": gw.obs["imu"]}
        phys_deg = list(stand_proj)
        phys_deg[0] = -32.75
        phys_deg[2] = 55.72
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": phys_deg[i],
                "filtered_model_deg": phys_deg[i],
                "commanded_model_deg": None,
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.obs["imu"]["angular_rate_rad_s"] = [0.01, -0.01, 0.01]
        gw.clock = lambda: gw._t
        orig_send = gw.conn.send_command
        tick_counter = {"n": 0}
        hold_rl_cmds: list[float] = []

        async def sim_send_command(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if (
                command.get("t") == "intent"
                and command.get("name") == "walk"
                and not gw.conn.last_status["output_armed"]
                and abs(phys_deg[2]) > 45.0
            ):
                # Mirror P4 body.c:1164 rejecting cold-boot walk when crank (+55.72 deg) is folded outside walk entry limits
                fut = asyncio.get_running_loop().create_future()
                fut.set_result({"t": "rejected", "seq": seq, "code": "reference"})
                gw.conn.pending[seq].acknowledgement = fut
                return seq
            if command.get("t") == "intent" and command.get("name") == "stand":
                # Native `stand` arms servos and settles RL shoulder at -16.45 deg under floor friction
                gw.conn.last_status["output_armed"] = True
                for i, j in enumerate(JOINTS):
                    phys_deg[i] = -16.45 if i == 0 else stand_proj[i]
                    gw.obs["joints"][j]["filtered_model_deg"] = phys_deg[i]
                    gw.obs["joints"][j]["model_deg"] = phys_deg[i]
                    gw.obs["joints"][j]["commanded_model_deg"] = phys_deg[i]
            elif command.get("t") == "walk_target":
                gw._t += 0.020
                gw.obs["feedback"]["device_us"] += 20_000
                tick_counter["n"] += 1
                sent_norm = (
                    torch.tensor(command["feet_mm"], dtype=torch.float64).reshape(1, 12)
                    / manifold.body.scale.repeat(4)
                )
                cmd_deg = (manifold.body.decode(sent_norm)[0] * 180.0 / math.pi).tolist()
                hold_rl_cmds.append(cmd_deg[0])
                for idx_j, name_j in enumerate(JOINTS):
                    prev_v = phys_deg[idx_j]
                    if idx_j == 0:
                        # Simulate carpet/load sag: RL shoulder settles 15 deg below cmd_deg with finite slew + ADC ripple
                        jitter = 0.25 if (tick_counter["n"] % 2 == 0) else -0.25
                        sag_target = cmd_deg[0] - 15.0
                        step0 = 0.0 if tick_counter["n"] == 1 else max(-4.0, min(4.0, sag_target - prev_v))
                        new_v = prev_v + step0 + (0.0 if tick_counter["n"] == 1 else jitter)
                    else:
                        step = max(-8.0, min(8.0, cmd_deg[idx_j] - prev_v))
                        new_v = prev_v + step
                    phys_deg[idx_j] = new_v
                    gw.obs["joints"][name_j]["filtered_model_deg"] = new_v
                    gw.obs["joints"][name_j]["model_deg"] = new_v
                    gw.obs["joints"][name_j]["commanded_model_deg"] = cmd_deg[idx_j]
                    gw.obs["joints"][name_j]["velocity_deg_s"] = (new_v - prev_v) / 0.020
            return seq

        gw.conn.send_command = sim_send_command
        gw.body_sensor_observation = lambda robot_id: gw.obs

        class _GoalTrackingActor(_DummyActor):
            def infer_feet_mm(self, obs_vec):
                assert len(obs_vec) == POSE_OBS_SIZE
                goal_norm = list(obs_vec[57:69])
                return goal_norm, pose_foot_offsets(goal_norm, self.foot_scale_mm)

        runtime._a = _GoalTrackingActor()

        async def fake_gen(endpoint, req, **kw):
            return {
                "program": [
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": list(JOINTS),
                            "angles_deg": list(STAND_ANGLES_DEG),
                            "reference": "absolute",
                            "speed_pct": 60,
                        },
                    },
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": list(JOINTS),
                            "angles_deg": [0.0, -16.0, -22.0, 0.0, -16.0, -22.0, 0.0, 40.0, 46.0, 0.0, 40.0, 46.0],
                            "reference": "absolute",
                            "speed_pct": 50,
                        },
                    },
                    {"name": "hold", "arguments": {"seconds": 0.4}},
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": list(JOINTS),
                            "angles_deg": list(STAND_ANGLES_DEG),
                            "reference": "absolute",
                            "speed_pct": 60,
                        },
                    },
                    {"name": "hold", "arguments": {"seconds": 0.4}},
                ]
            }

        recorded_events: list[tuple[str, dict]] = []
        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        orig_record = bridge.record

        def spy_record(job, kind, payload, **kw):
            recorded_events.append((kind, payload))
            return orig_record(job, kind, payload, **kw)

        bridge.record = spy_record
        try:
            sub = await bridge.submit(gw.conn.robot_id, "Perform a whole-body stretch.", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            preps = [p for k, p in recorded_events if k == "motion_prepared"]
            self.assertAlmostEqual(
                preps[0]["start"]["rear_left_shoulder"],
                -16.45,
                delta=0.5,
                msg="motion_prepared start must reflect refreshed post-stand posture rather than stale cold-boot -32.75 deg",
            )
            # Across all 3 pose segments and 2 holds under 15 deg load sag, target and cmd_q_rad must NEVER ratchet negative!
            for p in preps:
                self.assertAlmostEqual(p["target"]["rear_left_shoulder"], 0.0, delta=0.5)
            recoils = [p for k, p in recorded_events if k == "joint_recoil"]
            self.assertEqual(recoils, [])
            self.assertGreaterEqual(
                min(hold_rl_cmds[-20:]),
                -1.5,
                msg="RL shoulder command must stay at commanded 0 deg target rather than ratcheting negative across segments",
            )
        finally:
            await bridge.close()

    async def test_cold_boot_in_range_arms_directly_into_50hz_neural_stream_without_legacy_stand(self):
        gw = _MockGateway()
        runtime = _DummyRuntime()
        manifold = runtime._m
        stand_proj, _ = manifold.project_angles_deg(STAND_ANGLES_DEG)
        gw.conn.last_status = {"output_armed": False, "output_fault": 0, "imu": gw.obs["imu"]}
        phys_deg = list(stand_proj)
        phys_deg[0] = -16.3
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": phys_deg[i],
                "filtered_model_deg": phys_deg[i],
                "commanded_model_deg": None,
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        gw.obs["imu"]["angular_rate_rad_s"] = [0.01, -0.01, 0.01]
        gw.clock = lambda: gw._t
        orig_send = gw.conn.send_command

        async def sim_send_command(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if command.get("t") == "intent" and command.get("name") == "walk":
                gw.conn.last_status["output_armed"] = True
            elif command.get("t") == "walk_target":
                gw._t += 0.020
                gw.obs["feedback"]["device_us"] += 20_000
                sent_norm = (
                    torch.tensor(command["feet_mm"], dtype=torch.float64).reshape(1, 12)
                    / manifold.body.scale.repeat(4)
                )
                cmd_deg = (manifold.body.decode(sent_norm)[0] * 180.0 / math.pi).tolist()
                for idx_j, name_j in enumerate(JOINTS):
                    prev_v = phys_deg[idx_j]
                    new_v = prev_v + max(-6.0, min(6.0, cmd_deg[idx_j] - prev_v))
                    phys_deg[idx_j] = new_v
                    gw.obs["joints"][name_j]["filtered_model_deg"] = new_v
                    gw.obs["joints"][name_j]["model_deg"] = new_v
                    gw.obs["joints"][name_j]["commanded_model_deg"] = cmd_deg[idx_j]
                    gw.obs["joints"][name_j]["velocity_deg_s"] = (new_v - prev_v) / 0.020
            return seq

        gw.conn.send_command = sim_send_command
        gw.body_sensor_observation = lambda robot_id: gw.obs

        class _GoalTrackingActor(_DummyActor):
            def infer_feet_mm(self, obs_vec):
                goal_norm = list(obs_vec[57:69])
                return goal_norm, pose_foot_offsets(goal_norm, self.foot_scale_mm)

        runtime._a = _GoalTrackingActor()

        async def fake_gen(endpoint, req, **kw):
            return {"program": [{"name": "stand", "arguments": {}}]}

        bridge = Bridge(gw, _MockTransport(), generate=fake_gen, neural_pose_runtime=runtime)
        try:
            sub = await bridge.submit(gw.conn.robot_id, "stand up", execute=True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed")
            stand_intents = [c for c in gw.conn.sent if c.get("t") == "intent" and c.get("name") == "stand"]
            self.assertEqual(stand_intents, [], "Cold boot in walk-entry range must arm directly into 50 Hz neural stream")
            self.assertLessEqual(abs(phys_deg[0] - stand_proj[0]), 2.0)
        finally:
            await bridge.close()

    def test_overhead_118deg_carrier_singularity_returns_smoothly_to_stand(self):
        """Regression for [0, 118, 55] deg overhead stretch crossing concave 4-bar toggle boundary on return to stand."""
        manifold = PoseManifold(device="cpu")
        cal_joints = [
            {"id": 0, "channel": 0, "home_us": 1760, "invert": False, "home_cd": 0, "us_per_degree": 11.111111},
            {"id": 1, "channel": 1, "home_us": 2750, "invert": True, "home_cd": -3087, "us_per_degree": 11.111111},
            {"id": 2, "channel": 2, "home_us": 2870, "invert": True, "home_cd": -11768, "us_per_degree": 11.111111},
            {"id": 3, "channel": 3, "home_us": 1650, "invert": True, "home_cd": 0, "us_per_degree": 11.111111},
            {"id": 4, "channel": 4, "home_us": 415, "invert": False, "home_cd": -3087, "us_per_degree": 11.111111},
            {"id": 5, "channel": 5, "home_us": 440, "invert": False, "home_cd": -11768, "us_per_degree": 11.111111},
            {"id": 6, "channel": 6, "home_us": 1650, "invert": True, "home_cd": 0, "us_per_degree": 11.111111},
            {"id": 7, "channel": 7, "home_us": 2740, "invert": True, "home_cd": -3087, "us_per_degree": 11.111111},
            {"id": 8, "channel": 8, "home_us": 2750, "invert": True, "home_cd": -11768, "us_per_degree": 11.111111},
            {"id": 9, "channel": 9, "home_us": 1700, "invert": False, "home_cd": 0, "us_per_degree": 11.111111},
            {"id": 10, "channel": 10, "home_us": 560, "invert": False, "home_cd": -3087, "us_per_degree": 11.111111},
            {"id": 11, "channel": 11, "home_us": 575, "invert": False, "home_cd": -11768, "us_per_degree": 11.111111},
        ]
        live_body = manifold.body_for_calibration(cal_joints)
        stand_proj, stand_foot = manifold.project_angles_deg(STAND_ANGLES_DEG, body=live_body)

        # 1. Direct step_host_command from [0, 118, 16] deg (Study A 155 mm reach) on all 4 legs -> stand_foot
        q_rad = torch.tensor([[0.0, 118.0, 16.0] * 4], dtype=torch.float64) * (math.pi / 180.0)
        prev_deg = [0.0, 118.0, 16.0] * 4
        max_single_step_deg = 0.0
        for _ in range(30):
            q_rad, _, _ = manifold.step_host_command(stand_foot, q_rad, speed_scale=0.5, body=live_body)
            cur_deg = [v * 180.0 / math.pi for v in q_rad[0].tolist()]
            max_single_step_deg = max(max_single_step_deg, max(abs(a - b) for a, b in zip(cur_deg, prev_deg)))
            prev_deg = cur_deg
        self.assertLessEqual(max_single_step_deg, 7.5, "Manifold step out of +118 deg must respect motor slew rate")
        for i in range(12):
            self.assertAlmostEqual(prev_deg[i], stand_proj[i], delta=1.0)

        # 2. Full closed-loop NeuralPoseActor trajectory from stretch [0, -18, -42, ..., 0, 118, 16] -> STAND_ANGLES
        policy_path = resolve_active_policy_path()
        if policy_path is not None and policy_path.exists():
            actor = NeuralPoseActor(policy_path)
            hist = PoseObservationHistory()
            q_cur = [-0.2, -18.0, -41.8, 0.5, -18.0, -42.2, -1.6, 118.0, 16.0, -1.3, 118.0, 16.0]
            q_cmd_rad = torch.tensor([q_cur], dtype=torch.float64) * (math.pi / 180.0)
            prev_act = [0.0] * 12
            for tick in range(70):
                cmd_deg = [v * 180.0 / math.pi for v in q_cmd_rad[0].tolist()]
                feat = assemble_pose_features(
                    measured_deg=q_cur,
                    commanded_deg=cmd_deg,
                    velocity_deg_s=[0.0] * 12,
                    usable_flags=[True] * 12,
                    orientation_wxyz=[0.997, 0.062, 0.008, -0.042],
                    angular_rate_rad_s=[0.0, 0.0, 0.0],
                    acceleration_m_s2=[-0.14, 1.68, 9.46],
                    goal_joint_deg=stand_proj,
                    goal_foot_norm=stand_foot,
                    leg_support=[1.0, 1.0, 1.0, 1.0],
                    speed_scale=0.5,
                    previous_action=prev_act,
                )
                act, _ = actor.infer_feet_mm(hist.push_and_project(tick * 0.02, feat))
                q_cmd_rad, prev_act, _ = manifold.step_host_command(act, q_cmd_rad, speed_scale=0.5, body=live_body)
                new_cmd = [v * 180.0 / math.pi for v in q_cmd_rad[0].tolist()]
                for j in range(12):
                    q_cur[j] += max(-6.0, min(6.0, new_cmd[j] - q_cur[j]))
            final_cmd = [v * 180.0 / math.pi for v in q_cmd_rad[0].tolist()]
            self.assertLessEqual(abs(final_cmd[7] - stand_proj[7]), 12.0, f"FL carrier stayed stuck at {final_cmd[7]}")
            self.assertLessEqual(abs(final_cmd[10] - stand_proj[10]), 12.0, f"FR carrier stayed stuck at {final_cmd[10]}")


def run_mujoco_qualification(policy_path: Path) -> dict:
    """Evaluate the trained (512, 256, 128) policy.onnx in authoritative 500 Hz GaitEnvironment."""
    from gateway.neural_gait.environment import EnvironmentConfig, GaitEnvironment
    from experiments.freestyle.neural_pose.mdp import full_four_bar_qpos20
    import experiments.freestyle.freestyle_curriculum as fc

    actor = NeuralPoseActor(policy_path)
    env_json = policy_path.parent / "environment.json"
    manifold = PoseManifold(env_json, device="cpu") if env_json.exists() else PoseManifold(device="cpu")
    cfg = replace(
        EnvironmentConfig(**vars(manifold.env_config)),
        collision_profile="locomotion",
        balance_enabled=False,
        heading_feedback_enabled=False,
        control_hz=50,
        physics_hz=500,
        foot_action_scale_mm=list(POSE_FOOT_SCALE_MM),
        randomization=0.0,
    )
    sim = GaitEnvironment(cfg, include_assembly=True, include_visuals=False)
    total_mass = float(sim.model.body_subtreemass[1])
    joint_qpos_adrs = [int(sim.model.jnt_qposadr[sim.model.joint(j).id]) for j in JOINTS]
    act_ids = [int(sim.model.actuator(j).id) for j in JOINTS]

    def _run_scenario(
        name: str,
        init_deg: list[float],
        program: list[dict],
        *,
        suspended: bool = False,
        faulted_joints: set[int] = frozenset(),
        push_at_s: float | None = None,
        cmd_delay_ticks: int = 0,
        obs_delay_ticks: int = 0,
        servo_kp_scale: float = 1.0,
        servo_kd_scale: float = 1.0,
        floor_friction: float | None = None,
        adc_vel_spikes: bool = False,
        carpet_snag_k_n_m: float = 0.0,
        relocking_carpet_legs: tuple[int, ...] = (),
    ) -> dict:
        from collections import deque

        sim.reset(seed=42)
        rng = np.random.default_rng(1234)
        orig_geom_friction = sim.model.geom_friction.copy()
        if floor_friction is not None:
            sim.model.geom_friction[:, 0] = float(floor_friction)
        base_kp = float(cfg.servo_kp) * float(servo_kp_scale)
        base_kd = float(cfg.servo_kd) * float(servo_kd_scale)
        for act_id in act_ids:
            sim.model.actuator_gainprm[act_id, 0] = base_kp
            sim.model.actuator_biasprm[act_id, 1] = -base_kp
            sim.model.actuator_biasprm[act_id, 2] = -base_kd
        init_proj_deg, init_foot = manifold.project_angles_deg(init_deg)
        q20 = full_four_bar_qpos20(
            manifold.body,
            torch.tensor(init_proj_deg, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0),
        )[0].numpy()

        # Write all 20 four-bar joints into MuJoCo
        for j_i in range(1, sim.model.njnt):
            pass
        # Map 20 joints by exact joint name order in full_four_bar_qpos20
        legs = ("rear_left", "rear_right", "front_left", "front_right")
        axes5 = ("shoulder", "carrier", "pickup", "crank", "rod")
        idx20 = 0
        for leg in legs:
            for ax in axes5:
                jid = sim.model.joint(f"{leg}_{ax}").id
                sim.data.qpos[sim.model.jnt_qposadr[jid]] = float(q20[idx20])
                idx20 += 1

        pts, _ = manifold.body.forward(
            torch.tensor(init_proj_deg, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0)
        )
        lowest_z_m = float(pts[0, :, 2].min().item()) * 1e-3
        sim.data.qpos[0] = 0.0
        sim.data.qpos[1] = 0.0
        sim.data.qpos[2] = 0.28 if suspended else max(0.055, -lowest_z_m + 0.018)
        sim.data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
        sim.data.qvel[:] = 0.0
        import mujoco

        mujoco.mj_forward(sim.model, sim.data)
        init_q_rad = torch.tensor(init_proj_deg, dtype=torch.float64).reshape(1, 12) * (math.pi / 180.0)
        _, init_phys_rad = manifold.body.pwm(init_q_rad)
        init_ctrl = init_phys_rad[0].numpy().copy()
        if (carpet_snag_k_n_m > 0.0 or relocking_carpet_legs) and not suspended:
            # Let all feet settle firmly onto the z=0 floor under gravity before starting the snag scenario
            for _ in range(120):
                for c_i in range(12):
                    sim.data.ctrl[act_ids[c_i]] = float(init_ctrl[c_i])
                mujoco.mj_step(sim.model, sim.data)
            init_proj_deg = [float(sim.data.qpos[a] * 180.0 / math.pi) for a in joint_qpos_adrs]
            init_proj_deg, init_foot = manifold.project_angles_deg(init_proj_deg)
            init_q_rad = torch.tensor(init_proj_deg, dtype=torch.float64).reshape(1, 12) * (math.pi / 180.0)
            _, init_phys_rad = manifold.body.pwm(init_q_rad)
            init_ctrl = init_phys_rad[0].numpy().copy()
        sim.commanded_deg = np.asarray(init_proj_deg, dtype=np.float64)

        obs_dict = {
            "joints": {
                JOINTS[i]: {
                    "home_deg": STAND_ANGLES_DEG[i],
                    "filtered_model_deg": init_proj_deg[i],
                    "commanded_model_deg": init_proj_deg[i],
                    "feedback_usable": i not in faulted_joints,
                }
                for i in range(12)
            },
            "joint_speed_limit_deg_s": 545.45,
        }
        segments = compile_goal_segments(program, obs_dict, manifold)
        history = PoseObservationHistory()
        prev_action = list(init_foot)

        t_sim = 0.0
        pushed = False
        min_up_cos = 1.0
        min_cmd_carrier_deg = 999.0
        seg_errors_deg = []
        hold_cmd_p2p_list = []
        hold_joint_p2p_list = []
        infer_ms = []

        cmd_queue = deque([init_ctrl.copy() for _ in range(cmd_delay_ticks + 1)], maxlen=cmd_delay_ticks + 1)

        filt_q_deg = np.asarray(init_proj_deg, dtype=np.float64).copy()
        init_pkt = (
            list(init_proj_deg),
            [0.0] * 12,
            list(init_proj_deg),
            sim.data.qpos[3:7].tolist(),
            [0.0, 0.0, 0.0],
            [0.0, 0.0, 9.81],
        )
        obs_queue = deque([init_pkt for _ in range(obs_delay_ticks + 1)], maxlen=obs_delay_ticks + 1)
        held_pkt = init_pkt

        hold_goal_deg = list(init_proj_deg)
        hold_goal_foot = list(init_foot)
        hold_support = manifold.infer_leg_support(hold_goal_deg)

        import time

        from experiments.freestyle.neural_pose.goals import sample_goal_segment_at

        for seg in segments:
            if seg["kind"] not in ("pose_goal", "trajectory_goal", "oscillate_goal", "hold"):
                continue
            if seg["kind"] == "hold":
                dur = seg["seconds"]
            elif seg["kind"] == "trajectory_goal":
                dur = seg["duration_s"] + (0.24 if seg.get("settle_end", True) else 0.0)
            else:
                dur = seg["duration_s"]
            max_dur = max(dur + 2.2, 4.4) if (seg["kind"] == "pose_goal" and seg.get("is_stand") and not suspended) else dur
            min_steps = max(1, int(round(dur * 50)))
            max_steps = max(min_steps, int(round(max_dur * 50)))
            seg_cmd_trace = []
            seg_joint_trace = []
            for s_i in range(max_steps):
                t_seg = s_i * 0.02
                g_deg, g_foot, sup, spd = sample_goal_segment_at(
                    seg,
                    t_seg,
                    manifold,
                    hold_state=(hold_goal_deg, hold_goal_foot, hold_support),
                )

                # Read sensors from GaitEnvironment (with optional One-Euro filter + Wi-Fi/ADC transport delay)
                true_q_deg = [float(sim.data.qpos[a] * 180.0 / math.pi) for a in joint_qpos_adrs]
                true_v_deg = [
                    float(sim.data.qvel[sim.model.jnt_dofadr[sim.model.joint(j).id]] * 180.0 / math.pi)
                    for j in JOINTS
                ]
                if obs_delay_ticks > 0:
                    prev_filt = filt_q_deg.copy()
                    filt_q_deg = prev_filt + 0.24 * (np.asarray(true_q_deg) - prev_filt)
                    vel_est = ((filt_q_deg - prev_filt) / 0.02).tolist()
                    if adc_vel_spikes:
                        for j_i in range(12):
                            if rng.random() < 0.05:
                                vel_est[j_i] += float(rng.choice([-1.0, 1.0]) * rng.uniform(25.0, 110.0))
                    p4_cmd_now = (cmd_queue[0] * (180.0 / math.pi)).tolist()
                    obs_queue.append(
                        (
                            filt_q_deg.tolist(),
                            vel_est,
                            p4_cmd_now,
                            sim.data.qpos[3:7].tolist(),
                            sim.data.sensor("gyro").data.tolist(),
                            sim.data.sensor("accel").data.tolist(),
                        )
                    )
                    arrived = obs_queue[0]
                    if rng.random() >= 0.20:
                        held_pkt = arrived
                    q_obs, v_obs, cmd_deg, quat, gyro, accel = held_pkt
                else:
                    q_obs = true_q_deg
                    v_obs = true_v_deg
                    cmd_deg = sim.commanded_deg.tolist()
                    quat = sim.data.qpos[3:7].tolist()
                    gyro = sim.data.sensor("gyro").data.tolist()
                    accel = sim.data.sensor("accel").data.tolist()

                usable = [i not in faulted_joints for i in range(12)]
                meas = [999.0 if not usable[i] else q_obs[i] for i in range(12)]

                feat = assemble_pose_features(
                    measured_deg=meas,
                    commanded_deg=cmd_deg,
                    velocity_deg_s=v_obs,
                    usable_flags=usable,
                    orientation_wxyz=quat,
                    angular_rate_rad_s=gyro,
                    acceleration_m_s2=accel,
                    goal_joint_deg=g_deg,
                    goal_foot_norm=g_foot,
                    leg_support=sup,
                    speed_scale=spd,
                    previous_action=prev_action,
                )
                obs_1290 = history.push_and_project(t_sim + 0.02, feat)
                t0 = time.perf_counter()
                act, _ = actor.infer_feet_mm(obs_1290)
                infer_ms.append((time.perf_counter() - t0) * 1000.0)

                q_log_prev = torch.tensor(sim.commanded_deg, dtype=torch.float64).reshape(1, 12) * (math.pi / 180.0)
                q_log_next, prev_action, _ = manifold.step_host_command(act, q_log_prev, speed_scale=spd)
                _, q_phys_next = manifold.body.pwm(q_log_next)
                sim.commanded_deg = (q_log_next[0] * (180.0 / math.pi)).numpy()
                cmd_queue.append(q_phys_next[0].numpy().copy())
                ctrl_rad = cmd_queue[0]
                seg_cmd_trace.append(sim.commanded_deg.copy())
                min_cmd_carrier_deg = min(min_cmd_carrier_deg, min(float(sim.commanded_deg[c]) for c in (1, 4, 7, 10)))
                seg_joint_trace.append(np.asarray(true_q_deg, dtype=np.float64))

                if push_at_s is not None and not pushed and t_sim >= push_at_s:
                    sim.data.qvel[0] += 0.16
                    sim.data.qvel[1] -= 0.14
                    pushed = True

                torso_id = sim.model.body("torso").id
                pickup_body_ids = [int(sim.model.body(f"{l}_pickup_body").id) for l in legs]
                foot_site_ids = [int(sim.model.site(f"{l}_reference").id) for l in legs]
                sh_jids = [int(sim.model.joint(f"{l}_shoulder").id) for l in legs]
                # Track RL foot vertical clearance in true MuJoCo world-frame Z (mm above grounded floor contact Z)
                cur_rl_z_mm = float(sim.data.site_xpos[foot_site_ids[0], 2] * 1000.0)
                rl_sh_jid = sh_jids[0]
                if s_i == 0 and t_sim == 0.0:
                    floor_rl_z_mm = cur_rl_z_mm
                    max_rl_lift_mm = 0.0
                    orig_sh_limited = [int(sim.model.jnt_limited[jid]) for jid in sh_jids]
                    orig_sh_range = [sim.model.jnt_range[jid].copy() for jid in sh_jids]
                    rl_carpet_locked = bool(carpet_snag_k_n_m > 0.0)
                    rl_carpet_grounded_once = False
                    if rl_carpet_locked:
                        # Unilateral carpet-pile shoulder lock at -36 deg until rear_left foot lifts >= 6 mm clear of floor
                        sim.model.jnt_limited[rl_sh_jid] = 1
                        sim.model.jnt_range[rl_sh_jid] = [math.radians(-70.0), math.radians(-36.0)]
                    relock_floor_mm = [float(sim.data.site_xpos[foot_site_ids[l_i], 2] * 1000.0) for l_i in range(4)]
                    relock_unlocked = [l_i not in relocking_carpet_legs for l_i in range(4)]
                    relock_airborne = [False] * 4
                    for l_i in relocking_carpet_legs:
                        cur_sh_r = float(sim.data.qpos[joint_qpos_adrs[3 * l_i]])
                        sim.model.jnt_limited[sh_jids[l_i]] = 1
                        if cur_sh_r < 0.0:
                            sim.model.jnt_range[sh_jids[l_i]] = [orig_sh_range[l_i][0], cur_sh_r]
                        else:
                            sim.model.jnt_range[sh_jids[l_i]] = [cur_sh_r, orig_sh_range[l_i][1]]
                if rl_carpet_grounded_once or carpet_snag_k_n_m <= 0.0:
                    max_rl_lift_mm = max(max_rl_lift_mm, cur_rl_z_mm - floor_rl_z_mm)

                for _ in range(10):
                    if suspended:
                        pos = sim.data.qpos[:3]
                        vel = sim.data.qvel[:3]
                        qw, qx, qy, qz = sim.data.qpos[3:7]
                        ang_v = sim.data.qvel[3:6]
                        f = np.array(
                            [
                                22.0 * (0.0 - pos[0]) - 4.5 * vel[0],
                                22.0 * (0.0 - pos[1]) - 4.5 * vel[1],
                                total_mass * 9.81 + 45.0 * (0.28 - pos[2]) - 6.5 * vel[2],
                            ]
                        )
                        zwx = 2.0 * (qx * qz + qw * qy)
                        zwy = 2.0 * (qy * qz - qw * qx)
                        tau = np.array([0.65 * zwy, -0.65 * zwx, 0.0]) - 0.06 * ang_v
                        sim.data.xfrc_applied[torso_id, :3] = f
                        sim.data.xfrc_applied[torso_id, 3:6] = tau
                    else:
                        sim.data.xfrc_applied[torso_id, :] = 0.0
                        rl_pb = pickup_body_ids[0]
                        sub_rl_z_mm = float(sim.data.site_xpos[foot_site_ids[0], 2] * 1000.0)
                        in_floor_contact = any(
                            int(sim.model.geom_bodyid[sim.data.contact[c_idx].geom1]) == rl_pb
                            or int(sim.model.geom_bodyid[sim.data.contact[c_idx].geom2]) == rl_pb
                            for c_idx in range(int(sim.data.ncon))
                        )
                        if in_floor_contact:
                            rl_carpet_grounded_once = True
                            floor_rl_z_mm = min(floor_rl_z_mm, sub_rl_z_mm)
                        elif rl_carpet_grounded_once:
                            max_rl_lift_mm = max(max_rl_lift_mm, sub_rl_z_mm - floor_rl_z_mm)
                            if rl_carpet_locked and (sub_rl_z_mm - floor_rl_z_mm) >= 6.0:
                                rl_carpet_locked = False
                                sim.model.jnt_limited[rl_sh_jid] = orig_sh_limited[0]
                                sim.model.jnt_range[rl_sh_jid] = orig_sh_range[0]
                        for l_i in relocking_carpet_legs:
                            if relock_unlocked[l_i]:
                                continue
                            pb_i = pickup_body_ids[l_i]
                            z_i_mm = float(sim.data.site_xpos[foot_site_ids[l_i], 2] * 1000.0)
                            cur_sh_r = float(sim.data.qpos[joint_qpos_adrs[3 * l_i]])
                            goal_sh_r = math.radians(float(g_deg[3 * l_i]))
                            if abs(cur_sh_r - goal_sh_r) <= math.radians(3.0):
                                relock_unlocked[l_i] = True
                                relock_airborne[l_i] = False
                                sim.model.jnt_limited[sh_jids[l_i]] = orig_sh_limited[l_i]
                                sim.model.jnt_range[sh_jids[l_i]] = orig_sh_range[l_i]
                                continue
                            c_i_floor = any(
                                int(sim.model.geom_bodyid[sim.data.contact[c_idx].geom1]) == pb_i
                                or int(sim.model.geom_bodyid[sim.data.contact[c_idx].geom2]) == pb_i
                                for c_idx in range(int(sim.data.ncon))
                            )
                            if c_i_floor:
                                relock_floor_mm[l_i] = min(relock_floor_mm[l_i], z_i_mm)
                                if relock_airborne[l_i]:
                                    relock_airborne[l_i] = False
                                    sim.model.jnt_limited[sh_jids[l_i]] = 1
                                    if cur_sh_r < goal_sh_r:
                                        sim.model.jnt_range[sh_jids[l_i]] = [orig_sh_range[l_i][0], cur_sh_r]
                                    else:
                                        sim.model.jnt_range[sh_jids[l_i]] = [cur_sh_r, orig_sh_range[l_i][1]]
                            elif (z_i_mm - relock_floor_mm[l_i]) >= 4.5 and not relock_airborne[l_i]:
                                relock_airborne[l_i] = True
                                sim.model.jnt_limited[sh_jids[l_i]] = orig_sh_limited[l_i]
                                sim.model.jnt_range[sh_jids[l_i]] = orig_sh_range[l_i]

                    # Apply MG90S torque-speed envelope + position target by exact joint actuator ID
                    for c_i, j_name in enumerate(JOINTS):
                        act_id = act_ids[c_i]
                        dof = sim.model.jnt_dofadr[sim.model.joint(j_name).id]
                        v_r = sim.data.qvel[dof]
                        spd_lim = math.radians(cfg.motor_no_load_speed_deg_s)
                        lo = -cfg.torque_nm * max(0.0, min(1.0, 1.0 + v_r / spd_lim))
                        hi = cfg.torque_nm * max(0.0, min(1.0, 1.0 - v_r / spd_lim))
                        sim.model.actuator_forcerange[act_id, 0] = lo
                        sim.model.actuator_forcerange[act_id, 1] = hi
                        sim.data.ctrl[act_id] = float(ctrl_rad[c_i])
                    mujoco.mj_step(sim.model, sim.data)
                    t_sim += 0.002

                pg = projected_gravity_from_wxyz(sim.data.qpos[3:7])
                min_up_cos = min(min_up_cos, -pg[2])
                if s_i + 1 >= min_steps and max_steps > min_steps:
                    cur_q_chk = [float(sim.data.qpos[a] * 180.0 / math.pi) for a in joint_qpos_adrs]
                    if (
                        max(abs(cur_q_chk[i] - g_deg[i]) for i in range(12)) <= 5.5
                        and max(abs(float(sim.commanded_deg[i]) - cur_q_chk[i]) for i in range(12)) <= 6.5
                    ):
                        break

            end_q_deg = [float(sim.data.qpos[a] * 180.0 / math.pi) for a in joint_qpos_adrs]
            if seg["kind"] == "pose_goal":
                target_deg = seg["goal_deg"]
                hold_goal_deg, hold_goal_foot, hold_support = (
                    seg["goal_deg"],
                    seg["goal_foot_norm"],
                    seg["leg_support"],
                )
            elif seg["kind"] == "trajectory_goal":
                target_deg = seg["end_deg"]
                hold_goal_deg, hold_goal_foot, hold_support = (
                    seg["end_deg"],
                    seg["end_foot_norm"],
                    seg["end_support"],
                )
            elif seg["kind"] == "oscillate_goal":
                target_deg = seg["end_deg"]
                _, end_foot = manifold.project_angles_deg(target_deg)
                hold_goal_deg, hold_goal_foot, hold_support = target_deg, end_foot, seg["leg_support"]
            else:
                target_deg = hold_goal_deg
            mae = sum(abs(a - b) for a, b in zip(end_q_deg, target_deg)) / 12.0
            seg_errors_deg.append(round(mae, 2))
            if seg["kind"] == "hold" and len(seg_cmd_trace) >= 20:
                tail_cmd = np.stack(seg_cmd_trace[-25:], axis=0)
                tail_jnt = np.stack(seg_joint_trace[-25:], axis=0)
                hold_cmd_p2p_list.append(float(np.max(np.ptp(tail_cmd, axis=0))))
                hold_joint_p2p_list.append(float(np.max(np.ptp(tail_jnt, axis=0))))

        for l_i in range(4):
            sim.model.jnt_limited[int(sim.model.joint(f"{legs[l_i]}_shoulder").id)] = orig_sh_limited[l_i]
            sim.model.jnt_range[int(sim.model.joint(f"{legs[l_i]}_shoulder").id)] = orig_sh_range[l_i]
        sim.model.geom_friction[:] = orig_geom_friction
        end_w, end_x, end_y, end_z = (float(v) for v in sim.data.qpos[3:7])
        final_roll_deg = math.degrees(
            math.atan2(2.0 * (end_w * end_x + end_y * end_z), 1.0 - 2.0 * (end_x * end_x + end_y * end_y))
        )
        return {
            "scenario": name,
            "suspended": suspended,
            "upright_min_cos": round(min_up_cos, 3),
            "fell_over": (not suspended) and (min_up_cos < 0.45),
            "final_roll_deg": round(float(final_roll_deg), 2),
            "segment_end_mae_deg": seg_errors_deg,
            "mean_end_mae_deg": round(sum(seg_errors_deg) / max(1, len(seg_errors_deg)), 2),
            "hold_cmd_p2p_deg": round(max(hold_cmd_p2p_list), 2) if hold_cmd_p2p_list else None,
            "hold_joint_p2p_deg": round(max(hold_joint_p2p_list), 2) if hold_joint_p2p_list else None,
            "max_rl_lift_mm": round(float(max_rl_lift_mm), 2),
            "min_cmd_carrier_deg": round(float(min_cmd_carrier_deg), 2),
            "rl_shoulder_end_deg": round(float(end_q_deg[0]), 2),
            "shoulders_end_deg": [round(float(end_q_deg[3 * l_i]), 2) for l_i in range(4)],
            "carriers_end_deg": [round(float(end_q_deg[3 * l_i + 1]), 2) for l_i in range(4)],
            "mean_infer_ms": round(sum(infer_ms) / max(1, len(infer_ms)), 3),
        }

    try:
        folded_start = [-2.2, -44.61, -58.6, 2.1, -41.07, -55.2, -2.9, 16.8, -70.5, -0.7, 19.4, -96.7]
        results = [
            _run_scenario(
                "suspended_folded_faulted_multi_leg_choreo",
                folded_start,
                [
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": list(JOINTS),
                            "reference": "absolute",
                            "angles_deg": [*STAND_ANGLES_DEG[:9], 0.0, 44.0, 12.0],
                            "speed_pct": 80,
                        },
                    },
                    {"name": "stand", "arguments": {}},
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": ["front_left_carrier", "front_left_crank"],
                            "reference": "absolute",
                            "angles_deg": [44.0, 12.0],
                            "speed_pct": 80,
                        },
                    },
                    {
                        "name": "oscillate",
                        "arguments": {
                            "joints": ["front_left_shoulder"],
                            "reference": "absolute",
                            "center_deg": [0.0],
                            "amplitude_deg": [22.0],
                            "hz": 1.6,
                            "cycles": 2.0,
                            "speed_pct": 80,
                        },
                    },
                    {"name": "stand", "arguments": {}},
                ],
                suspended=True,
                faulted_joints={1, 4},
            ),
            _run_scenario(
                "grounded_3leg_high_wave_and_stand",
                list(STAND_ANGLES_DEG),
                [
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": list(JOINTS),
                            "reference": "absolute",
                            "angles_deg": [-4.0, -8.0, -64.0, 6.0, -6.0, -62.0, 6.0, -2.0, -62.0, 12.0, 56.0, 36.0],
                            "speed_pct": 75,
                        },
                    },
                    {
                        "name": "oscillate",
                        "arguments": {
                            "joints": ["front_right_shoulder"],
                            "reference": "absolute",
                            "center_deg": [0.0],
                            "amplitude_deg": [18.0],
                            "hz": 1.8,
                            "cycles": 2.0,
                            "speed_pct": 80,
                        },
                    },
                    {"name": "stand", "arguments": {}},
                ],
                suspended=False,
            ),
            _run_scenario(
                "grounded_seated_two_paw_mime",
                list(STAND_ANGLES_DEG),
                [
                    {
                        "name": "pose",
                        "arguments": {
                            "joints": list(JOINTS),
                            "reference": "absolute",
                            "angles_deg": [0.0, -21.8, -10.64, 0.0, -21.8, -10.64, 8.0, 48.0, 22.0, -8.0, 48.0, 22.0],
                            "speed_pct": 70,
                        },
                    },
                    {
                        "name": "oscillate",
                        "arguments": {
                            "joints": ["front_left_crank", "front_right_crank"],
                            "reference": "absolute",
                            "center_deg": [18.0, 18.0],
                            "amplitude_deg": [20.0, -20.0],
                            "hz": 1.8,
                            "cycles": 2.0,
                            "speed_pct": 80,
                        },
                    },
                    {"name": "stand", "arguments": {}},
                ],
                suspended=False,
            ),
            _run_scenario(
                "grounded_folded_rise_and_push_recovery",
                list(fc.REST_ANGLES),
                [
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.2}},
                ],
                suspended=False,
                push_at_s=1.0,
            ),
            _run_scenario(
                "wifi_180ms_delayed_stand_hold",
                [9.1, -25.4, -30.9, 0.8, -23.4, -17.4, 27.3, -25.6, -16.6, 2.3, 18.8, -6.9],
                [
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.4}},
                ],
                suspended=False,
                cmd_delay_ticks=3,
                obs_delay_ticks=5,
                servo_kp_scale=1.8,
                adc_vel_spikes=True,
            ),
            _run_scenario(
                "wifi_180ms_delayed_lift_right_front_leg",
                list(STAND_ANGLES_DEG),
                [
                    {
                        "name": "body",
                        "arguments": {
                            "translation_mm": [-4.0, 8.0, 0.0],
                            "rotation_deg": [-2.0, -2.0, 0.0],
                            "legs": ["front_right"],
                            "foot_offsets_mm": [[16.0, -12.0, 44.0]],
                            "speed_pct": 75,
                        },
                    },
                    {"name": "hold", "arguments": {"seconds": 1.2}},
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.0}},
                ],
                suspended=False,
                cmd_delay_ticks=3,
                obs_delay_ticks=5,
                servo_kp_scale=1.8,
                adc_vel_spikes=True,
            ),
            _run_scenario(
                "splayed_carpet_snag_microstep_recovery",
                [-40.91, -1.01, -59.84, -12.44, -0.71, -61.42, -12.37, -6.78, -60.25, -17.82, -1.15, -61.68],
                [
                    {
                        "name": "body",
                        "arguments": {
                            "translation_mm": [-6.0, 8.0, 0.0],
                            "rotation_deg": [0.0, 0.0, 0.0],
                            "legs": [],
                            "foot_offsets_mm": [],
                            "speed_pct": 75,
                        },
                    },
                    {
                        "name": "feet",
                        "arguments": {
                            "legs": ["front_right"],
                            "offsets_mm": [[22.0, -14.0, 42.0]],
                            "speed_pct": 70,
                        },
                    },
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.0}},
                ],
                suspended=False,
                cmd_delay_ticks=2,
                obs_delay_ticks=4,
                carpet_snag_k_n_m=360.0,
            ),
            _run_scenario(
                "four_leg_relocking_carpet_sprawl_recovery",
                [-50.30, 35.0, 32.38, -33.18, 37.97, 22.25, -37.98, 32.21, 19.19, -33.42, 27.44, 20.05],
                [
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.2}},
                ],
                suspended=False,
                cmd_delay_ticks=2,
                obs_delay_ticks=4,
                relocking_carpet_legs=(0, 1, 2, 3),
            ),
            _run_scenario(
                "live_0945_folded_crank_relocking_carpet_loaded_servo",
                [-53.4, 24.4, 22.9, -23.0, 29.7, 15.0, -32.7, 25.0, 15.3, -29.0, 19.6, 58.4],
                [
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.2}},
                ],
                suspended=False,
                cmd_delay_ticks=2,
                obs_delay_ticks=4,
                servo_kd_scale=1.8,
                relocking_carpet_legs=(0, 1, 2, 3),
            ),
            _run_scenario(
                "slippery_floor_splayed_boot_stand_recovery",
                [-28.0, 24.0, 18.0, -18.0, 28.0, 14.0, -24.0, 22.0, 16.0, -22.0, 18.0, 48.0],
                [
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.0}},
                ],
                suspended=False,
                cmd_delay_ticks=2,
                obs_delay_ticks=4,
                floor_friction=0.12,
            ),
            _run_scenario(
                "sub_threshold_small_carpet_splay_quiet_hold",
                [-4.8, -5.46, -62.08, -3.5, -5.46, -62.08, 4.2, -5.46, -62.08, -3.0, -5.46, -62.08],
                [
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.2}},
                ],
                suspended=False,
                cmd_delay_ticks=2,
                obs_delay_ticks=4,
                relocking_carpet_legs=(0, 1, 2, 3),
            ),
            _run_scenario(
                "overhead_stretch_return_crouched_rear_recovery",
                [-5.8, -22.5, -42.0, 0.7, -22.5, -44.0, 13.3, 118.0, 16.0, 9.0, 48.0, 32.0],
                [
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.2}},
                ],
                suspended=False,
                cmd_delay_ticks=2,
                obs_delay_ticks=4,
                servo_kd_scale=1.8,
                relocking_carpet_legs=(0, 1, 2, 3),
            ),
            _run_scenario(
                "live_1305_tilted_roll_13deg_level_stand_recovery",
                [-9.5, 6.4, -50.8, -2.5, -18.6, -59.5, -3.0, 9.7, -56.7, -8.8, -19.8, -67.6],
                [
                    {"name": "stand", "arguments": {}},
                    {"name": "hold", "arguments": {"seconds": 1.2}},
                ],
                suspended=False,
                cmd_delay_ticks=2,
                obs_delay_ticks=4,
                servo_kd_scale=1.8,
                relocking_carpet_legs=(0, 1, 2, 3),
            ),
        ]
        return {"policy": str(policy_path), "scenarios": results}
    finally:
        sim.close()


class ClosedLoopPolicyQualificationTests(unittest.TestCase):
    def test_active_policy_in_mujoco_if_present(self):
        import importlib.util

        policy = resolve_active_policy_path()
        if policy is None:
            self.skipTest("No active neural pose policy symlinked yet")
        # Always verify ONNX runtime load & deterministic inference in every venv (including live gateway venv)
        rt = NeuralPoseRuntime()
        loaded = rt.load()
        self.assertIsNotNone(loaded)
        actor, manifold = loaded
        act, feet_mm = actor.infer_feet_mm([0.0] * POSE_OBS_SIZE)
        self.assertEqual(len(act), 12)
        self.assertEqual(len(feet_mm), 12)
        self.assertTrue(all(isinstance(v, float) and math.isfinite(v) for v in feet_mm))
        from protocol.control_v1 import validate_control_message

        validate_control_message(
            {
                "t": "walk_target",
                "seq": 2,
                "walk": 1,
                "sample": 1,
                "geometry": manifold.geometry_id,
                "feet_mm": feet_mm,
            }
        )
        if importlib.util.find_spec("gymnasium") is None or importlib.util.find_spec("mujoco") is None:
            self.skipTest("MuJoCo physics qualification runs in microduck-training-env")
        report = run_mujoco_qualification(policy)
        for item in report["scenarios"]:
            self.assertFalse(item["fell_over"], f"Scenario {item['scenario']} tipped over: {item}")
            self.assertLess(item["mean_end_mae_deg"], 14.0, f"Scenario {item['scenario']} poor tracking: {item}")
            self.assertLess(item["mean_infer_ms"], 5.0)
            self.assertGreaterEqual(
                item["min_cmd_carrier_deg"],
                -28.5,
                f"Scenario {item['scenario']} drove carrier past calibrated -30.87 deg mechanical home: {item}",
            )
            if item["scenario"] in (
                "overhead_stretch_return_crouched_rear_recovery",
                "live_1305_tilted_roll_13deg_level_stand_recovery",
            ):
                self.assertLessEqual(
                    max(abs(v) for v in item["shoulders_end_deg"]),
                    5.0,
                    f"{item['scenario']} must settle all shoulders inside 5 deg: {item}",
                )
                self.assertLessEqual(
                    max(abs(v - STAND_ANGLES_DEG[1]) for v in item["carriers_end_deg"]),
                    6.0,
                    f"{item['scenario']} must level all carriers cleanly to Stand: {item}",
                )
                self.assertLessEqual(
                    abs(item["final_roll_deg"]),
                    4.5,
                    f"{item['scenario']} must stand level without locking into a roll tilt: {item}",
                )
            if item["scenario"] == "splayed_carpet_snag_microstep_recovery":
                self.assertGreaterEqual(
                    item["max_rl_lift_mm"],
                    6.0,
                    f"Splayed carpet-snag recovery must unload/lift rear_left foot >= 6 mm clear of carpet pile: {item}",
                )
                self.assertLessEqual(
                    abs(item["rl_shoulder_end_deg"]),
                    5.0,
                    f"Splayed carpet-snag recovery must unlock rear_left_shoulder from -36 deg inside 5 deg stand zone: {item}",
                )
            if item["scenario"] in (
                "four_leg_relocking_carpet_sprawl_recovery",
                "live_0945_folded_crank_relocking_carpet_loaded_servo",
                "slippery_floor_splayed_boot_stand_recovery",
            ):
                self.assertLessEqual(
                    max(abs(v) for v in item["shoulders_end_deg"]),
                    5.0,
                    f"{item['scenario']} must settle all stance shoulders inside firmware's <6.5 deg zero-heat zone: {item}",
                )
            if item["scenario"] == "sub_threshold_small_carpet_splay_quiet_hold":
                self.assertLess(
                    item["max_rl_lift_mm"],
                    4.0,
                    f"Sub-6.5 deg carpet splay must hold calm without lifting feet into drunk wobble: {item}",
                )
                self.assertLess(
                    item["hold_joint_p2p_deg"],
                    3.0,
                    f"Sub-6.5 deg carpet splay must hold rock-steady during hold: {item}",
                )
            if item.get("hold_cmd_p2p_deg") is not None and "wifi_180ms_delayed" in item["scenario"]:
                self.assertLess(
                    item["hold_cmd_p2p_deg"],
                    6.0,
                    f"Scenario {item['scenario']} oscillated commands under 180 ms Wi-Fi lag: {item}",
                )
                self.assertLess(
                    item["hold_joint_p2p_deg"],
                    6.0,
                    f"Scenario {item['scenario']} oscillated joints under 180 ms Wi-Fi lag: {item}",
                )


from types import SimpleNamespace


class _LiveStreamTestGateway(_MockGateway):
    """Extended mock gateway with live RAM body_sensor_observation, command/event publish, and pending commands."""

    def __init__(self):
        super().__init__()
        self._cmd_cbs = []
        self.conn.websocket = SimpleNamespace(closed=False)
        self.conn.mode = "normal"
        self.conn.neural_walk = None
        self.conn.audio_input = {}
        self.conn.last_calibration = {"joints": []}
        self.conn.capabilities = {"display": True}
        self.conn.model = "v2-12servo"
        self.conn.last_status = {"output_armed": True, "output_ready": True, "imu": {}}
        self.conn.features = {"walk_nominal_v1", "face_feedback_v1"}
        self.conn.pending = {}
        self._connections = {self.conn.robot_id: self.conn}
        # Initialize standing posture with usable 4th-wire feedback (unlike _MockGateway's folded fixture)
        for i, j in enumerate(JOINTS):
            self.obs["joints"][j] = {
                "home_deg": STAND_ANGLES_DEG[i],
                "model_deg": STAND_ANGLES_DEG[i],
                "filtered_model_deg": STAND_ANGLES_DEG[i],
                "commanded_model_deg": STAND_ANGLES_DEG[i],
                "velocity_deg_s": 0.0,
                "feedback_usable": True,
            }
        self.obs["feedback"]["stalled_joints"] = 0
        self.obs["feedback"]["commanded_mask"] = 4095
        self.obs["feedback"]["health"] = {
            "enabled": True,
            "calibrated_mask": 0xFFF,
            "unavailable_mask": 0,
            "clipped_mask": 0,
            "below_calibration_mask": 0,
            "above_calibration_mask": 0,
        }
        self.obs["imu"]["received_monotonic_s"] = self._t
        self.obs["received_monotonic_s"] = self._t
        self.conn.last_status["imu"] = self.obs["imu"]

    def body_sensor_observation(self, robot_id: str) -> dict:
        obs = super().body_sensor_observation(robot_id)
        obs["imu"]["received_monotonic_s"] = self._t
        obs["received_monotonic_s"] = self._t
        return obs

    def subscribe_commands(self, cb):
        self._cmd_cbs.append(cb)

    def unsubscribe_commands(self, cb):
        if cb in self._cmd_cbs:
            self._cmd_cbs.remove(cb)

    async def publish_command(self, cmd: dict):
        for cb in list(self._cmd_cbs):
            res = cb(cmd)
            if asyncio.iscoroutine(res):
                await res

    async def publish_event(self, ev: dict):
        for cb in list(self._event_cbs):
            res = cb(ev)
            if asyncio.iscoroutine(res):
                await res

    async def queue_intent(self, name: str, payload: dict, *, robot_id: str, **kwargs) -> int:
        seq = await super().queue_intent(name, payload, robot_id=robot_id, **kwargs)
        cmd = {"t": "intent", "name": name, "robot_id": robot_id, "seq": seq, **payload}
        fut = asyncio.get_running_loop().create_future()
        ack = asyncio.get_running_loop().create_future()
        ack.set_result({"t": "ack", "seq": seq})
        self.conn.pending[seq] = SimpleNamespace(command=cmd, future=fut, acknowledgement=ack)
        if name == "walk":
            self.conn.body_command_sequence = seq
        await self.publish_command(cmd)
        return seq

    async def estop(self, *, robot_id: str, detach: bool = False, **kwargs) -> int:
        seq = await super().estop(robot_id=robot_id, detach=detach, **kwargs)
        cmd = {"t": "stop", "robot_id": robot_id, "seq": seq, **({"detach": True} if detach else {})}
        if self.conn.body_command_sequence is not None:
            self.conn.pending.pop(self.conn.body_command_sequence, None)
            self.conn.body_command_sequence = None
        await self.publish_command(cmd)
        return seq


class NeuralPoseManifoldAndIntentTests(unittest.IsolatedAsyncioTestCase):
    def test_calibrated_carrier_floor_prevents_over_retraction_past_home_cd(self):
        manifold = PoseManifold()
        stand_q = torch.tensor(STAND_ANGLES_DEG, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0)
        pts_stand, _ = manifold.body.forward(stand_q)
        act = ((pts_stand - manifold.body.origin.unsqueeze(0)) / manifold.body.scale).reshape(1, 12)
        for leg in range(4):
            act[0, leg * 3 + 2] = 0.85  # extreme upward lift request
        q_rad = manifold.continuous_decode_rad(act)
        q_deg = (q_rad[0] * (180.0 / math.pi)).tolist()
        for ca_idx in (1, 4, 7, 10):
            self.assertGreaterEqual(q_deg[ca_idx], -27.95, f"Carrier {ca_idx} crossed calibrated floor: {q_deg}")

    def test_mechanical_shoulder_limits_clamp_rear_and_front_shoulders(self):
        manifold = PoseManifold()
        # Extreme inward (+45 deg) and outward (-55 deg) requests must clamp inside chassis stops.
        inward_deg, _ = manifold.project_angles_deg([45.0, -5.46, -62.08] * 4)
        outward_deg, _ = manifold.project_angles_deg([-55.0, -5.46, -62.08] * 4)
        self.assertLessEqual(inward_deg[0], 10.1)
        self.assertLessEqual(inward_deg[3], 10.1)
        self.assertLessEqual(inward_deg[6], 20.1)
        self.assertLessEqual(inward_deg[9], 20.1)
        self.assertGreaterEqual(outward_deg[0], -28.1)
        self.assertGreaterEqual(outward_deg[3], -28.1)
        self.assertGreaterEqual(outward_deg[6], -30.1)
        self.assertGreaterEqual(outward_deg[9], -30.1)

    def test_parameterized_intent_compiles_under_2ms_for_stand_and_sit_and_preserves_seated_stance(self):
        import time
        from experiments.freestyle.neural_pose.goals import (
            CROUCH_ANGLES_DEG,
            LAY_DOWN_ANGLES_DEG,
            SIT_ANGLES_DEG,
            classify_posture_stance,
            compile_parameterized_intent,
        )

        manifold = PoseManifold()
        # Warm NumPy fast body once
        compile_parameterized_intent({"preset": "orient", "yaw_deg": 0.0}, {"joints": {}}, manifold)

        self.assertEqual(classify_posture_stance(STAND_ANGLES_DEG), "stand")
        self.assertEqual(classify_posture_stance(SIT_ANGLES_DEG), "sit")
        self.assertEqual(classify_posture_stance(CROUCH_ANGLES_DEG), "crouch")
        self.assertEqual(classify_posture_stance(LAY_DOWN_ANGLES_DEG), "prone")

        stand_obs = {
            "joints": {
                j: {"filtered_model_deg": STAND_ANGLES_DEG[i], "feedback_usable": True}
                for i, j in enumerate(JOINTS)
            }
        }
        sit_obs = {
            "joints": {
                j: {"filtered_model_deg": SIT_ANGLES_DEG[i], "feedback_usable": True}
                for i, j in enumerate(JOINTS)
            }
        }

        # 1. Standing torso orientation toward speaker on right (yaw=-15, pitch=+7 up, roll=+5) in <2 ms
        t0 = time.perf_counter()
        stand_res = compile_parameterized_intent(
            {"preset": "orient", "yaw_deg": -15.0, "pitch_deg": 7.0, "roll_deg": 5.0},
            stand_obs,
            manifold,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 2.0, f"Expected <2 ms compile, got {elapsed_ms:.3f} ms")
        self.assertEqual(stand_res["stance"], "stand")
        self.assertEqual(stand_res["target_stance"], "stand")
        pose_ops = [op for op in stand_res["program"] if op["name"] == "pose"]
        self.assertEqual(len(pose_ops), 1)
        oriented_stand = pose_ops[0]["arguments"]["angles_deg"]
        # Positive pitch (+7 up) raises front torso relative to rear torso (front z drops more negative in body frame)
        q_stand = torch.tensor(STAND_ANGLES_DEG, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0)
        q_orient = torch.tensor(oriented_stand, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0)
        pts_stand, _ = manifold.body.forward(q_stand)
        pts_orient, _ = manifold.body.forward(q_orient)
        front_z_stand = float(pts_stand[0, 2:, 2].mean())
        rear_z_stand = float(pts_stand[0, :2, 2].mean())
        front_z_orient = float(pts_orient[0, 2:, 2].mean())
        rear_z_orient = float(pts_orient[0, :2, 2].mean())
        self.assertLess(
            front_z_orient - rear_z_orient,
            front_z_stand - rear_z_stand - 4.0,
            "Positive pitch_deg (+up) must extend front legs / lower rear body to pitch nose upward",
        )
        # Re-classifying the oriented standing posture must still recognize it as `stand`
        self.assertEqual(classify_posture_stance(oriented_stand), "stand")

        # 2. Seated orient, head_tilt, nod, and wave MUST stay in `sit` and NEVER stand up (<2 ms each)
        for intent in (
            {"preset": "orient", "yaw_deg": -12.0, "pitch_deg": 5.0},
            {"preset": "head_tilt", "side": "right", "yaw_deg": -10.0},
            {"preset": "nod", "cycles": 2, "yaw_deg": 8.0},
            {"preset": "wave", "side": "right", "cycles": 2},
            {"preset": "bow"},
            {"preset": "shrug"},
        ):
            t0 = time.perf_counter()
            sit_res = compile_parameterized_intent(intent, sit_obs, manifold)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(dt_ms, 2.0, f"Seated {intent['preset']} took {dt_ms:.3f} ms (>2 ms)")
            self.assertEqual(sit_res["stance"], "sit")
            self.assertEqual(sit_res["target_stance"], "sit")
            self.assertFalse(any(op["name"] == "stand" for op in sit_res["program"]))
            terminal_poses = [
                op["arguments"]["angles_deg"]
                for op in sit_res["program"]
                if op["name"] == "pose" and len(op["arguments"]["joints"]) == 12
            ]
            self.assertTrue(terminal_poses, f"Expected full-body seated terminal pose for {intent}")
            self.assertEqual(
                classify_posture_stance(terminal_poses[-1]),
                "sit",
                f"Seated {intent['preset']} forced an unrequested stand-up: {terminal_poses[-1]}",
            )

    async def test_bridge_executes_parameterized_intent_with_ram_sensor_zero_http_rpcs_and_holds_calm_pose(self):
        from experiments.freestyle.neural_pose.goals import SIT_ANGLES_DEG, classify_posture_stance

        gw = _LiveStreamTestGateway()
        # Start seated with synced feedback epoch so zero HTTP servo-feedback RPCs are needed
        for i, j in enumerate(JOINTS):
            gw.obs["joints"][j]["filtered_model_deg"] = SIT_ANGLES_DEG[i]
            gw.obs["joints"][j]["model_deg"] = SIT_ANGLES_DEG[i]
            gw.obs["joints"][j]["commanded_model_deg"] = SIT_ANGLES_DEG[i]
        gw.obs["received_monotonic_s"] = gw.clock()

        http_calls: list[tuple[str, str]] = []

        class _SpyTransport:
            async def request(self, robot, endpoint, payload):
                http_calls.append((robot, endpoint))
                return {"enabled": True, "stand_enabled": False, "jam_enabled": True, "tolerance_us": 200, "joints": []}

            async def close(self):
                pass

        gen_calls: list[dict] = []

        async def fake_generate(_endpoint, req, **_kw):
            gen_calls.append(req)
            return {"program": [{"name": "stand", "arguments": {}}]}

        runtime = NeuralPoseRuntime() if resolve_active_policy_path() is not None else _DummyRuntime()
        manifold = runtime.load()[1]
        bridge = Bridge(gw, _SpyTransport(), generate=fake_generate, neural_pose_runtime=runtime)
        bridge.synced_feedback_epochs[gw.conn.robot_id] = 1
        try:
            # 1. Parameterized seated orientation + tilt executes via 50 Hz NeuralPose with 0 LLM calls and 0 HTTP RPCs
            sub = await bridge.submit(
                gw.conn.robot_id,
                "",
                True,
                intent={"preset": "orient", "yaw_deg": -12.0, "pitch_deg": 4.0, "roll_deg": 5.0},
            )
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed", res.get("error"))
            self.assertEqual(gen_calls, [], "Parameterized intent must bypass :8794/generate 0.8B LLM")
            self.assertEqual(http_calls, [], "Fresh RAM body_sensor_observation must bypass HTTP servo-feedback RPCs")

            # Verify last streamed walk_target holds the seated oriented posture (not snapped back to neutral Stand!)
            targets = [c for c in gw.conn.sent if c.get("t") == "walk_target"]
            self.assertGreaterEqual(len(targets), 2)
            last_norm = (
                torch.tensor(targets[-1]["feet_mm"], dtype=torch.float64).reshape(1, 12)
                / manifold.body.scale.repeat(4)
            )
            final_cmd_deg = (manifold.continuous_decode_rad(last_norm)[0] * 180.0 / math.pi).tolist()
            self.assertEqual(classify_posture_stance(final_cmd_deg), "sit")
            stops = [c for c in gw.conn.sent if c.get("t") == "stop"]
            self.assertEqual(len(stops), 1)
            self.assertFalse(stops[0].get("detach", False))

            # 2. Free-form choreography description with no structured intent still routes to :8794/generate
            sub_free = await bridge.submit(gw.conn.robot_id, "perform an improvised moonwalk flourish", True)
            res_free = await bridge.result(sub_free["job_id"])
            self.assertEqual(res_free["state"], "completed", res_free.get("error"))
            self.assertEqual(len(gen_calls), 1)
            self.assertEqual(gen_calls[0]["request"], "perform an improvised moonwalk flourish")
        finally:
            await bridge.close()

    def test_environment_translation_accepts_structured_request_motion_intent_and_rejects_malformed_fields(self):
        from gateway.environment_adapter.translation import translate_environment_action

        # Structured intent without description synthesizes deterministic summary
        act = translate_environment_action(
            {"type": "requestMotion", "preset": "nod", "yaw_deg": -14.0, "cycles": 2},
            model="v2-12servo",
        )
        self.assertIsNotNone(act)
        self.assertEqual(act.kind, "request_motion")
        self.assertEqual(act.params["intent"], {"preset": "nod", "yaw_deg": -14.0, "cycles": 2})
        self.assertIn("nod", str(act.params["description"]))

        # Free-form description without structured intent keeps intent absent
        free = translate_environment_action(
            {"type": "requestMotion", "description": "do a playful spin"},
            model="v2-12servo",
        )
        self.assertIsNotNone(free)
        self.assertNotIn("intent", free.params)

        # Invalid preset or boolean masquerading as float is rejected cleanly
        self.assertIsNone(translate_environment_action({"type": "requestMotion", "preset": "backflip"}))
        self.assertIsNone(translate_environment_action({"type": "requestMotion", "yaw_deg": True}))
        self.assertIsNone(translate_environment_action({"type": "requestMotion"}))

    async def test_virtual_simulation_body_executes_freestyle_motion_without_http_maintenance(self):
        from experiments.freestyle.compact_wire import ProgramEncoding, model_query
        from experiments.freestyle.motion_space import TOOLS

        gw = _LiveStreamTestGateway()
        orig_snapshot = gw.status_snapshot

        async def virtual_snapshot():
            snap = await orig_snapshot()
            robot_entry = snap["robots"][gw.conn.robot_id]
            robot_entry["virtual"] = True
            robot_entry["features"] = ["walk_nominal_v1", "motion_targets_v1", "servo_feedback_v1", "face_feedback_v1", "room_chat_v1"]
            robot_entry["calibration"] = {
                **(robot_entry.get("calibration") or {}),
                "pulse_min_us": 500,
                "pulse_max_us": 2800,
            }
            robot_entry["status"] = {
                "imu": dict(gw.obs["imu"]),
                "balance": {"joint_feedback": {"tolerance_us": 200.0}},
            }
            gw.obs["feedback"]["health"] = {
                "enabled": True,
                "calibrated_mask": 0xFFF,
                "unavailable_mask": 0,
                "clipped_mask": 0,
                "below_calibration_mask": 0,
                "above_calibration_mask": 0,
            }
            for j in JOINTS:
                gw.obs["joints"][j]["feedback_usable"] = True
                gw.obs["joints"][j]["feedback_faults"] = []
                gw.obs["joints"][j]["filtered_model_deg"] = gw.obs["joints"][j]["commanded_model_deg"]
            return snap

        gw.status_snapshot = virtual_snapshot

        class _ForbidHttpTransport:
            async def request(self, robot, endpoint, payload):
                raise RuntimeError("Virtual simulation bodies do not expose ESP32 Wi-Fi HTTP maintenance")

            async def close(self):
                pass

        async def fake_generate(_endpoint, req):
            encoded = model_query(req, ProgramEncoding(TOOLS))
            obs_enc = encoded["observation"]
            self.assertEqual(obs_enc["joints"]["feedback_usable"], [True] * 12)
            self.assertEqual(obs_enc["joints"]["calibrated"], [True] * 12)
            self.assertEqual(obs_enc["joints"]["within_arrival_tolerance"], [True] * 12)
            self.assertEqual(len(obs_enc["joints"]["feedback_range_deg"]), 12)
            self.assertEqual(obs_enc["shaft_tracking"]["unknown_arrival_tolerance"], [])
            self.assertEqual(len(obs_enc["shaft_tracking"]["within_arrival_tolerance"]), 12)
            self.assertNotIn("room_chat_v1", obs_enc["features"])
            self.assertEqual(obs_enc["feedback"]["waiting_joints"], 0)
            self.assertEqual(obs_enc["feedback"]["no_progress_ms"], 3000)
            return {
                "program": [
                    {
                        "name": "feet",
                        "arguments": {"legs": ["front_right"], "offsets_mm": [[0.0, 0.0, 28.0]], "speed_pct": 80},
                    },
                    {"name": "stand", "arguments": {}},
                ]
            }

        bridge = Bridge(gw, _ForbidHttpTransport(), generate=fake_generate, neural_pose_runtime=_DummyRuntime())
        try:
            sub = await bridge.submit(gw.conn.robot_id, "Lift right foot then stand.", True)
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed", res.get("error"))
            self.assertTrue(any(c.get("t") == "walk_target" for c in gw.conn.sent))
        finally:
            await bridge.close()

    def test_freestyle_dsl_v1_compiles_under_2ms_with_dx_coupled_rom_c1_via_splines_and_skim_support(self):
        import time
        from experiments.freestyle.neural_pose.goals import (
            CROUCH_ANGLES_DEG,
            SIT_ANGLES_DEG,
            STAND_ANGLES_DEG,
            classify_posture_stance,
            compile_freestyle_dsl,
            compile_goal_segments,
            compile_parameterized_intent,
        )

        manifold = PoseManifold()
        # Warm cache once
        compile_freestyle_dsl("face stand\nlean yaw=0", {"joints": {}}, manifold)

        def _obs(angles):
            return {
                "joints": {
                    j: {"filtered_model_deg": float(angles[i]), "feedback_usable": True}
                    for i, j in enumerate(JOINTS)
                }
            }

        stand_obs = _obs(STAND_ANGLES_DEG)
        sit_obs = _obs(SIT_ANGLES_DEG)
        crouch_obs = _obs(CROUCH_ANGLES_DEG)

        # 1. dx-coupled carrier-floor avoidance unlocks deep -32 mm dz crouch cleanly above -27.87 deg floor
        deep_intent = compile_parameterized_intent(
            {"preset": "orient", "dz_mm": -32.0, "stance_width_deg": 10.0},
            stand_obs,
            manifold,
        )
        deep_deg = [op for op in deep_intent["program"] if op["name"] == "pose"][0]["arguments"]["angles_deg"]
        for c_idx in (1, 4, 7, 10):
            self.assertGreaterEqual(deep_deg[c_idx], -27.9, f"Carrier {c_idx} violated floor: {deep_deg}")
        q_stand = torch.tensor(STAND_ANGLES_DEG, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0)
        q_deep = torch.tensor(deep_deg, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0)
        pts_stand, _ = manifold.body.forward(q_stand)
        pts_deep, _ = manifold.body.forward(q_deep)
        dz_achieved = float(pts_deep[0, :, 2].mean() - pts_stand[0, :, 2].mean())
        self.assertGreater(dz_achieved, 24.0, f"Expected >24 mm vertical crouch with dx coupling, got {dz_achieved:.2f} mm")

        # 2. "making biscuits and tea" compiles in <2 ms in BOTH stand and sit, preserving starting stance
        biscuits_dsl = (
            "face happy; knead amp=18 n=3 hz=1.6 spd=70; "
            "face curious; stir fr x=26 y=-8 z=34 r=10 n=3 hz=1.5 spd=70; "
            "paw fr x=18 y=4 z=46 pitch=8 dz=3 spd=65; hold 0.3; face love; lean pitch=0 dz=0 spd=68"
        )
        for st_name, st_obs in (("stand", stand_obs), ("sit", sit_obs)):
            t0 = time.perf_counter()
            compiled = compile_freestyle_dsl(biscuits_dsl, st_obs, manifold)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(dt_ms, 2.0, f"DSL compile in {st_name} took {dt_ms:.3f} ms")
            self.assertEqual(compiled["stance"], st_name)
            self.assertEqual(compiled["target_stance"], st_name)
            segs = compile_goal_segments(compiled["program"], st_obs, manifold)
            traj_segs = [s for s in segs if s["kind"] == "trajectory_goal"]
            self.assertGreaterEqual(len(traj_segs), 2)
            # Knead segment alternates FL and FR support (never dropping all 4 legs unsupported)
            knead_sup = traj_segs[0]["frames_support"]
            self.assertTrue(np.any(knead_sup[:, 2] < 0.5), "FL must lift during knead")
            self.assertTrue(np.any(knead_sup[:, 3] < 0.5), "FR must lift during knead")
            self.assertTrue(np.all(np.sum(knead_sup, axis=1) >= 3.0), "Knead must maintain >=3-leg support")
            self.assertEqual(classify_posture_stance(segs[-1]["goal_deg"]), st_name)

        # 3. "stalk like a cat" C1 `via` spline coalesces consecutive `via` beats with non-zero midpoint velocity
        # and marks low skimming paw (z=6 mm < 10 mm) as `leg_support = 0.0`
        stalk_dsl = (
            "face curious\n"
            "crouch dz=-6 wid=8 spd=60 via\n"
            "lean dx=-8 dy=-9 dz=-8 pitch=-4 wid=8 spd=55 via\n"
            "paw fl x=30 z=6 pitch=-4 dz=-8 spd=55 via\n"
            "lean dx=10 dz=-8 pitch=-3 wid=8 spd=58"
        )
        t0 = time.perf_counter()
        stalk_res = compile_freestyle_dsl(stalk_dsl, crouch_obs, manifold)
        self.assertLess((time.perf_counter() - t0) * 1000.0, 2.0)
        self.assertEqual(stalk_res["target_stance"], "crouch")
        stalk_segs = compile_goal_segments(stalk_res["program"], crouch_obs, manifold)
        motion_segs = [s for s in stalk_segs if s["kind"] != "face"]
        self.assertEqual(len(motion_segs), 1, "All 4 `via`-linked prowl beats must coalesce into 1 C1 spline")
        prowl_traj = motion_segs[0]
        self.assertEqual(prowl_traj["kind"], "trajectory_goal")
        # Low z=6 mm paw beat must still carry support=0.0 on FL (index 2) during its sub-interval!
        self.assertTrue(np.any(prowl_traj["frames_support"][:, 2] < 0.5))
        # Verify C1 continuity (no >12 deg/frame step jumps across 50 Hz frames)
        frame_diffs = np.amax(np.abs(np.diff(prowl_traj["frames_deg"], axis=0)), axis=1)
        self.assertLess(float(np.amax(frame_diffs)), 12.0)

        # 4. Syntax validation rejects unknown commands, unknown args, and invalid face names,
        #    while accepting `fl+fr` / `knead ... z=<mm>` shorthand from Stage-4 direct DSL passthrough
        shorthand_res = compile_freestyle_dsl(
            "face happy; knead fl+fr z=26 n=3 hz=1.8; hold 0.4", stand_obs, manifold
        )
        self.assertEqual(shorthand_res["dsl"], "face happy\nknead amp=26 n=3 hz=1.8\nhold 0.4")
        for bad_dsl in ("fly up=10", "lean turbo=99", "face not_a_real_face", "paw center z=20"):
            with self.assertRaises(ValueError):
                compile_freestyle_dsl(bad_dsl, stand_obs, manifold)

    async def test_bridge_executes_dsl_fast_path_with_zero_http_rpcs_and_zero_llm_calls(self):
        gw = _LiveStreamTestGateway()
        gw.obs["received_monotonic_s"] = gw.clock()
        http_calls = []
        gen_calls = []

        class _SpyTransport:
            async def request(self, robot, endpoint, payload):
                http_calls.append((robot, endpoint))
                return {"enabled": True, "joints": []}

            async def close(self):
                pass

        async def fake_generate(_endpoint, req, **_kw):
            gen_calls.append(req)
            return {"program": [{"name": "stand", "arguments": {}}]}

        bridge = Bridge(gw, _SpyTransport(), generate=fake_generate, neural_pose_runtime=_DummyRuntime())
        try:
            sub = await bridge.submit(
                gw.conn.robot_id,
                "stalk like a cat",
                True,
                dsl="face curious; crouch dz=-6 wid=6 spd=70 via; lean dx=10 dz=-6 wid=6 spd=70",
            )
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed", res.get("error"))
            self.assertEqual(gen_calls, [], "Direct DSL submission must not call the LLM generator")
            self.assertEqual(http_calls, [], "Fresh RAM telemetry must avoid HTTP servo-feedback RPCs")
            self.assertTrue(any(c.get("t") == "walk_target" for c in gw.conn.sent))
        finally:
            await bridge.close()

    def test_c1_hermite_pose_program_encoder_passes_control_v1_and_reconstructs_within_0p15_deg(self):
        from protocol.control_v1 import validate_control_message
        from experiments.freestyle.neural_pose.executor import (
            encode_pose_program_chunks,
            reconstruct_wire_spline_deg,
        )
        from experiments.freestyle.neural_pose.goals import (
            SIT_ANGLES_DEG,
            STAND_ANGLES_DEG,
            compile_freestyle_dsl,
            compile_goal_segments,
        )

        manifold = PoseManifold()
        stand_obs = {
            "joints": {
                j: {"filtered_model_deg": float(STAND_ANGLES_DEG[i]), "feedback_usable": True}
                for i, j in enumerate(JOINTS)
            }
        }
        dsl = (
            "face happy\n"
            "crouch dz=-8 wid=6 spd=65 via\n"
            "lean dx=10 dy=-8 dz=-8 pitch=-4 wid=6 spd=65\n"
            "knead amp=16 n=2 hz=1.6 spd=70\n"
            "hold 0.35\n"
            "stance stand spd=70"
        )
        compiled = compile_freestyle_dsl(dsl, stand_obs, manifold)
        program = list(compiled["program"]) + [
            {
                "name": "oscillate",
                "arguments": {
                    "joints": ["front_right_shoulder"],
                    "reference": "absolute",
                    "center_deg": [0.0],
                    "amplitude_deg": [18.0],
                    "hz": 1.8,
                    "cycles": 2.0,
                    "speed_pct": 75,
                },
            }
        ]
        segs = [s for s in compile_goal_segments(program, stand_obs, manifold) if s["kind"] != "face"]
        chunks = encode_pose_program_chunks(segs, stand_ref_deg=STAND_ANGLES_DEG)
        self.assertGreaterEqual(len(chunks), 1)

        seq_num = 1
        for chunk in chunks:
            msg = {"t": "pose_program", "seq": seq_num, "segments": [ws for ws, _ in chunk]}
            seq_num += 1
            validate_control_message(msg)
            for ws, src in chunk:
                if ws["k"] == "spline" and len(chunks) == 1:
                    frames = np.asarray(src["frames_deg"], dtype=np.float64)
                    t_ms = np.linspace(0.0, float(ws["dur_ms"]), len(frames), dtype=np.float64)
                    recon = reconstruct_wire_spline_deg(ws, t_ms)
                    max_err = float(np.amax(np.abs(recon - frames)))
                    is_via_spline = "actions" in src
                    tol = 0.15 if is_via_spline else 3.5
                    self.assertLessEqual(
                        max_err,
                        tol,
                        f"Spline Hermite reconstruction exceeded {tol} deg: {max_err:.4f} deg",
                    )

    async def test_bridge_dispatches_single_frame_pose_program_on_neural_pose_v1_without_loading_onnx(self):
        from protocol.control_v1 import validate_control_message

        gw = _MockGateway()
        gw.conn.features = frozenset({"neural_pose_v1", "walk_nominal_v1", "servo_feedback_v1", "face_feedback_v1"})
        gw.obs["features"] = list(gw.conn.features)
        orig_snap = gw.status_snapshot

        async def snap_np_v1():
            res = await orig_snap()
            res["robots"][gw.conn.robot_id]["features"] = list(gw.conn.features)
            return res

        gw.status_snapshot = snap_np_v1
        orig_send = gw.conn.send_command

        async def sim_send(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if command.get("t") == "pose_program":
                validate_control_message({"seq": seq, **command})
                pending = gw.conn.pending.get(seq)
                if pending is not None and not pending.future.done():
                    pending.future.set_result({"t": "done", "seq": seq})
            return seq

        gw.conn.send_command = sim_send

        class _NoOnnxRuntime:
            """Simulates Q6A Body Control with zero ONNX Runtime / policy.onnx installed."""

            def __init__(self):
                self.load_called = False
                self._m = PoseManifold(device="cpu")

            def manifold(self):
                return self._m

            def load(self):
                self.load_called = True
                return None

        runtime = _NoOnnxRuntime()
        bridge = Bridge(gw, _MockTransport(), generate=lambda *a, **k: {"program": []}, neural_pose_runtime=runtime)
        try:
            self.assertTrue(bridge.status()["neural_pose_active"])
            sub = await bridge.submit(
                gw.conn.robot_id,
                "knead and wave",
                True,
                dsl="face happy; knead amp=16 n=2 hz=1.6 spd=70; paw fr x=22 y=-6 z=34 spd=70; hold 0.3; stance stand",
            )
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed", res.get("error"))
            self.assertFalse(runtime.load_called, "neural_pose_v1 must not load ONNX Runtime on Body Control")
            pose_programs = [c for c in gw.conn.sent if c.get("t") == "pose_program"]
            walk_targets = [c for c in gw.conn.sent if c.get("t") == "walk_target"]
            faces = [c for c in gw.conn.sent if c.get("t") == "intent" and c.get("name") == "face"]
            self.assertEqual(len(pose_programs), 1, "Entire DSL choreography must dispatch in 1 pose_program packet")
            self.assertEqual(walk_targets, [], "neural_pose_v1 must send zero 50 Hz walk_target frames over Wi-Fi")
            self.assertEqual(len(faces), 2, "Scoped face expression must be submitted and released")
        finally:
            await bridge.close()

    def test_virtual_body_native_c_executes_neural_pose_v1_pose_program_closed_loop(self):
        from gateway.neural_gait.environment import EnvironmentConfig
        from gateway.neural_gait.native import BodyModel, VirtualBody
        from experiments.freestyle.neural_pose.executor import encode_pose_program_chunks
        from experiments.freestyle.neural_pose.goals import (
            SIT_ANGLES_DEG,
            STAND_ANGLES_DEG,
            compile_freestyle_dsl,
            compile_goal_segments,
        )

        manifold = PoseManifold(device="cpu")
        cfg = EnvironmentConfig(**vars(manifold.env_config))
        robot_cfg = copy.deepcopy(cfg.robot)
        robot_cfg["feedback"]["stand_enabled"] = False
        body_model = BodyModel(robot_cfg)
        stand_proj, _ = manifold.project_angles_deg(STAND_ANGLES_DEG)
        sit_proj, _ = manifold.project_angles_deg(SIT_ANGLES_DEG)

        vbody = VirtualBody(
            body_model,
            stand_proj,
            joint_speed_deg_s=545.45,
            balance=False,
            heading_feedback=False,
            now_us=1_000_000,
        )
        try:
            now_us = 1_000_000
            hello = vbody.hello("ainekio-v2-sim", "REDACTED-TOKEN", now_us)
            self.assertIn("neural_pose_v1", hello["features"])

            vbody.reset(now_us=now_us, connection=1)
            vbody.receive(
                {"t": "welcome", "ver": 1, "epoch": 1, "profile": "home", "command_deadline_v1": True},
                1,
                now_us,
            )
            # Feed initial IMU + 4th-wire scan so feedback is usable
            body_model.imu_sample(float(now_us), [0.0, 0.0, 9.81], [0.0, 0.0, 0.0])
            body_model.feedback_sample(
                np.clip(body_model.raw_samples(stand_proj), 0.0, 4095.0),
                np.asarray(stand_proj, dtype=np.float64),
                body_model.sample_times(now_us / 1e6),
            )

            obs = {
                "joints": {
                    j: {"filtered_model_deg": float(stand_proj[i]), "feedback_usable": True}
                    for i, j in enumerate(JOINTS)
                }
            }
            compiled = compile_freestyle_dsl("stance sit spd=80; stance stand spd=80", obs, manifold)
            segs = [s for s in compile_goal_segments(compiled["program"], obs, manifold) if s["kind"] != "face"]
            chunks = encode_pose_program_chunks(segs, stand_ref_deg=stand_proj)
            self.assertEqual(len(chunks), 1)

            cmd = {
                "t": "pose_program",
                "seq": 7,
                "epoch": 1,
                "deadline_ms": (now_us // 1000) + 5000,
                "segments": [ws for ws, _ in chunks[0]],
            }
            replies = vbody.receive(cmd, 1, now_us)
            self.assertTrue(any(r.get("t") == "ack" and r.get("seq") == 7 for r in replies), replies)

            phys = np.array(stand_proj, dtype=np.float64)
            saw_sit = False
            saw_done = False
            for _ in range(320):
                now_us += 20_000
                body_model.imu_sample(float(now_us), [0.0, 0.0, 9.81], [0.0, 0.0, 0.0])
                step_out = vbody.tick(now_us)
                self.assertTrue(step_out["armed"])
                cmd_deg = step_out["logical_angles"]
                # Simple first-order servo tracking at up to 9 deg / 20ms tick
                phys = phys + np.clip(cmd_deg - phys, -9.0, 9.0)
                body_model.feedback_sample(
                    np.clip(body_model.raw_samples(phys), 0.0, 4095.0),
                    np.asarray(cmd_deg, dtype=np.float64),
                    body_model.sample_times(now_us / 1e6),
                )
                rear_crank_mean = 0.5 * (phys[2] + phys[5])
                if rear_crank_mean > -24.0:
                    saw_sit = True
                for ev in step_out["messages"]:
                    if ev.get("t") == "done" and ev.get("seq") == 7:
                        saw_done = True
                if saw_done:
                    break

            self.assertTrue(saw_sit, f"VirtualBody C NeuralPose v10 must transition through sit; final={phys.tolist()}")
            self.assertTrue(saw_done, "VirtualBody C NeuralPose v10 must emit terminal done receipt")
            max_stand_err = float(np.amax(np.abs(phys - np.asarray(stand_proj))))
            self.assertLessEqual(max_stand_err, 5.5, f"Final settled stand error {max_stand_err:.2f} deg > 5.5 deg")
        finally:
            vbody.close()
            body_model.close()

    def test_step1_expanded_workspace_shrug_step_slow_spd_amp_prone_and_high_z_paw_under_2ms(self):
        import time
        from experiments.freestyle.neural_pose.goals import (
            CROUCH_ANGLES_DEG,
            LAY_DOWN_ANGLES_DEG,
            REST_ANGLES_DEG,
            SIT_ANGLES_DEG,
            STAND_ANGLES_DEG,
            _fast_numpy_body,
            classify_posture_stance,
            compile_freestyle_dsl,
            compile_goal_segments,
        )

        manifold = PoseManifold(device="cpu")
        fb = _fast_numpy_body(manifold.body)

        def _obs(angles):
            return {
                "joints": {
                    j: {"filtered_model_deg": float(angles[i]), "feedback_usable": True}
                    for i, j in enumerate(JOINTS)
                }
            }

        stand_obs = _obs(STAND_ANGLES_DEG)
        sit_obs = _obs(SIT_ANGLES_DEG)
        crouch_obs = _obs(CROUCH_ANGLES_DEG)
        prone_obs = _obs(REST_ANGLES_DEG)
        lay_obs = _obs(LAY_DOWN_ANGLES_DEG)

        # Warm caches once, then verify <2.0 ms even with _lean_deg_cache cleared (cold compile)
        compile_freestyle_dsl("face stand\nlean yaw=0", stand_obs, manifold)

        def _cold_compile(dsl_str: str, obs_d: dict) -> tuple[dict, float]:
            if hasattr(fb, "_lean_deg_cache"):
                fb._lean_deg_cache.clear()
            t0 = time.thread_time()
            res = compile_freestyle_dsl(dsl_str, obs_d, manifold)
            dt_ms = (time.thread_time() - t0) * 1000.0
            self.assertLess(dt_ms, 2.0, f"Cold compile exceeded 2.0 ms ({dt_ms:.3f} ms) for:\n{dsl_str}")
            return res, dt_ms

        # 1. High-Z front paw reach (z=85 stand, z=90 sit) + multi-knot `paw ... via` brow-wipe C1 spline
        brow_wipe_stand = (
            "face thinking\n"
            "paw fl x=26 y=18 z=62 pitch=5 roll=-5 spd=72 via\n"
            "paw fl x=28 y=0 z=84 pitch=6 roll=0 spd=70 via\n"
            "paw fl x=30 y=-18 z=60 pitch=4 roll=5 spd=66\n"
            "hold 0.35\n"
            "lean pitch=0 roll=0 spd=65"
        )
        bw_res, _ = _cold_compile(brow_wipe_stand, stand_obs)
        bw_segs = [s for s in compile_goal_segments(bw_res["program"], stand_obs, manifold) if s["kind"] != "face"]
        # First 3 `paw` knots coalesce into 1 smooth C1 spline, followed by `hold` and terminal `lean`
        self.assertEqual([s["kind"] for s in bw_segs], ["trajectory_goal", "hold", "pose_goal"])
        q_bw = np.deg2rad(bw_segs[0]["frames_deg"].reshape(-1, 4, 3))
        pts_bw, _ = fb.forward(q_bw)
        q_st0 = np.deg2rad(np.asarray(STAND_ANGLES_DEG, dtype=np.float64).reshape(1, 4, 3))
        ft_st0, _ = fb.forward(q_st0)
        peak_fl_dz_stand = float(np.amax(pts_bw[:, 2, 2] - ft_st0[0, 2, 2]))
        fl_y_span = float(np.amax(pts_bw[:, 2, 1]) - np.amin(pts_bw[:, 2, 1]))
        self.assertGreater(peak_fl_dz_stand, 76.0, f"Expected >76 mm stand brow lift, got {peak_fl_dz_stand:.1f} mm")
        self.assertGreater(fl_y_span, 20.0, f"Expected >20 mm lateral brow-wipe span, got {fl_y_span:.1f} mm")

        sit_salute, _ = _cold_compile("paw fr x=28 y=-4 z=90 pitch=8 spd=72\nhold 0.5\nlean pitch=0 spd=65", sit_obs)
        q_sal = np.deg2rad(np.asarray(sit_salute["program"][0]["arguments"]["angles_deg"]).reshape(1, 4, 3))
        q_sit0 = np.deg2rad(np.asarray(SIT_ANGLES_DEG, dtype=np.float64).reshape(1, 4, 3))
        pts_sal, _ = fb.forward(q_sal)
        ft_sit0, _ = fb.forward(q_sit0)
        peak_fr_dz_sit = float(pts_sal[0, 3, 2] - ft_sit0[0, 3, 2])
        self.assertGreater(peak_fr_dz_sit, 82.0, f"Expected >82 mm seated z=90 salute, got {peak_fr_dz_sit:.1f} mm")

        # High `stir` up to z=78 mm
        stir_hi, _ = _cold_compile("stir fr z=78 r=9 n=2 hz=1.5 spd=72", stand_obs)
        stir_seg = compile_goal_segments(stir_hi["program"], stand_obs, manifold)[0]
        pts_stir, _ = fb.forward(np.deg2rad(stir_seg["frames_deg"].reshape(-1, 4, 3)))
        self.assertGreater(float(np.amax(pts_stir[:, 3, 2] - ft_st0[0, 3, 2])), 72.0)

        # 2. `paw_osc ... via -> paw -> lean` stitches smoothly without dropping paw to the floor
        osc_via_dsl = (
            "paw fr x=64 y=-8 z=70 ox=8 oy=10 oz=5 n=2 hz=1.6 phase=circle spd=74 via\n"
            "paw fr x=64 y=10 z=72 spd=70 via\n"
            "lean pitch=0 dz=0 spd=66"
        )
        ov_res, _ = _cold_compile(osc_via_dsl, stand_obs)
        ov_segs = compile_goal_segments(ov_res["program"], stand_obs, manifold)
        self.assertEqual(len(ov_segs), 1, "paw_osc via -> paw via -> lean must stitch into 1 C1 trajectory")
        pts_ov, _ = fb.forward(np.deg2rad(ov_segs[0]["frames_deg"].reshape(-1, 4, 3)))
        dz_ov = pts_ov[:, 3, 2] - ft_st0[0, 3, 2]
        # Across entry completion through the `paw_osc -> paw` handoff up to the second high peak, paw never drops toward floor
        high_idxs = np.where(dz_ov > 62.0)[0]
        self.assertGreater(len(high_idxs), 40)
        mid_dz_min = float(np.amin(dz_ov[int(high_idxs[0]) : int(high_idxs[-1]) + 1]))
        self.assertGreater(mid_dz_min, 55.0, f"paw_osc via dropped toward floor mid-handoff: min_dz={mid_dz_min:.1f} mm")

        # 3. `stomp` and `tap` `amp=` wire vertical lift; slow `spd=25` lowers speed_scale to 0.25 & slows default hz
        stomp_lo, _ = _cold_compile("stomp fr amp=10 n=2 spd=70", stand_obs)
        stomp_hi, _ = _cold_compile("stomp fr amp=36 n=2 spd=70", stand_obs)
        seg_slo = compile_goal_segments(stomp_lo["program"], stand_obs, manifold)[0]
        seg_shi = compile_goal_segments(stomp_hi["program"], stand_obs, manifold)[0]
        pts_slo, _ = fb.forward(np.deg2rad(seg_slo["frames_deg"].reshape(-1, 4, 3)))
        pts_shi, _ = fb.forward(np.deg2rad(seg_shi["frames_deg"].reshape(-1, 4, 3)))
        self.assertGreater(
            float(np.amax(pts_shi[:, 3, 2])) - float(np.amax(pts_slo[:, 3, 2])),
            22.0,
            "stomp amp=36 must lift significantly higher than stomp amp=10",
        )

        tap_lo, _ = _cold_compile("tap fl amp=8 n=2 spd=70", stand_obs)
        tap_hi, _ = _cold_compile("tap fl amp=34 n=2 spd=70", stand_obs)
        pts_tlo, _ = fb.forward(np.deg2rad(compile_goal_segments(tap_lo["program"], stand_obs, manifold)[0]["frames_deg"].reshape(-1, 4, 3)))
        pts_thi, _ = fb.forward(np.deg2rad(compile_goal_segments(tap_hi["program"], stand_obs, manifold)[0]["frames_deg"].reshape(-1, 4, 3)))
        self.assertGreater(float(np.amax(pts_thi[:, 2, 2])) - float(np.amax(pts_tlo[:, 2, 2])), 18.0)

        wave_slow, _ = _cold_compile("wave front amp=18 n=2 spd=25", sit_obs)
        wave_fast, _ = _cold_compile("wave front amp=18 n=2 spd=92", sit_obs)
        seg_ws = compile_goal_segments(wave_slow["program"], sit_obs, manifold)[0]
        seg_wf = compile_goal_segments(wave_fast["program"], sit_obs, manifold)[0]
        self.assertAlmostEqual(seg_ws["speed_scale"], 0.25, places=2)
        self.assertAlmostEqual(seg_wf["speed_scale"], 0.92, places=2)
        self.assertGreater(seg_ws["duration_s"], seg_wf["duration_s"] * 1.6)

        # 4. Seated grazing pitch=-19 dx=-22..+18 + gentle prone micro-motions stay in prone
        graze_sit, _ = _cold_compile("lean dx=18 pitch=-19 dz=-8 spd=55\nhold 0.4\nlean pitch=0 dx=0 dz=0 spd=60", sit_obs)
        self.assertEqual(graze_sit["target_stance"], "sit")
        graze_deg = graze_sit["program"][0]["arguments"]["angles_deg"]
        for c_i in (1, 4, 7, 10):
            self.assertGreaterEqual(graze_deg[c_i], -27.9)
        pts_graze, _ = fb.forward(np.deg2rad(np.asarray(graze_deg).reshape(1, 4, 3)))
        # Nose-down grazing dip moves front feet upward relative to body frame (>20 mm chest/snout drop toward floor)
        self.assertGreater(float(pts_graze[0, 2, 2] - ft_sit0[0, 2, 2]), 20.0)
        self.assertEqual(classify_posture_stance(graze_sit["program"][-1]["arguments"]["angles_deg"]), "sit")

        for p_obs in (prone_obs, lay_obs):
            prone_micro, _ = _cold_compile(
                "face sleepy\nlean pitch=6 yaw=8 roll=-4 dz=4 spd=40\ngroove breathe amp=7 n=2 spd=38\nlean pitch=0 yaw=0 roll=0 dz=0 spd=40",
                p_obs,
            )
            self.assertEqual(prone_micro["stance"], "prone")
            self.assertEqual(prone_micro["target_stance"], "prone")
            p_segs = compile_goal_segments(prone_micro["program"], p_obs, manifold)
            for ps in p_segs:
                if ps["kind"] == "pose_goal":
                    self.assertEqual(classify_posture_stance(ps["goal_deg"]), "prone")
                elif ps["kind"] == "trajectory_goal":
                    self.assertEqual(classify_posture_stance(ps["end_deg"]), "prone")

        # 5. Symmetric & asymmetric `shrug` + `step` auto-stand handoff and syntax bounds
        shrug_fl, _ = _cold_compile("shrug fl amp=16 n=1 spd=72", stand_obs)
        shrug_fr, _ = _cold_compile("shrug fr amp=16 n=2 spd=78", sit_obs)
        self.assertEqual(shrug_fr["target_stance"], "sit")
        fl_pose = shrug_fl["program"][0]["arguments"]["angles_deg"]
        self.assertLess(fl_pose[6], -10.0, "shrug fl must flare front_left_shoulder outward")
        self.assertGreater(fl_pose[9], -6.5, "shrug fl must leave front_right_shoulder un-flared")
        self.assertLess(fl_pose[6], fl_pose[9] - 7.0, "shrug fl must asymmetrically flare FL vs FR")

        hybrid_dsl = (
            "step turn_l deg=45 spd=75\n"
            "lean dx=14 pitch=-8 yaw=10 roll=-6 spd=65\n"
            "step back n=3 spd=72\n"
            "bow amp=18 spd=68"
        )
        hyb_res, _ = _cold_compile(hybrid_dsl, sit_obs)
        self.assertEqual(hyb_res["stance"], "sit")
        self.assertEqual(hyb_res["target_stance"], "stand")
        hyb_segs = compile_goal_segments(hyb_res["program"], sit_obs, manifold)
        gait_indices = [idx for idx, s in enumerate(hyb_segs) if s["kind"] == "gait"]
        self.assertEqual(len(gait_indices), 2)
        # First gait from sit must be preceded by an automatic stand segment; second gait from lean must also be preceded by stand!
        for g_i in gait_indices:
            self.assertGreater(g_i, 0)
            prev_seg = hyb_segs[g_i - 1]
            self.assertEqual(prev_seg["kind"], "pose_goal")
            self.assertTrue(prev_seg["is_stand"])
        self.assertEqual(hyb_segs[gait_indices[0]]["turn_deg"], 45.0)

        for invalid_step in ("step fwd n=7", "step fwd deg=45", "step turn_l deg=10", "step turn_r deg=200", "step fly n=2"):
            with self.assertRaises(ValueError):
                compile_freestyle_dsl(invalid_step, stand_obs, manifold)

    async def test_executor_closed_loop_imu_yaw_terminates_step_turn_deg_and_hands_off_to_pose_program(self):
        from protocol.control_v1 import validate_control_message

        gw = _MockGateway()
        gw.conn.features = frozenset(
            {"neural_pose_v1", "walk_nominal_v1", "locomotion_v1", "servo_feedback_v1", "face_feedback_v1"}
        )
        gw.obs["features"] = list(gw.conn.features)
        orig_snap = gw.status_snapshot

        async def snap_hybrid():
            res = await orig_snap()
            res["robots"][gw.conn.robot_id]["features"] = list(gw.conn.features)
            return res

        gw.status_snapshot = snap_hybrid
        active_turn_seq: int | None = None
        yaw_task: asyncio.Task | None = None

        async def _stream_yaw(seq: int):
            yaw = 0.0
            for k in range(1, 20):
                await asyncio.sleep(0.005)
                yaw += 12.0  # +12 deg/tick left turn -> crosses 45 deg at tick 4
                half = math.radians(yaw * 0.5)
                gw.obs["imu"]["orientation_wxyz"] = [math.cos(half), 0.0, 0.0, math.sin(half)]
                gw.obs["imu"]["timestamp_us"] = 1_000_000 + k * 20_000
                gw.obs["feedback"]["device_us"] = 1_000_000 + k * 20_000
                ev = {"t": "imu", "robot_id": gw.conn.robot_id}
                for cb in list(gw._event_cbs):
                    r = cb(ev)
                    if asyncio.iscoroutine(r):
                        await r
                pend = gw.conn.pending.get(seq)
                if pend is None or pend.future.done():
                    return

        orig_send = gw.conn.send_command

        async def sim_send(command: dict, *, received_at: float, on_sequence=None, **kwargs) -> int:
            nonlocal active_turn_seq, yaw_task
            seq = await orig_send(command, received_at=received_at, on_sequence=on_sequence, **kwargs)
            if command.get("t") == "pose_program":
                validate_control_message({"seq": seq, **command})
                gw.conn.pending[seq].future.set_result({"t": "done", "seq": seq})
            elif command.get("t") == "intent" and command.get("name") == "walk":
                validate_control_message({"seq": seq, **command})
                if command.get("steps") == 0 and "update" not in command:
                    active_turn_seq = seq
                    yaw_task = asyncio.create_task(_stream_yaw(seq))
                elif "update" in command and command.get("speed") == 0:
                    gw.conn.pending[seq].future.set_result({"t": "ack", "seq": seq})
                    orig_pend = gw.conn.pending.get(command["update"])
                    if orig_pend is not None and not orig_pend.future.done():
                        orig_pend.future.set_result({"t": "done", "seq": command["update"]})
                else:
                    gw.conn.pending[seq].future.set_result({"t": "done", "seq": seq})
            return seq

        gw.conn.send_command = sim_send

        class _ManifoldOnlyRuntime:
            def __init__(self):
                self._m = PoseManifold(device="cpu")

            def manifold(self):
                return self._m

            def load(self):
                return None

        bridge = Bridge(
            gw,
            _MockTransport(),
            generate=lambda *a, **k: {"program": []},
            neural_pose_runtime=_ManifoldOnlyRuntime(),
        )
        try:
            sub = await bridge.submit(
                gw.conn.robot_id,
                "turn and bow",
                True,
                dsl="step turn_l deg=45 spd=75; face curious; lean dx=12 pitch=-8 spd=68; step back n=3 spd=70; bow amp=18 spd=70",
            )
            res = await bridge.result(sub["job_id"])
            self.assertEqual(res["state"], "completed", res.get("error"))
            walks = [c for c in gw.conn.sent if c.get("t") == "intent" and c.get("name") == "walk"]
            pose_progs = [c for c in gw.conn.sent if c.get("t") == "pose_program"]
            # Ongoing turn_l (steps=0) -> closed-loop finish (update=seq, speed=0) -> finite back (steps=3)
            self.assertEqual(len(walks), 3, walks)
            self.assertEqual(walks[0]["dir"], "turn_l")
            self.assertEqual(walks[0]["steps"], 0)
            self.assertEqual(walks[1].get("update"), active_turn_seq)
            self.assertEqual(walks[1]["speed"], 0)
            self.assertEqual(walks[2]["dir"], "back")
            self.assertEqual(walks[2]["steps"], 3)
            self.assertGreaterEqual(len(pose_progs), 2)
        finally:
            if yaw_task is not None and not yaw_task.done():
                yaw_task.cancel()
            await bridge.close()

    def test_curriculum_text_dsl_consistency_gate_catches_scrambled_grooves_limbs_counts_and_speeds(self):
        from experiments.freestyle.dsl_curriculum import sample_compositional_candidate, verify_text_dsl_consistency
        import random

        # Exact pilot defects caught during human visual review (comp_0162 & comp_0192)
        ok, reason = verify_text_dsl_consistency(
            "wag your hips joyfully four times",
            "face confused\ngroove headshake amp=13 n=2 spd=70",
        )
        self.assertFalse(ok)
        self.assertIn("wag", reason)

        ok, reason = verify_text_dsl_consistency(
            "shake your head firmly twice in refusal",
            "face celebrate\ngroove bounce amp=13 n=3 spd=70",
        )
        self.assertFalse(ok)
        self.assertIn("headshake", reason)

        # Flipped limb side & flipped speed polarity must also be rejected
        ok, reason = verify_text_dsl_consistency(
            "raise your left front paw high in a formal salute",
            "face number_one\npaw fr x=28 y=-4 z=82 pitch=7 spd=72",
        )
        self.assertFalse(ok)
        self.assertIn("fl", reason)

        ok, reason = verify_text_dsl_consistency(
            "slowly give a dismissive wave twice with both front paws",
            "face bored\nwave front amp=20 n=2 spd=90",
        )
        self.assertFalse(ok)
        self.assertIn("slow", reason)

        # Locked single-draw compositional candidates must pass consistency across all stances & clause counts
        rng = random.Random(20261225)
        for i in range(60):
            cand = sample_compositional_candidate(rng, i)
            c_ok, c_reason = verify_text_dsl_consistency(
                str(cand["request"]),
                str(cand["dsl"]),
                initial_stance=str(cand["stance"]),
                is_steady_hold=bool(cand.get("is_steady_hold", False)),
            )
            self.assertTrue(c_ok, f"{cand['id']} failed consistency ({c_reason}): {cand['request']} -> {cand['dsl']}")


if __name__ == "__main__":
    if "--qualify" in sys.argv:
        idx = sys.argv.index("--qualify")
        p = Path(sys.argv[idx + 1]) if idx + 1 < len(sys.argv) else resolve_active_policy_path()
        if p is None:
            raise SystemExit("Specify a policy.onnx path")
        out = run_mujoco_qualification(p)
        print(json.dumps(out, indent=2))
    else:
        unittest.main()
