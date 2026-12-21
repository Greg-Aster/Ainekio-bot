"""Physics-verified Full-ROM `freestyle-dsl-v1` dataset generator & ESP32-P4 I2t thermal oracle.

Procedurally composes stance-preserving (`stand`, `sit`, `crouch`) expressive quadruped
choreographies across all `freestyle-dsl-v1` primitives (including anti-phase `knead`,
elevated 3D `stir` / `paw` hover mimes, `via` C1 cubic Hermite prowl sweeps, `dx`-coupled
deep crouches, tall arches/roars, asymmetric stomps/waves/scratches, and multi-axis grooves),
and filters every candidate through headless MuJoCo `v2_lab` + the exact ESP32-P4 `I²t`
servo thermal overload integrator (`servo_feedback_model.c`).

Usage:
  # CPU-light 10-program smoke verification (<= 2 CPU threads, 0 GPU):
  OMP_NUM_THREADS=2 CUDA_VISIBLE_DEVICES="" ./build/microduck-training-env/bin/python \
      -m experiments.freestyle.dsl_curriculum --smoke

  # Stage 3 full 8,000-episode sweep (launch only after CUDA0 / host RAM lock clears):
  ./build/microduck-training-env/bin/python \
      -m experiments.freestyle.dsl_curriculum --count 8000 --workers 8 \
      --out build/freestyle-dsl-v1-dataset
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import math
import os
from pathlib import Path
import random
import sys
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
MASTER_DIR = str(ROOT / "Master")
if MASTER_DIR not in sys.path:
    sys.path.insert(0, MASTER_DIR)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.freestyle.compact_wire import DSL_FORMAT, ProgramEncoding, model_query
from experiments.freestyle.neural_pose.contract import JOINTS, PoseObservationHistory, assemble_pose_features
from experiments.freestyle.neural_pose.executor import DEFAULT_ACTIVE_POLICY
from experiments.freestyle.neural_pose.goals import (
    CROUCH_ANGLES_DEG,
    FREESTYLE_DSL_GBNF_PATH,
    SIT_ANGLES_DEG,
    STAND_ANGLES_DEG,
    PoseManifold,
    _ensure_native_library,
    classify_posture_stance,
    compile_freestyle_dsl,
    compile_goal_segments,
    sample_goal_segment_at,
    validate_freestyle_dsl,
)

# Exact firmware thermal constants from `Slave/firmware/esp32p4-wifi6/main/servo_feedback_model.h`
P4_THERMAL_DEADBAND_DEG = 7.0
P4_THERMAL_PROGRESS_SLEW_DEG_S = 12.0
P4_THERMAL_FULL_LOAD_ERROR_SPAN_DEG = 11.0
P4_THERMAL_MAX_DUTY = 1.25
P4_THERMAL_FULL_STALL_TRIP_S = 9.0
P4_THERMAL_COOL_TIME_S = 12.0

DSL_SYSTEM_PROMPT = (
    "Translate the motion request and current stance into a concise freestyle-dsl-v1 choreography. "
    "Preserve the starting stance unless a stance change is requested."
)


def step_p4_i2t_thermal_load(
    load: np.ndarray,
    command_deg: np.ndarray,
    measured_deg: np.ndarray,
    velocity_deg_s: np.ndarray,
    dt_s: float = 0.02,
) -> np.ndarray:
    """Exact vectorized mirror of `ainekio_servo_feedback_step_thermal_load` (`servo_feedback_model.c:100-115`)."""
    signed_error = command_deg - measured_deg
    error_deg = np.abs(signed_error)
    velocity_toward = np.where(
        signed_error > 0.0,
        velocity_deg_s,
        np.where(signed_error < 0.0, -velocity_deg_s, 0.0),
    )
    heating = (error_deg > P4_THERMAL_DEADBAND_DEG) & (velocity_toward < P4_THERMAL_PROGRESS_SLEW_DEG_S)
    duty = np.minimum(
        P4_THERMAL_MAX_DUTY,
        np.maximum(0.0, error_deg - P4_THERMAL_DEADBAND_DEG) / P4_THERMAL_FULL_LOAD_ERROR_SPAN_DEG,
    )
    dt_clamped = min(float(dt_s), 0.1)
    heated = np.minimum(1.0, load + (duty * duty / P4_THERMAL_FULL_STALL_TRIP_S) * dt_clamped)
    cooled = np.maximum(0.0, load - float(dt_s) / P4_THERMAL_COOL_TIME_S)
    return np.where(heating, heated, cooled)


def make_stance_observation(stance: str) -> dict:
    anchors = {
        "stand": STAND_ANGLES_DEG,
        "sit": SIT_ANGLES_DEG,
        "crouch": CROUCH_ANGLES_DEG,
    }
    angles = anchors[stance]
    pitch = 16.0 if stance == "sit" else 0.0
    half_p = math.radians(-pitch * 0.5)
    quat = [math.cos(half_p), 0.0, math.sin(half_p), 0.0]
    return {
        "model": "v2-12servo",
        "joints": {
            j: {
                "model_deg": float(angles[i]),
                "filtered_model_deg": float(angles[i]),
                "commanded_model_deg": float(angles[i]),
                "home_deg": float(STAND_ANGLES_DEG[i]),
                "velocity_deg_s": 0.0,
                "calibrated": True,
                "in_calibrated_range": True,
                "feedback_usable": True,
                "feedback_faults": [],
            }
            for i, j in enumerate(JOINTS)
        },
        "imu": {
            "available": True,
            "fresh": True,
            "orientation_wxyz": quat,
            "angular_rate_rad_s": [0.0, 0.0, 0.0],
            "acceleration_m_s2": [0.0, 0.0, 9.81],
            "derived_orientation": {"roll_degrees": 0.0, "pitch_degrees": pitch},
        },
    }


SMOKE_CHOREOGRAPHIES: list[dict] = [
    {
        "id": "biscuits_and_tea_stand",
        "stance": "stand",
        "preserve_stance": True,
        "request": "pretend like you are making biscuits and tea",
        "dsl": (
            "face happy\n"
            "knead amp=18 n=3 hz=1.6 spd=72\n"
            "face curious\n"
            "stir fr x=26 y=-8 z=34 r=10 pitch=-4 n=3 hz=1.5 spd=72\n"
            "paw fr x=18 y=4 z=46 pitch=9 dz=4 spd=65\n"
            "hold 0.35\n"
            "face love\n"
            "lean pitch=0 dz=0 spd=68"
        ),
    },
    {
        "id": "biscuits_and_tea_sit",
        "stance": "sit",
        "preserve_stance": True,
        "request": "pretend like you are making biscuits and tea",
        "dsl": (
            "face happy\n"
            "knead amp=16 n=3 hz=1.5 spd=70\n"
            "face curious\n"
            "stir fr x=24 y=-6 z=34 r=9 pitch=-3 n=3 hz=1.5 spd=70\n"
            "paw fr x=16 y=4 z=44 pitch=8 dz=3 spd=65\n"
            "hold 0.35\n"
            "face love\n"
            "lean pitch=0 dz=0 spd=65"
        ),
    },
    {
        "id": "stalk_like_a_cat_crouch",
        "stance": "crouch",
        "preserve_stance": True,
        "request": "stalk like a cat",
        "dsl": (
            "face curious\n"
            "crouch dz=-4 wid=8 spd=62 via\n"
            "lean dx=-8 dy=-9 dz=-6 pitch=-4 yaw=-8 wid=8 spd=55 via\n"
            "paw fl x=32 z=8 pitch=-4 dz=-5 spd=55 via\n"
            "lean dx=10 dy=9 dz=-6 pitch=-5 yaw=8 wid=8 spd=55 via\n"
            "paw fr x=32 z=8 pitch=-4 dz=-5 spd=55 via\n"
            "lean dx=0 dz=-2 pitch=-2 yaw=0 wid=8 spd=58"
        ),
    },
    {
        "id": "ancient_demon_kanzigeroth_stomp_roar",
        "stance": "stand",
        "preserve_stance": True,
        "request": "stomp fiercely like an ancient demon",
        "dsl": (
            "face angry\n"
            "lean dz=-24 pitch=-11 wid=14 spd=82 via\n"
            "lean dz=12 pitch=14 wid=14 spd=90\n"
            "stomp fl z=38 n=2 hz=2.0 spd=90\n"
            "stomp fr z=38 n=2 hz=2.0 spd=90\n"
            "face surprised_motion\n"
            "arch amp=22 spd=85 via\n"
            "lean dz=13 pitch=16 wid=12 spd=86\n"
            "hold 0.35\n"
            "lean dz=0 pitch=0 wid=0 spd=72"
        ),
    },
    {
        "id": "shy_peek_around_stand",
        "stance": "stand",
        "preserve_stance": True,
        "request": "act shy and peek around nervously",
        "dsl": (
            "face sad_motion\n"
            "lean dx=-14 dz=-20 pitch=-9 wid=-6 spd=65 via\n"
            "lean dx=-10 dy=10 dz=-16 yaw=15 roll=-8 pitch=3 wid=-4 spd=55 via\n"
            "lean dx=-10 dy=-10 dz=-16 yaw=-15 roll=8 pitch=3 wid=-4 spd=55\n"
            "face curious\n"
            "groove shiver amp=4 n=3 hz=3.2 spd=70\n"
            "lean dz=0 yaw=0 roll=0 pitch=0 wid=0 spd=65"
        ),
    },
    {
        "id": "play_bow_tail_wag_stand",
        "stance": "stand",
        "preserve_stance": True,
        "request": "invite me to play like an excited puppy",
        "dsl": (
            "face excited\n"
            "bow amp=20 spd=82 via\n"
            "groove wag amp=14 n=4 hz=2.4 spd=85\n"
            "groove bounce amp=12 n=2 hz=2.0 spd=82\n"
            "face happy\n"
            "lean dz=0 pitch=0 spd=72"
        ),
    },
    {
        "id": "truffle_sniff_and_dig",
        "stance": "stand",
        "preserve_stance": True,
        "request": "sniff around the floor for truffles and dig excitedly",
        "dsl": (
            "face thinking\n"
            "lean dx=14 dy=10 dz=-20 pitch=-13 yaw=14 spd=65 via\n"
            "lean dx=14 dy=-10 dz=-20 pitch=-13 yaw=-14 spd=65 via\n"
            "lean dx=10 dz=-14 pitch=-8 yaw=0 spd=68\n"
            "face excited\n"
            "scratch fr x=22 z=16 amp=20 n=3 hz=2.2 spd=84\n"
            "lean dz=0 pitch=0 spd=70"
        ),
    },
    {
        "id": "seated_symphony_conductor",
        "stance": "sit",
        "preserve_stance": True,
        "request": "conduct a tiny symphony orchestra from your seat",
        "dsl": (
            "face celebrate\n"
            "paw fr x=26 y=-10 z=42 ox=10 oy=14 oz=8 n=3 hz=1.7 phase=circle spd=76\n"
            "groove sway amp=9 n=2 hz=1.3 spd=70\n"
            "wave fl amp=18 n=2 hz=1.8 spd=76\n"
            "face happy\n"
            "lean yaw=0 pitch=0 spd=68"
        ),
    },
    {
        "id": "cat_stretch_and_purr_breathe",
        "stance": "stand",
        "preserve_stance": True,
        "request": "do a big morning cat stretch and purr calmly",
        "dsl": (
            "face sleepy\n"
            "stretch amp=20 spd=62\n"
            "arch amp=18 spd=62\n"
            "face love\n"
            "groove breathe amp=9 n=2 hz=0.7 spd=55"
        ),
    },
    {
        "id": "happy_dance_wiggle_tap",
        "stance": "stand",
        "preserve_stance": True,
        "request": "do a joyful celebratory tap dance",
        "dsl": (
            "face dance\n"
            "tap fl x=24 z=20 n=2 hz=2.4 spd=85\n"
            "tap fr x=24 z=20 n=2 hz=2.4 spd=85\n"
            "groove wiggle amp=11 n=3 hz=2.1 spd=82\n"
            "face celebrate\n"
            "lean dz=8 pitch=8 spd=78 via\n"
            "lean dz=0 pitch=0 spd=72"
        ),
    },
]


def _four_bar_qpos20_np(body, q43_rad_t) -> np.ndarray:
    """Compute exact 20-DOF four-bar closed qpos `[sh, ca, pickup, cr, rod]*4` without importing mjlab."""
    import torch
    from gateway.neural_gait.tensor_body import wrap

    q43 = q43_rad_t.to(dtype=torch.float64)
    q0 = torch.zeros((1, 4, 3), dtype=torch.float64, device=q43.device)
    dx0, dz0, bc0, bs0, *_ = body.seed(q0)
    px0 = body.C[0] + body.r * math.cos(body.t0)
    pz0 = body.C[1] + body.r * math.sin(body.t0)
    gamma0 = torch.atan2(dz0 + body.b * bs0 - pz0, dx0 + body.b * bc0 - px0)

    dx, dz, bc, bs, *_ = body.seed(q43)
    beta = torch.atan2(bs, bc)
    th = body.t0 + q43[..., 2]
    px = body.C[0] + body.r * torch.cos(th)
    pz = body.C[1] + body.r * torch.sin(th)
    gamma = torch.atan2(dz + body.b * bs - pz, dx + body.b * bc - px)
    pickup = wrap(beta - body.b0 - q43[..., 1])
    rod = wrap(gamma - gamma0 - q43[..., 2])
    q20 = torch.stack((q43[..., 0], q43[..., 1], pickup, q43[..., 2], rod), dim=-1)
    return q20.reshape(-1, 20)[0].detach().cpu().numpy()


class HeadlessMuJoCoOracle:
    """Headless CPU MuJoCo `v2_lab` (500 Hz MG90S torque-speed plant) + exact ESP32-P4 `I²t` thermal evaluator."""

    def __init__(self, policy_path: Path = DEFAULT_ACTIVE_POLICY):
        from dataclasses import replace
        from gateway.neural_gait.environment import EnvironmentConfig, GaitEnvironment
        from experiments.freestyle.neural_pose.actor import NeuralPoseActor
        from experiments.freestyle.neural_pose.contract import POSE_FOOT_SCALE_MM

        _ensure_native_library()
        self.actor = NeuralPoseActor(policy_path)
        env_json = policy_path.parent / "environment.json"
        self.manifold = PoseManifold(env_json, device="cpu") if env_json.exists() else PoseManifold(device="cpu")
        self.cfg = replace(
            EnvironmentConfig(**vars(self.manifold.env_config)),
            collision_profile="locomotion",
            balance_enabled=False,
            heading_feedback_enabled=False,
            control_hz=50,
            physics_hz=500,
            foot_action_scale_mm=list(POSE_FOOT_SCALE_MM),
            randomization=0.0,
        )
        self.sim = GaitEnvironment(self.cfg, include_assembly=True, include_visuals=False)
        self._torso_body_id = int(self.sim.model.body("torso").id)
        self._joint_qpos_adrs = [int(self.sim.model.jnt_qposadr[self.sim.model.joint(j).id]) for j in JOINTS]
        self._joint_dof_adrs = [int(self.sim.model.jnt_dofadr[self.sim.model.joint(j).id]) for j in JOINTS]
        self._act_ids = [int(self.sim.model.actuator(j).id) for j in JOINTS]
        # Warm `_FastNumPyBody` cache once so compile timings reflect warm daemon execution
        compile_freestyle_dsl("face stand\nlean yaw=0 spd=70", make_stance_observation("stand"), self.manifold)

    def _step_500hz_mg90s(self, ctrl_rad: np.ndarray) -> None:
        import mujoco

        spd_lim = math.radians(self.cfg.motor_no_load_speed_deg_s)
        tau_max = float(self.cfg.torque_nm)
        for _ in range(10):
            for c_i, act_id in enumerate(self._act_ids):
                v_r = float(self.sim.data.qvel[self._joint_dof_adrs[c_i]])
                lo = -tau_max * max(0.0, min(1.0, 1.0 + v_r / spd_lim))
                hi = tau_max * max(0.0, min(1.0, 1.0 - v_r / spd_lim))
                self.sim.model.actuator_forcerange[act_id, 0] = lo
                self.sim.model.actuator_forcerange[act_id, 1] = hi
                self.sim.data.ctrl[act_id] = float(ctrl_rad[c_i])
            mujoco.mj_step(self.sim.model, self.sim.data)

    def _read_true_joints_deg(self) -> np.ndarray:
        return np.asarray([float(self.sim.data.qpos[a]) * (180.0 / math.pi) for a in self._joint_qpos_adrs], dtype=np.float64)

    def _read_true_vels_deg_s(self) -> np.ndarray:
        return np.asarray([float(self.sim.data.qvel[d]) * (180.0 / math.pi) for d in self._joint_dof_adrs], dtype=np.float64)

    def reset_to_stance(self, stance: str) -> None:
        import mujoco
        import torch

        anchors = {
            "stand": STAND_ANGLES_DEG,
            "sit": SIT_ANGLES_DEG,
            "crouch": CROUCH_ANGLES_DEG,
        }
        self.sim.reset(seed=42)
        init_proj_deg, _ = self.manifold.project_angles_deg(list(anchors[stance]))
        q_rad_t = torch.tensor(init_proj_deg, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0)
        q20 = _four_bar_qpos20_np(self.manifold.body, q_rad_t)

        legs = ("rear_left", "rear_right", "front_left", "front_right")
        axes5 = ("shoulder", "carrier", "pickup", "crank", "rod")
        idx20 = 0
        for leg in legs:
            for ax in axes5:
                jid = self.sim.model.joint(f"{leg}_{ax}").id
                self.sim.data.qpos[self.sim.model.jnt_qposadr[jid]] = float(q20[idx20])
                idx20 += 1

        pts, _ = self.manifold.body.forward(q_rad_t)
        lowest_z_m = float(pts[0, :, 2].min().item()) * 1e-3
        self.sim.data.qpos[0] = 0.0
        self.sim.data.qpos[1] = 0.0
        self.sim.data.qpos[2] = max(0.052, -lowest_z_m + 0.016)
        if stance == "sit":
            # Initialize torso at natural ~15 deg nose-up seated pitch so rear hocks & front paws touch down evenly
            half_p = math.radians(-15.0 * 0.5)
            self.sim.data.qpos[3:7] = [math.cos(half_p), 0.0, math.sin(half_p), 0.0]
        else:
            self.sim.data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
        self.sim.data.qvel[:] = 0.0
        mujoco.mj_forward(self.sim.model, self.sim.data)

        _, phys_rad = self.manifold.body.pwm(q_rad_t.reshape(1, 12))
        ctrl = phys_rad[0].numpy().copy()
        # Let feet settle gently onto z=0 floor under gravity for 0.25 s before measurement starts
        for _ in range(12):
            self._step_500hz_mg90s(ctrl)

    def evaluate_dsl(self, item: dict) -> dict:
        import torch

        stance = item["stance"]
        dsl_text = item["dsl"]
        self.reset_to_stance(stance)

        meas0_deg = self._read_true_joints_deg().tolist()
        quat0 = self.sim.data.qpos[3:7].tolist()
        gyro0 = self.sim.data.sensor("gyro").data.tolist()
        accel0 = self.sim.data.sensor("accel").data.tolist()
        obs = {
            "model": "v2-12servo",
            "joints": {
                j: {
                    "model_deg": meas0_deg[i],
                    "filtered_model_deg": meas0_deg[i],
                    "commanded_model_deg": meas0_deg[i],
                    "home_deg": STAND_ANGLES_DEG[i],
                    "velocity_deg_s": 0.0,
                    "feedback_usable": True,
                }
                for i, j in enumerate(JOINTS)
            },
            "imu": {
                "available": True,
                "fresh": True,
                "orientation_wxyz": quat0,
                "angular_rate_rad_s": gyro0,
                "acceleration_m_s2": accel0,
            },
        }

        fb_cache = getattr(self.manifold.body, "_np_fast", None)
        cold_cpu_ms = []
        cold_wall_ms = []
        compiled = None
        for _ in range(3):
            if fb_cache is not None and hasattr(fb_cache, "_lean_deg_cache"):
                fb_cache._lean_deg_cache.clear()
            t_cpu0 = time.thread_time()
            t_wall0 = time.perf_counter()
            compiled = compile_freestyle_dsl(dsl_text, obs, self.manifold)
            cold_wall_ms.append((time.perf_counter() - t_wall0) * 1000.0)
            cold_cpu_ms.append((time.thread_time() - t_cpu0) * 1000.0)
        compile_dsl_ms = min(cold_cpu_ms)
        compile_dsl_wall_ms = min(cold_wall_ms)

        t1 = time.perf_counter()
        segments = compile_goal_segments(compiled["program"], obs, self.manifold)
        compile_seg_ms = (time.perf_counter() - t1) * 1000.0
        total_compile_ms = compile_dsl_ms + compile_seg_ms

        history = PoseObservationHistory()
        init_deg, prev_act = self.manifold.project_angles_deg(meas0_deg)
        cmd_q_t = torch.tensor(init_deg, dtype=torch.float64).reshape(1, 12) * (math.pi / 180.0)
        hold_state = (list(init_deg), list(prev_act), self.manifold.infer_leg_support(init_deg))

        thermal_load = np.zeros(12, dtype=np.float64)
        peak_thermal = 0.0
        min_up_z = 1.0
        min_torso_z_mm = 1e6
        max_torso_z_mm = -1e6
        min_pitch_deg = 1e6
        max_pitch_deg = -1e6
        min_roll_deg = 1e6
        max_roll_deg = -1e6
        min_joints_deg = np.full(12, 1e6, dtype=np.float64)
        max_joints_deg = np.full(12, -1e6, dtype=np.float64)
        fell = False
        self_collision = False
        min_carrier_cmd_deg = 999.0
        total_ticks = 0

        for seg in segments:
            kind = seg["kind"]
            if kind == "face":
                continue
            if kind == "hold":
                dur_s = max(0.02, float(seg["seconds"]))
            elif kind == "trajectory_goal":
                dur_s = float(seg["duration_s"]) + (0.28 if seg.get("settle_end", True) else 0.0)
            else:
                dur_s = float(seg["duration_s"])
            n_ticks = max(1, int(round(dur_s / 0.02)))
            for k in range(n_ticks):
                elapsed_s = k * 0.02
                g_deg, g_foot, sup, spd = sample_goal_segment_at(
                    seg, elapsed_s, self.manifold, hold_state=hold_state
                )
                meas_deg = self._read_true_joints_deg()
                vel_deg_s = self._read_true_vels_deg_s()
                cmd_deg_prev = np.rad2deg(cmd_q_t[0].numpy())
                quat = self.sim.data.qpos[3:7].tolist()
                gyro = self.sim.data.sensor("gyro").data.tolist()
                accel = self.sim.data.sensor("accel").data.tolist()
                feat = assemble_pose_features(
                    measured_deg=meas_deg.tolist(),
                    commanded_deg=cmd_deg_prev.tolist(),
                    velocity_deg_s=vel_deg_s.tolist(),
                    usable_flags=[True] * 12,
                    orientation_wxyz=quat,
                    angular_rate_rad_s=gyro,
                    acceleration_m_s2=accel,
                    goal_joint_deg=g_deg,
                    goal_foot_norm=g_foot,
                    leg_support=sup,
                    speed_scale=spd,
                    previous_action=prev_act,
                )
                obs_vec = history.push_and_project(total_ticks * 0.02, feat)
                act_list, _ = self.actor.infer_feet_mm(obs_vec)
                cmd_q_t, prev_act, _ = self.manifold.step_host_command(act_list, cmd_q_t, speed_scale=spd)
                _, q_phys_next = self.manifold.body.pwm(cmd_q_t)
                self._step_500hz_mg90s(q_phys_next[0].numpy())
                total_ticks += 1

                meas_now = self._read_true_joints_deg()
                vel_now = self._read_true_vels_deg_s()
                cmd_now = np.rad2deg(cmd_q_t[0].numpy())
                min_carrier_cmd_deg = min(min_carrier_cmd_deg, float(min(cmd_now[c] for c in (1, 4, 7, 10))))
                thermal_load = step_p4_i2t_thermal_load(thermal_load, cmd_now, meas_now, vel_now, dt_s=0.02)
                peak_thermal = max(peak_thermal, float(np.amax(thermal_load)))

                min_joints_deg = np.minimum(min_joints_deg, meas_now)
                max_joints_deg = np.maximum(max_joints_deg, meas_now)

                xmat = self.sim.data.xmat[self._torso_body_id].reshape(3, 3)
                up_z = float(xmat[2, 2])
                min_up_z = min(min_up_z, up_z)
                if up_z < 0.40:
                    fell = True
                torso_z_mm = float(self.sim.data.xpos[self._torso_body_id, 2]) * 1000.0
                min_torso_z_mm = min(min_torso_z_mm, torso_z_mm)
                max_torso_z_mm = max(max_torso_z_mm, torso_z_mm)

                pitch_deg = -math.degrees(math.asin(max(-1.0, min(1.0, -float(xmat[2, 0])))))
                roll_deg = math.degrees(math.atan2(float(xmat[2, 1]), float(xmat[2, 2])))
                min_pitch_deg = min(min_pitch_deg, pitch_deg)
                max_pitch_deg = max(max_pitch_deg, pitch_deg)
                min_roll_deg = min(min_roll_deg, roll_deg)
                max_roll_deg = max(max_roll_deg, roll_deg)

                for c_idx in range(int(self.sim.data.ncon)):
                    con = self.sim.data.contact[c_idx]
                    b1 = int(self.sim.model.geom_bodyid[int(con.geom1)])
                    b2 = int(self.sim.model.geom_bodyid[int(con.geom2)])
                    if b1 != 0 and b2 != 0 and b1 != b2:
                        self_collision = True

            if kind in ("pose_goal", "trajectory_goal", "oscillate_goal"):
                end_d = seg["goal_deg"] if kind == "pose_goal" else seg["end_deg"]
                _, end_f = self.manifold.project_angles_deg(end_d)
                hold_state = (list(end_d), list(end_f), self.manifold.infer_leg_support(end_d))

        final_meas_deg = self._read_true_joints_deg().tolist()
        final_stance = classify_posture_stance(final_meas_deg)
        stance_ok = (not item.get("preserve_stance", True)) or (
            compiled["target_stance"] == stance and final_stance == stance
        )
        carrier_floor_ok = min_carrier_cmd_deg >= -28.5
        passed = (
            (not fell)
            and (not self_collision)
            and carrier_floor_ok
            and (peak_thermal <= 0.20)
            and (compile_dsl_ms < 2.0)
            and stance_ok
        )
        return {
            "id": item["id"],
            "request": item["request"],
            "initial_stance": stance,
            "target_stance": compiled["target_stance"],
            "final_measured_stance": final_stance,
            "stance_preserved": stance_ok,
            "compile_dsl_ms": round(compile_dsl_ms, 3),
            "compile_dsl_wall_ms": round(compile_dsl_wall_ms, 3),
            "compile_segments_ms": round(compile_seg_ms, 3),
            "total_compile_ms": round(total_compile_ms, 3),
            "duration_s": round(total_ticks * 0.02, 2),
            "dsl_tokens_approx": len(compiled["dsl"].replace("=", " ").split()),
            "dsl_chars": len(compiled["dsl"]),
            "fell": fell,
            "self_collision": self_collision,
            "carrier_floor_ok": carrier_floor_ok,
            "min_carrier_cmd_deg": round(min_carrier_cmd_deg, 2),
            "min_up_z": round(min_up_z, 3),
            "peak_i2t_thermal_load": round(peak_thermal, 4),
            "torso_z_span_mm": round(max_torso_z_mm - min_torso_z_mm, 1),
            "torso_z_range_mm": [round(min_torso_z_mm, 1), round(max_torso_z_mm, 1)],
            "pitch_span_deg": round(max_pitch_deg - min_pitch_deg, 1),
            "pitch_range_deg": [round(min_pitch_deg, 1), round(max_pitch_deg, 1)],
            "roll_span_deg": round(max_roll_deg - min_roll_deg, 1),
            "joint_rom_span_deg": [round(float(v), 1) for v in (max_joints_deg - min_joints_deg)],
            "passed": passed,
            "dsl": compiled["dsl"],
        }


def sample_procedural_dsl_candidate(rng: random.Random, idx: int) -> dict:
    """Sample a diverse, natural-language-paired `freestyle-dsl-v1` candidate across 10 expressive families."""
    stance = rng.choices(["stand", "sit", "crouch"], weights=[0.55, 0.27, 0.18], k=1)[0]
    fam = idx % 10
    preserve = True

    if fam == 0:
        amp = rng.choice([14, 16, 18, 20, 22])
        n = rng.choice([2, 3, 4])
        hz = rng.choice([1.4, 1.6, 1.8])
        req = rng.choice([
            "knead biscuits happily with your front paws",
            "pretend you are kneading warm bread dough",
            "make happy cat biscuits in place",
            "paddle your front paws like a contented cat",
        ])
        dsl = f"face happy\nknead amp={amp} n={n} hz={hz} spd=72\nface love\nlean pitch=0 dz=0 spd=68"
    elif fam == 1:
        leg = rng.choice(["fl", "fr"])
        side_w = "left" if leg == "fl" else "right"
        y_cup = 6 if leg == "fl" else -6
        r = rng.choice([8, 10, 12])
        req = rng.choice([
            "pretend like you are making biscuits and tea",
            f"stir a cup of tea with your {side_w} paw and take a sip",
            "brew a tiny potion, stir it in circles, and taste it",
        ])
        dsl = (
            f"face happy\nknead amp=16 n=2 hz=1.5 spd=70\n"
            f"face curious\nstir {leg} x=25 y={y_cup} z=34 r={r} pitch=-3 n=3 hz=1.5 spd=70\n"
            f"paw {leg} x=17 y={-y_cup // 2} z=44 pitch=8 dz=3 spd=65\nhold 0.3\n"
            f"face love\nlean pitch=0 dz=0 spd=66"
        )
    elif fam == 2:
        stance = rng.choice(["crouch", "stand"])
        preserve = stance == "crouch"
        wid = rng.choice([6, 8, 10])
        req = rng.choice([
            "stalk like a cat",
            "prowl low and sneaky like a panther",
            "creep forward stealthily on silent paws",
        ])
        tail = "" if preserve else "\nstance stand spd=68"
        if not preserve:
            preserve = True  # returns to stand
        dsl = (
            f"face curious\ncrouch dz=-8 wid={wid} spd=62 via\n"
            f"lean dx=-8 dy=-9 dz=-10 pitch=-4 yaw=-8 wid={wid} spd=55 via\n"
            f"paw fl x=32 z=8 pitch=-4 dz=-8 spd=55 via\n"
            f"lean dx=10 dy=9 dz=-10 pitch=-5 yaw=8 wid={wid} spd=55 via\n"
            f"paw fr x=32 z=8 pitch=-4 dz=-5 spd=55 via\n"
            f"lean dx=0 dz=-2 pitch=-2 yaw=0 wid={wid} spd=58{tail}"
        )
    elif fam == 3:
        stance = "stand"
        z_st = rng.choice([34, 38, 42])
        wid = rng.choice([10, 12, 14])
        req = rng.choice([
            "stomp fiercely like an ancient demon",
            "throw a dramatic monster tantrum with heavy stomps and a roar",
            "intimidate an invisible dragon with fierce paw slams",
        ])
        dsl = (
            f"face angry\nlean dz=-22 pitch=-10 wid={wid} spd=82 via\n"
            f"lean dz=11 pitch=13 wid={wid} spd=88\n"
            f"stomp fl z={z_st} n=2 hz=2.0 spd=88\nstomp fr z={z_st} n=2 hz=2.0 spd=88\n"
            f"face surprised_motion\narch amp=20 spd=84 via\nlean dz=12 pitch=15 wid={wid} spd=85\n"
            f"hold 0.3\nlean dz=0 pitch=0 wid=0 spd=70"
        )
    elif fam == 4:
        yaw_a = rng.choice([12, 15, 18])
        dz_low = -10 if stance == "sit" else -18
        req = rng.choice([
            "act shy and peek around cautiously",
            "cower back timidly then peek left and right",
            "hide bashfully and tremble a little",
        ])
        dsl = (
            f"face sad_motion\nlean dx=-10 dz={dz_low} pitch=-8 wid=-5 spd=64 via\n"
            f"lean dx=-8 dy=8 dz={dz_low + 3} yaw={yaw_a} roll=-7 pitch=3 wid=-4 spd=56 via\n"
            f"lean dx=-8 dy=-8 dz={dz_low + 3} yaw={-yaw_a} roll=7 pitch=3 wid=-4 spd=56\n"
            f"face curious\ngroove shiver amp=4 n=3 hz=3.2 spd=68\nlean dz=0 yaw=0 roll=0 pitch=0 wid=0 spd=65"
        )
    elif fam == 5:
        g = rng.choice(["wag", "wiggle", "bounce", "sway"])
        amp = rng.choice([9, 11, 13])
        req = {
            "wag": "wag your hips happily to greet me",
            "wiggle": "do a silly happy body wiggle",
            "bounce": "bounce up and down with excitement",
            "sway": "sway gently to a chill lo-fi beat",
        }[g]
        face = "happy" if g in ("wag", "sway") else "excited"
        dsl = f"face {face}\ngroove {g} amp={amp} n=3 spd=78\nlean dz=0 yaw=0 roll=0 spd=68"
    elif fam == 6:
        leg = rng.choice(["fl", "fr"])
        side_w = "left" if leg == "fl" else "right"
        req = f"wave hello warmly with your {side_w} front paw"
        dsl = f"face wave\nwave {leg} amp=19 n=3 hz=1.8 spd=76\nface happy\nlean yaw=0 pitch=0 spd=68"
    elif fam == 7:
        req = rng.choice([
            "do a playful puppy bow and wag",
            "bow politely then perk up cheerfully",
        ])
        dsl = "face bow\nbow amp=18 spd=76\nface happy\ngroove wag amp=12 n=3 hz=2.2 spd=80\nlean pitch=0 dz=0 spd=70"
    elif fam == 8:
        leg = rng.choice(["fl", "fr"])
        req = rng.choice([
            "sniff the ground and scratch for buried treasure",
            "dig playfully at the floor like a terrier",
        ])
        dz_s = -9 if stance == "sit" else -16
        dsl = (
            f"face thinking\nlean dx=10 dz={dz_s} pitch=-10 yaw=10 spd=64 via\n"
            f"lean dx=10 dz={dz_s} pitch=-10 yaw=-10 spd=64\n"
            f"face excited\nscratch {leg} x=22 z=15 amp=18 n=3 hz=2.1 spd=82\nlean dz=0 pitch=0 yaw=0 spd=68"
        )
    else:
        target = rng.choice(["sit", "crouch", "stand"])
        preserve = False
        req = {
            "sit": "sit down neatly and nod yes",
            "crouch": "drop into an alert crouch and scan both sides",
            "stand": "stand tall and take a calm deep breath",
        }[target]
        after = {
            "sit": "groove nod amp=8 n=2 hz=1.6 spd=70",
            "crouch": "lean yaw=14 pitch=3 spd=66 via\nlean yaw=-14 pitch=3 spd=66 via\nlean yaw=0 pitch=0 spd=66",
            "stand": "groove breathe amp=8 n=2 hz=0.7 spd=58",
        }[target]
        dsl = f"face {target}\nstance {target} spd=72\n{after}"

    return {
        "id": f"proc_{idx:05d}",
        "stance": stance,
        "preserve_stance": preserve,
        "request": req,
        "dsl": validate_freestyle_dsl(dsl),
    }


_WORKER_ORACLE: HeadlessMuJoCoOracle | None = None


def _eval_worker(item: dict) -> dict:
    global _WORKER_ORACLE
    if _WORKER_ORACLE is None:
        _WORKER_ORACLE = HeadlessMuJoCoOracle()
    return _WORKER_ORACLE.evaluate_dsl(item)


def run_smoke_suite() -> dict:
    oracle = HeadlessMuJoCoOracle()
    results = [oracle.evaluate_dsl(item) for item in SMOKE_CHOREOGRAPHIES]
    all_passed = all(r["passed"] for r in results)
    summary = {
        "count": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "all_passed": all_passed,
        "max_compile_dsl_ms": max(r["compile_dsl_ms"] for r in results),
        "mean_compile_dsl_ms": round(sum(r["compile_dsl_ms"] for r in results) / len(results), 3),
        "max_i2t_thermal_load": max(r["peak_i2t_thermal_load"] for r in results),
        "max_torso_z_span_mm": max(r["torso_z_span_mm"] for r in results),
        "max_pitch_span_deg": max(r["pitch_span_deg"] for r in results),
        "mean_dsl_tokens": round(sum(r["dsl_tokens_approx"] for r in results) / len(results), 1),
        "results": results,
    }
    return summary


def build_verified_dataset(out_dir: Path, count: int, workers: int, seed: int = 42) -> dict:
    from experiments.freestyle.motion_space import TOOLS

    rng = random.Random(seed)
    tools = list(TOOLS)
    encoding = ProgramEncoding(tools)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "system.txt").write_text(DSL_SYSTEM_PROMPT + "\n")
    (out_dir / "tools.json").write_text(json.dumps(tools, indent=2) + "\n")
    (out_dir / "wire.json").write_text(json.dumps({"format": DSL_FORMAT}, indent=2) + "\n")
    (out_dir / "grammar.gbnf").write_text(FREESTYLE_DSL_GBNF_PATH.read_text())

    accepted: list[dict] = []
    attempted = 0
    batch_sz = max(16, workers * 16)
    pool = ProcessPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        while len(accepted) < count:
            cands = [sample_procedural_dsl_candidate(rng, attempted + k) for k in range(batch_sz)]
            attempted += batch_sz
            evals = list(pool.map(_eval_worker, cands)) if pool is not None else [_eval_worker(c) for c in cands]
            for cand, ev in zip(cands, evals):
                if ev["passed"] and len(accepted) < count:
                    obs = make_stance_observation(cand["stance"])
                    user_prompt = model_query(
                        {"request": cand["request"], "observation": obs},
                        encoding,
                        wire_format=DSL_FORMAT,
                    )
                    accepted.append(
                        {
                            "id": cand["id"],
                            "stance": cand["stance"],
                            "request": cand["request"],
                            "dsl": ev["dsl"],
                            "metrics": {
                                k: ev[k]
                                for k in (
                                    "compile_dsl_ms",
                                    "peak_i2t_thermal_load",
                                    "torso_z_span_mm",
                                    "pitch_span_deg",
                                    "duration_s",
                                )
                            },
                            "messages": [
                                {"role": "system", "content": DSL_SYSTEM_PROMPT},
                                {"role": "user", "content": user_prompt},
                                {"role": "assistant", "content": ev["dsl"]},
                            ],
                        }
                    )
    finally:
        if pool is not None:
            pool.shutdown(wait=True)

    n_val = max(1, min(400, len(accepted) // 10))
    train_rows = accepted[:-n_val] if len(accepted) > n_val else accepted
    val_rows = accepted[-n_val:]
    (out_dir / "train.jsonl").write_text("\n".join(json.dumps(r) for r in train_rows) + "\n")
    (out_dir / "val.jsonl").write_text("\n".join(json.dumps(r) for r in val_rows) + "\n")
    manifest = {
        "format": DSL_FORMAT,
        "accepted": len(accepted),
        "attempted": attempted,
        "acceptance_rate": round(len(accepted) / max(1, attempted), 4),
        "train_count": len(train_rows),
        "val_count": len(val_rows),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Physics-verified Full-ROM freestyle-dsl-v1 dataset builder")
    parser.add_argument("--smoke", action="store_true", help="Run 10-program headless MuJoCo + I2t smoke test")
    parser.add_argument("--count", type=int, default=100, help="Target number of MuJoCo-verified DSL examples")
    parser.add_argument("--workers", type=int, default=1, help="Parallel CPU MuJoCo workers")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=ROOT / "build/freestyle-dsl-v1-dataset")
    args = parser.parse_args()

    if args.smoke:
        summary = run_smoke_suite()
        print(json.dumps(summary, indent=2))
        if not summary["all_passed"]:
            raise SystemExit(1)
        return

    manifest = build_verified_dataset(args.out, count=args.count, workers=max(1, args.workers), seed=args.seed)
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
