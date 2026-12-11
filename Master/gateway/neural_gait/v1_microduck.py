"""GPU MuJoCo (mjlab) PPO trainer, evaluator & ONNX exporter for V1 8-servo Neural Gait.

Trains an embedded-ready int8-quantizable 50 Hz velocity-tracking policy matching
Slave/software/models/v1-8servo/v1_microduck.c:
  - Schema: "ainekio-v1-neural-gait-v2-cpg"
  - Actor obs: 38 features x 8 causal frames = 304 floats (newest frame at [0..37])
  - Actor MLP: ObsNormalizer(304) -> 128 -> 64 -> 32 -> 8 (ELU hidden, Tanh output)
  - Action: 8 normalized [-1, 1] joint targets scaled by (45 deg hip, 90 deg knee)
  - Gait cadence: 1.8 Hz CPG phase oscillator (278 ms swing half-cycle for full MG90S strides)
  - Proprioception: 50% whole-robot 3-wire observation dropout (`q, dq` replaced by firmware
    commanded target & finite-difference step velocity matching `body_v1.c`), 50% noisy 4th-wire ADC
  - Physics: full-speed MG90S (0.18-0.216 Nm stall, 10.47 rad/s = 600 deg/s), 500 Hz substeps.

All evaluation metrics are MuJoCo simulation evidence (CAD-estimated 0.376 kg mass,
mass_measured=false), not physical hardware qualification.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

import mujoco
import numpy as np
import torch

ROOT = Path(__file__).resolve().parents[3]
MASTER_DIR = str(ROOT / "Master")
if MASTER_DIR not in sys.path:
    sys.path.insert(0, MASTER_DIR)

from mjlab.entity import EntityArticulationInfoCfg, EntityCfg
from mjlab.envs import ManagerBasedRlEnv, mdp as env_mdp
from mjlab.managers import (
    EventTermCfg,
    ObservationGroupCfg,
    ObservationTermCfg,
    RewardTermCfg,
    SceneEntityCfg,
    TerminationTermCfg,
)
from mjlab.managers.action_manager import ActionTerm, ActionTermCfg
from mjlab.rl import RslRlVecEnvWrapper
from mjlab.sensor import ContactMatch, ContactSensorCfg
import mjlab.terrains as terrain_gen
from mjlab.terrains.terrain_generator import TerrainGeneratorCfg
from mjlab_microduck.tasks.microduck_velocity_env_cfg import (
    MicroduckRlCfg,
    make_microduck_velocity_env_cfg,
)

from gateway.neural_gait.artifacts import save_json
from gateway.neural_gait.microduck import (
    AinekioOnPolicyRunner,
    LearningObstaclesCfg,
    LearningSlopeCfg,
    LearningWaveCfg,
    MG90SActuatorCfg,
    mg90s_force_fields,
)
from gateway.neural_gait.v1_environment import (
    V1_FOOT_RADIUS_M,
    V1_JOINT_MIRROR_PERM,
    V1_JOINTS,
    V1_LEG_MIRROR_PERM,
    V1_LEGS,
    build_v1_xml,
    load_v1_geometry,
)

V1_SCHEMA = "ainekio-v1-neural-gait-v2-cpg"
V1_FEATURES = 38
V1_SAMPLES = 8
V1_OBS_SIZE = V1_FEATURES * V1_SAMPLES  # 304
V1_GAIT_HZ = 1.8                        # 556 ms cycle (278 ms swing) for full MG90S strides
V1_STANCE_KNEE_DEG = 28.0               # Athletic spider splay: 49.2 mm horizontal hip lever arm
V1_SWING_LIFT_DEG = 38.0                # Mid-swing knee lift (+66 deg apex -> ~26 mm foot clearance)
V1_ACTION_SCALE_DEG = (45.0, 90.0)      # (hip_deg, knee_deg) -> full [-45,+45] hip & [-15,+90] knee travel
V1_HIP_LIMITS_RAD = (math.radians(-45.0), math.radians(45.0))
V1_KNEE_LIMITS_RAD = (math.radians(-15.0), math.radians(115.0))
V1_DEFAULT_HIDDEN_DIMS = (128, 64, 32)
V1_THREE_WIRE_DROPOUT_PROB = 0.50

_V1_MIRROR_CACHE: dict[torch.device, tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]] = {}


def _get_v1_mirror_tensors(device: torch.device):
    """Build exact Z2 left-right reflection involutions for V1 actor (304), critic (316), and actions (8)."""
    cached = _V1_MIRROR_CACHE.get(device)
    if cached is not None:
        return cached
    jp = list(V1_JOINT_MIRROR_PERM)  # (2, 3, 0, 1, 7, 6, 5, 4), all +1 sign
    lp = list(V1_LEG_MIRROR_PERM)    # (2, 3, 0, 1): FR<->FL, RR<->RL
    f_perm = (
        jp                                # [0..7]   q (rad)
        + [8 + i for i in jp]             # [8..15]  dq (rad/s)
        + [16, 17, 18]                    # [16..18] gyro [wx, wy, wz]
        + [19, 20, 21]                    # [19..21] accel_g [ax, ay, az]
        + [22, 23, 24]                    # [22..24] proj_grav [gx, gy, gz]
        + [25, 26, 27]                    # [25..27] cmd [vx, vy, wz]
        + [28 + i for i in jp]            # [28..35] prev_action
        + [36, 37]                        # [36..37] [sin(ph), cos(ph)], ph -> ph + pi swaps Pair A <-> Pair B
    )
    f_sign = (
        [1.0] * 8
        + [1.0] * 8
        + [-1.0, 1.0, -1.0]               # roll & yaw flip under Y -> -Y; pitch preserved
        + [1.0, -1.0, 1.0]                # lateral accel flips
        + [1.0, -1.0, 1.0]                # lateral gravity flips
        + [1.0, -1.0, -1.0]               # vy & wz flip
        + [1.0] * 8
        + [-1.0, -1.0]                    # sin(ph+pi) = -sin(ph), cos(ph+pi) = -cos(ph)
    )
    obs_perm, obs_sign = [], []
    for s in range(V1_SAMPLES):
        base = s * V1_FEATURES
        obs_perm.extend(base + i for i in f_perm)
        obs_sign.extend(f_sign)

    # Critic priv (12 floats at offset 304): [lin_vel_b(3), root_z(1), contact(4), foot_z(4)]
    priv_perm = [0, 1, 2, 3] + [4 + i for i in lp] + [8 + i for i in lp]
    priv_sign = [1.0, -1.0, 1.0, 1.0] + [1.0] * 4 + [1.0] * 4
    crit_perm = obs_perm + [V1_OBS_SIZE + i for i in priv_perm]
    crit_sign = obs_sign + priv_sign

    out = (
        torch.tensor(obs_perm, dtype=torch.long, device=device),
        torch.tensor(obs_sign, dtype=torch.float32, device=device),
        torch.tensor(crit_perm, dtype=torch.long, device=device),
        torch.tensor(crit_sign, dtype=torch.float32, device=device),
        torch.tensor(jp, dtype=torch.long, device=device),
    )
    _V1_MIRROR_CACHE[device] = out
    return out


def v1_symmetry_augmentation(env, obs=None, actions=None):
    """rsl_rl native L-R mirror data augmentation + differentiable mirror loss hook."""
    obs_out = None
    act_out = None
    if obs is not None:
        dev = obs["actor"].device
        obs_perm, obs_sign, crit_perm, crit_sign, _ = _get_v1_mirror_tensors(dev)
        obs_m = obs.clone()
        obs_m["actor"] = obs["actor"][:, obs_perm] * obs_sign
        if "critic" in obs_m.keys():
            obs_m["critic"] = obs["critic"][:, crit_perm] * crit_sign
        obs_out = torch.cat([obs, obs_m], dim=0)
    if actions is not None:
        _, _, _, _, act_perm = _get_v1_mirror_tensors(actions.device)
        act_out = torch.cat([actions, actions[:, act_perm]], dim=0)
    return obs_out, act_out


@dataclass(kw_only=True)
class V1JointActionCfg(ActionTermCfg):
    hip_scale_deg: float = V1_ACTION_SCALE_DEG[0]
    knee_scale_deg: float = V1_ACTION_SCALE_DEG[1]
    sensor_noise: bool = True
    three_wire_dropout_prob: float = V1_THREE_WIRE_DROPOUT_PROB

    def build(self, env):
        return V1JointAction(self, env)


class V1JointAction(ActionTerm):
    """8-DOF direct joint position action + exact 38x8 proprioceptive history buffer."""

    def __init__(self, cfg: V1JointActionCfg, env):
        super().__init__(cfg, env)
        self.cfg = cfg
        self.joint_ids, _ = self._entity.find_joints(V1_JOINTS, preserve_order=True)
        self.foot_site_ids, _ = self._entity.find_sites(
            tuple(f"{leg}_foot" for leg in V1_LEGS), preserve_order=True
        )
        dev = env.device
        self.action_scale_rad = torch.tensor(
            [math.radians(cfg.hip_scale_deg)] * 4 + [math.radians(cfg.knee_scale_deg)] * 4,
            dtype=torch.float32,
            device=dev,
        )
        self.joint_lo = torch.tensor(
            [V1_HIP_LIMITS_RAD[0]] * 4 + [V1_KNEE_LIMITS_RAD[0]] * 4,
            dtype=torch.float32,
            device=dev,
        )
        self.joint_hi = torch.tensor(
            [V1_HIP_LIMITS_RAD[1]] * 4 + [V1_KNEE_LIMITS_RAD[1]] * 4,
            dtype=torch.float32,
            device=dev,
        )
        self._raw = torch.zeros((env.num_envs, 8), dtype=torch.float32, device=dev)
        self.prev_action = torch.zeros((env.num_envs, 8), dtype=torch.float32, device=dev)
        self.prev2_action = torch.zeros((env.num_envs, 8), dtype=torch.float32, device=dev)
        self.targets_rad = torch.zeros((env.num_envs, 8), dtype=torch.float32, device=dev)
        self.prev_targets_rad = torch.zeros((env.num_envs, 8), dtype=torch.float32, device=dev)
        self.cmd_vel_rad_s = torch.zeros((env.num_envs, 8), dtype=torch.float32, device=dev)
        self.three_wire_mask = torch.zeros((env.num_envs, 1), dtype=torch.bool, device=dev)
        self.three_wire_dropout_prob = float(max(0.0, min(1.0, cfg.three_wire_dropout_prob)))
        self.history = torch.zeros((env.num_envs, V1_SAMPLES, V1_FEATURES), dtype=torch.float32, device=dev)
        self.prev_lin_vel_b = torch.zeros((env.num_envs, 3), dtype=torch.float32, device=dev)
        self.avg_vel_b = torch.zeros((env.num_envs, 3), dtype=torch.float32, device=dev)  # [vx, vy, wz] EMA
        self.phase_rad = torch.zeros(env.num_envs, dtype=torch.float32, device=dev)
        self.last_obs_step = -1
        self.sensor_noise = bool(cfg.sensor_noise)
        self.reset(None)

    @property
    def action_dim(self) -> int:
        return 8

    @property
    def raw_action(self) -> torch.Tensor:
        return self._raw

    def reset(self, env_ids=None) -> None:
        dev = self._env.device
        ids = torch.arange(self._env.num_envs, device=dev) if env_ids is None else env_ids
        if len(ids) == 0:
            return
        self._raw[ids] = 0.0
        self.prev_action[ids] = 0.0
        self.prev2_action[ids] = 0.0
        if hasattr(self._entity, "data") and hasattr(self._entity.data, "joint_pos"):
            q_init = self._entity.data.joint_pos[ids][:, self.joint_ids].clamp(self.joint_lo, self.joint_hi)
        else:
            q_init = torch.zeros((len(ids), 8), dtype=torch.float32, device=dev)
        self.targets_rad[ids] = q_init
        self.prev_targets_rad[ids] = q_init
        self.cmd_vel_rad_s[ids] = 0.0
        if self.three_wire_dropout_prob > 0.0:
            self.three_wire_mask[ids] = torch.rand((len(ids), 1), device=dev) < self.three_wire_dropout_prob
        else:
            self.three_wire_mask[ids] = False
        self.history[ids] = 0.0
        self.prev_lin_vel_b[ids] = 0.0
        self.avg_vel_b[ids] = 0.0
        self.phase_rad[ids] = torch.rand(len(ids), device=dev) * (2.0 * math.pi)

    def process_actions(self, actions: torch.Tensor) -> None:
        self.prev2_action.copy_(self.prev_action)
        self.prev_action.copy_(self._raw)
        self.prev_targets_rad.copy_(self.targets_rad)
        clipped = torch.nan_to_num(actions, nan=0.0, posinf=1.0, neginf=-1.0).clamp(-1.0, 1.0)
        self._raw.copy_(clipped)
        self.targets_rad = torch.clamp(clipped * self.action_scale_rad, self.joint_lo, self.joint_hi)
        dt = max(float(self._env.step_dt), 1e-4)
        self.cmd_vel_rad_s = (self.targets_rad - self.prev_targets_rad) / dt
        self.phase_rad = (self.phase_rad + 2.0 * math.pi * V1_GAIT_HZ * float(self._env.step_dt)) % (2.0 * math.pi)
        # Update fast EMA of body-frame [vx, vy, wz] for immediate GAE credit assignment
        robot = self._entity
        inst = torch.cat([robot.data.root_link_lin_vel_b[:, :2], robot.data.root_link_ang_vel_b[:, 2:3]], dim=-1)
        inst = torch.nan_to_num(inst, nan=0.0, posinf=0.0, neginf=0.0)
        self.avg_vel_b.mul_(0.85).add_(inst, alpha=0.15)

    def apply_actions(self) -> None:
        self._entity.set_joint_position_target(self.targets_rad, joint_ids=self.joint_ids)

    def _build_frame(self) -> torch.Tensor:
        robot = self._entity
        q_meas = robot.data.joint_pos[:, self.joint_ids]
        dq_meas = robot.data.joint_vel[:, self.joint_ids]
        gyro = robot.data.root_link_ang_vel_b
        lin_vel_b = robot.data.root_link_lin_vel_b
        proj_grav = robot.data.projected_gravity_b  # [0, 0, -1] when upright!
        # Specific force in body frame (g units): (dv/dt)/g - proj_grav -> [0, 0, +1] upright!
        dt = float(self._env.step_dt)
        lin_acc_b = (lin_vel_b - self.prev_lin_vel_b) / max(dt, 1e-4)
        self.prev_lin_vel_b.copy_(lin_vel_b)
        accel_g = (lin_acc_b / 9.81 - proj_grav).clamp(-4.0, 4.0)

        if self.sensor_noise:
            q_meas = q_meas + torch.randn_like(q_meas) * 0.012        # ~0.7 deg 4th-wire ADC noise
            dq_meas = dq_meas + torch.randn_like(dq_meas) * 0.18      # ~10 deg/s velocity noise
            gyro = gyro + torch.randn_like(gyro) * 0.04
            accel_g = accel_g + torch.randn_like(accel_g) * 0.03
            proj_grav = proj_grav + torch.randn_like(proj_grav) * 0.015
            proj_grav = proj_grav / proj_grav.norm(dim=-1, keepdim=True).clamp_min(1e-6)

        # On 3-wire robots (no 4th-wire ADC), body_v1.c feeds commanded target & finite-difference step velocity.
        q = torch.where(self.three_wire_mask, self.targets_rad, q_meas)
        dq = torch.where(self.three_wire_mask, self.cmd_vel_rad_s, dq_meas)

        cmd = self._env.command_manager.get_command("twist")[:, :3]
        moving = (torch.norm(cmd[:, :2], dim=-1) + 0.12 * torch.abs(cmd[:, 2])) > 0.02
        ph_sin = torch.where(moving, torch.sin(self.phase_rad), torch.zeros_like(self.phase_rad)).unsqueeze(-1)
        ph_cos = torch.where(moving, torch.cos(self.phase_rad), torch.zeros_like(self.phase_rad)).unsqueeze(-1)
        frame = torch.cat([q, dq, gyro, accel_g, proj_grav, cmd, self._raw, ph_sin, ph_cos], dim=-1)
        return torch.nan_to_num(frame, nan=0.0, posinf=0.0, neginf=0.0)

    def observations(self) -> torch.Tensor:
        step = int(getattr(self._env, "common_step_counter", 0))
        if step != self.last_obs_step:
            frame = self._build_frame()
            self.history = torch.roll(self.history, shifts=1, dims=1)
            self.history[:, 0, :] = frame
            self.last_obs_step = step
        return self.history.reshape(self._env.num_envs, V1_OBS_SIZE)


def _v1_actor_obs(env) -> torch.Tensor:
    return env.action_manager.get_term("joints").observations()


def _v1_critic_priv(env) -> torch.Tensor:
    robot = env.scene["robot"]
    term = env.action_manager.get_term("joints")
    lin_vel_b = torch.nan_to_num(robot.data.root_link_lin_vel_b, nan=0.0)
    root_z = robot.data.root_link_pos_w[:, 2:3]
    contact = env.scene["feet_ground_contact"].data.found.float()
    foot_z = robot.data.site_pos_w[:, term.foot_site_ids, 2]
    return torch.nan_to_num(torch.cat([lin_vel_b, root_z, contact, foot_z], dim=-1), nan=0.0)


# =============================================================================
# V1 Reward & Termination Terms (Baseline-subtracted MicroDuck tracking!)
# =============================================================================
def _rew_track_twist(env) -> torch.Tensor:
    """Baseline-subtracted 3D twist tracking (adapted from Ainekio microduck_mdp.py).
    At any nonzero command, standing still earns EXACTLY 0.0 reward; any true motion
    toward the commanded velocity earns immediate positive gradient."""
    robot = env.scene["robot"].data
    cmd = env.command_manager.get_command("twist")[:, :3]
    term = env.action_manager.get_term("joints")
    actual = term.avg_vel_b  # smoothed [vx, vy, wz]
    widths = torch.tensor([0.10, 0.07, 0.45], dtype=torch.float32, device=env.device)

    err = ((actual - cmd) / widths).square()
    base = (cmd / widths).square()
    q_lin = 1.0 / (1.0 + err[:, :2].sum(-1))
    b_lin = 1.0 / (1.0 + base[:, :2].sum(-1))
    q_ang = 1.0 / (1.0 + err[:, 2])
    b_ang = 1.0 / (1.0 + base[:, 2])

    d_lin = q_lin - b_lin
    d_ang = q_ang - b_ang
    h_lin = (1.0 - b_lin).clamp_min(1e-5)
    h_ang = (1.0 - b_ang).clamp_min(1e-5)

    # Directed velocity projection (allow V1's natural +-45 deg diagonal half-cycle waddle!)
    lin_cmd_sq = cmd[:, :2].square().sum(-1).clamp_min(1e-6)
    lin_ratio = (actual[:, :2] * cmd[:, :2]).sum(-1) / lin_cmd_sq
    proj_v = lin_ratio.unsqueeze(-1) * cmd[:, :2]
    orth_sq = (actual[:, :2] - proj_v).square().sum(-1)
    orth_gate = torch.exp(-orth_sq / (0.065 ** 2))
    lin_prog = lin_ratio.clamp(-1.0, 1.0) * orth_gate * (b_lin < 0.96).float()

    ang_ratio = (actual[:, 2] * cmd[:, 2]) / cmd[:, 2].square().clamp_min(1e-6)
    ang_prog = ang_ratio.clamp(-1.0, 1.0) * (b_ang < 0.96).float()

    # Separate positive improvement on commanded axes from drift penalty on zero-commanded axes
    lin_moving = b_lin < 0.96
    ang_moving = b_ang < 0.96
    comp_lin = torch.where(
        lin_moving,
        torch.where(d_lin > 0.0, 0.55 * (d_lin / h_lin) + 0.45 * lin_prog.clamp_min(0.0), d_lin / h_lin.clamp_min(0.4)),
        0.38 * d_lin,
    )
    comp_ang = torch.where(
        ang_moving,
        torch.where(d_ang > 0.0, 0.55 * (d_ang / h_ang) + 0.45 * ang_prog.clamp_min(0.0), d_ang / h_ang.clamp_min(0.4)),
        0.38 * d_ang,
    )

    ang_gate = 0.45 + 0.55 * q_ang.clamp(0.0, 1.0)
    improvement = 1.5 * torch.where(comp_lin > 0.0, comp_lin * ang_gate, comp_lin) + 1.1 * comp_ang

    # Upright gate: cannot earn positive tracking while falling over
    grav = robot.projected_gravity_b
    upright = (-grav[:, 2]).clamp(0.0, 1.0) * torch.exp(-3.0 * grav[:, 0].square() - 4.0 * grav[:, 1].square())
    result = torch.where(improvement > 0.0, improvement * upright, improvement)

    env.extras["log"]["Tracking/linear_error_m_s"] = torch.norm(actual[:, :2] - cmd[:, :2], dim=-1).mean()
    env.extras["log"]["Tracking/yaw_error_rad_s"] = (actual[:, 2] - cmd[:, 2]).abs().mean()
    return torch.nan_to_num(result, nan=0.0, posinf=2.0, neginf=-2.0)


def _rew_upright(env) -> torch.Tensor:
    pg = env.scene["robot"].data.projected_gravity_b
    return torch.sum(pg[:, :2] ** 2, dim=-1).clamp(0.0, 2.0)


def _rew_base_height(env, min_z: float = 0.040) -> torch.Tensor:
    # Allow the full athletic spider walking stance (knee 25..45 deg -> root_z 44..56 mm)
    # without penalizing crouch; only penalize sagging below 40 mm belly clearance.
    z = env.scene["robot"].data.root_link_pos_w[:, 2]
    sag = torch.clamp(min_z - z, min=0.0)
    return (sag * sag).clamp(0.0, 0.01)


def _rew_base_stability(env) -> torch.Tensor:
    robot = env.scene["robot"]
    vz = robot.data.root_link_lin_vel_b[:, 2]
    ang_xy = robot.data.root_link_ang_vel_b[:, :2]
    return (0.4 * vz * vz + 0.04 * torch.sum(ang_xy * ang_xy, dim=-1)).clamp(0.0, 4.0)


def _rew_air_time(env) -> torch.Tensor:
    cmd = env.command_manager.get_command("twist")[:, :3]
    moving = (torch.norm(cmd[:, :2], dim=-1) + 0.12 * torch.abs(cmd[:, 2])) > 0.025
    sensor = env.scene["feet_ground_contact"].data
    first_contact = sensor.last_air_time > 0.0
    air = sensor.last_air_time.clamp(0.0, 0.40)
    # At 1.8 Hz, nominal swing duration is ~0.278 s; reward clean sustained swing phases > 0.10 s
    bonus = torch.sum((air - 0.10).clamp(min=0.0) * (sensor.found > 0).float() * first_contact.float(), dim=-1)
    return bonus * moving.float()


def _rew_foot_clearance(env, target_h: float = 0.024) -> torch.Tensor:
    cmd = env.command_manager.get_command("twist")[:, :3]
    moving = (torch.norm(cmd[:, :2], dim=-1) + 0.12 * torch.abs(cmd[:, 2])) > 0.025
    robot = env.scene["robot"]
    term = env.action_manager.get_term("joints")
    foot_z = robot.data.site_pos_w[:, term.foot_site_ids, 2]
    # Measure clearance above the lowest planted stance foot so flat, slope, and wave terrains match!
    ground_z = torch.min(foot_z, dim=-1, keepdim=True).values
    rel_z = (foot_z - ground_z).clamp(0.0, 0.055)
    # V1_LEGS = (FR=0, RR=1, FL=2, RL=3): Pair A (FR, RL) swings when sin(ph)>0; Pair B (RR, FL) when sin(ph)<0
    s = torch.sin(term.phase_rad)
    w_a = torch.clamp(s, min=0.0)
    w_b = torch.clamp(-s, min=0.0)
    swing_w = torch.stack([w_a, w_b, w_b, w_a], dim=-1)
    desired_h = target_h * swing_w
    clearance_err = torch.clamp(desired_h - rel_z, min=0.0) / target_h
    achieved = (1.0 - clearance_err.square()).clamp(0.0, 1.0)
    return (torch.sum(achieved * swing_w, dim=-1) / (torch.sum(swing_w, dim=-1) + 1e-4)) * moving.float()


def _rew_cpg_stride_guide(env) -> torch.Tensor:
    """Kinematic CPG diagonal-trot prior that establishes V1's athletic spider lever arm
    (+28 deg stance knees -> 49.2 mm hip radius, +66 deg swing knee lift -> ~26 mm foot clearance)
    and full-amplitude phase-locked hip sweeps without capping top speed or rough-terrain adaptation."""
    cmd = env.command_manager.get_command("twist")[:, :3]
    moving = (torch.norm(cmd[:, :2], dim=-1) + 0.12 * torch.abs(cmd[:, 2])) > 0.025
    robot = env.scene["robot"]
    term = env.action_manager.get_term("joints")
    q = robot.data.joint_pos[:, term.joint_ids]

    s = torch.sin(term.phase_rad)
    c = torch.cos(term.phase_rad)
    w_a = torch.clamp(s, min=0.0)
    w_b = torch.clamp(-s, min=0.0)

    # V1_JOINTS[4:8] = [R4(RR), R3(FR), L3(FL), L4(RL)] -> [Pair B, Pair A, Pair B, Pair A]
    knee_swing_w = torch.stack([w_b, w_a, w_b, w_a], dim=-1)
    cmd_norm = (
        torch.norm(cmd[:, :2] / torch.tensor([0.16, 0.11], device=env.device), dim=-1)
        + torch.abs(cmd[:, 2]) / 1.4
    ).clamp(0.0, 1.0)
    lift_rad = math.radians(V1_SWING_LIFT_DEG) * (0.55 + 0.45 * cmd_norm)
    q_knee_ref = math.radians(V1_STANCE_KNEE_DEG) + lift_rad.unsqueeze(-1) * knee_swing_w

    # V1_JOINTS[0:4] = [R1(FR), R2(RR), L1(FL), L2(RL)].
    # At knee=28 deg & f=1.8 Hz: 4*f*(dx/dhip) = 0.246 m/(s*rad), crab signs [+1,-1,-1,+1], yaw signs [+1,+1,-1,-1].
    crab_sign = torch.tensor([1.0, -1.0, -1.0, 1.0], device=env.device)
    yaw_sign = torch.tensor([1.0, 1.0, -1.0, -1.0], device=env.device)
    hip_amp = (
        (cmd[:, 0:1] / 0.246)
        + (cmd[:, 1:2] / 0.246) * crab_sign
        + (cmd[:, 2:3] / 3.17) * yaw_sign
    ).clamp(-0.76, 0.76)
    # Pair A (FR=0, RL=3) swings forward (-cos ph) while sin(ph)>0; Pair B (RR=1, FL=2) is +cos ph
    hip_wave = torch.stack([-c, c, c, -c], dim=-1)
    q_hip_ref = hip_amp * hip_wave

    err_knee = (q[:, 4:8] - q_knee_ref) / 0.22
    err_hip = (q[:, 0:4] - q_hip_ref) / 0.32
    guide = 0.55 * torch.exp(-torch.mean(err_knee.square(), dim=-1)) + 0.45 * torch.exp(
        -torch.mean(err_hip.square(), dim=-1)
    )
    return guide * moving.float()


def _rew_inward_knee_tuck(env) -> torch.Tensor:
    """Prevent V1's inward-curved lower blades from collapsing toward the -15 deg inward stop
    (where horizontal hip stride radius shrinks from 49.2 mm down to 9.5 mm) during walking."""
    cmd = env.command_manager.get_command("twist")[:, :3]
    moving = (torch.norm(cmd[:, :2], dim=-1) + 0.12 * torch.abs(cmd[:, 2])) > 0.025
    robot = env.scene["robot"]
    term = env.action_manager.get_term("joints")
    q_knees = robot.data.joint_pos[:, term.joint_ids[4:8]]
    min_rad = torch.where(moving, math.radians(15.0), math.radians(-2.0)).unsqueeze(-1)
    tuck = torch.clamp(min_rad - q_knees, min=0.0)
    return torch.sum(tuck * tuck, dim=-1).clamp(0.0, 4.0)


def _rew_diagonal_trot(env) -> torch.Tensor:
    cmd = env.command_manager.get_command("twist")[:, :3]
    moving = (torch.norm(cmd[:, :2], dim=-1) + 0.12 * torch.abs(cmd[:, 2])) > 0.025
    # V1_LEGS = (FR=0, RR=1, FL=2, RL=3). Phase-locked diagonal trot:
    #   sin(ph) > 0: Pair A (FR, RL) swings (airborne) while Pair B (RR, FL) stances (contact)
    #   sin(ph) < 0: Pair B (RR, FL) swings (airborne) while Pair A (FR, RL) stances (contact)
    term = env.action_manager.get_term("joints")
    s = torch.sin(term.phase_rad)
    c = (env.scene["feet_ground_contact"].data.found > 0).float()
    a_swing_b_stance = (1.0 - c[:, 0]) * (1.0 - c[:, 3]) * c[:, 1] * c[:, 2]
    b_swing_a_stance = (1.0 - c[:, 1]) * (1.0 - c[:, 2]) * c[:, 0] * c[:, 3]
    sync = torch.where(s > 0.15, a_swing_b_stance, torch.where(s < -0.15, b_swing_a_stance, torch.zeros_like(s)))
    return sync * moving.float()


def _rew_foot_slip(env) -> torch.Tensor:
    robot = env.scene["robot"]
    term = env.action_manager.get_term("joints")
    in_contact = (env.scene["feet_ground_contact"].data.found > 0).float()
    vxy = torch.norm(robot.data.site_lin_vel_w[:, term.foot_site_ids, :2], dim=-1)
    return torch.sum(in_contact * vxy.clamp(0.0, 1.0), dim=-1)


def _rew_stand_still(env) -> torch.Tensor:
    cmd = env.command_manager.get_command("twist")[:, :3]
    still = (torch.norm(cmd[:, :2], dim=-1) + 0.12 * torch.abs(cmd[:, 2])) < 0.025
    robot = env.scene["robot"]
    term = env.action_manager.get_term("joints")
    q = robot.data.joint_pos[:, term.joint_ids]
    dq = robot.data.joint_vel[:, term.joint_ids]
    act = term.raw_action
    prev = term.prev_action
    # Target the stable outward-splayed spider stance (+26 deg knees, z=55.2 mm) rather than 0 deg
    # so walk<->stand never crosses V1's unstable +10.5 deg (57.8 mm) geometric vaulting ridge!
    q_ref = torch.tensor([0.0] * 4 + [math.radians(26.0)] * 4, dtype=torch.float32, device=env.device)
    act_ref = torch.tensor([0.0] * 4 + [26.0 / V1_ACTION_SCALE_DEG[1]] * 4, dtype=torch.float32, device=env.device)
    c = (env.scene["feet_ground_contact"].data.found > 0).float()
    unplanted = (4.0 - c.sum(-1)).clamp_min(0.0) * 0.35
    cost = (
        1.4 * torch.mean((act - act_ref) ** 2, dim=-1)
        + 2.5 * torch.mean((act - prev) ** 2, dim=-1)
        + 1.0 * torch.mean((q - q_ref) ** 2, dim=-1)
        + 0.08 * torch.mean(dq * dq, dim=-1)
        + unplanted
    )
    return cost.clamp(0.0, 5.0) * still.float()


def _rew_stand_funnel(env) -> torch.Tensor:
    """Positive additive stand funnel around the stable +26 deg spider stance (z=55.2 mm) so
    dead-calm 4-foot standing matches walking's positive reward scale without crossing the +10.5 deg ridge."""
    cmd = env.command_manager.get_command("twist")[:, :3]
    still = ((torch.norm(cmd[:, :2], dim=-1) + 0.12 * torch.abs(cmd[:, 2])) < 0.025).float()
    robot = env.scene["robot"].data
    term = env.action_manager.get_term("joints")
    q = robot.joint_pos[:, term.joint_ids]
    dq = robot.joint_vel[:, term.joint_ids]
    z = robot.root_link_pos_w[:, 2]
    c = (env.scene["feet_ground_contact"].data.found > 0).float()
    grav = robot.projected_gravity_b
    upright = (-grav[:, 2]).clamp(0.0, 1.0) * torch.exp(-3.5 * grav[:, :2].square().sum(-1))

    q_ref = torch.tensor([0.0] * 4 + [math.radians(26.0)] * 4, dtype=torch.float32, device=env.device)
    act_ref = torch.tensor([0.0] * 4 + [26.0 / V1_ACTION_SCALE_DEG[1]] * 4, dtype=torch.float32, device=env.device)

    r_plant = 0.35 * (c.sum(-1) / 4.0) + 0.65 * (c.sum(-1) >= 3.5).float()
    dq_rms = torch.sqrt(dq.square().mean(-1) + 1e-6)
    act_rms = torch.sqrt((term.raw_action - act_ref).square().mean(-1) + 1e-6)
    dact_rms = torch.sqrt((term.raw_action - term.prev_action).square().mean(-1) + 1e-6)
    vel_sq = robot.root_link_lin_vel_b[:, :2].square().sum(-1) + 0.25 * robot.root_link_ang_vel_b[:, 2].square()

    r_dq = 0.45 * (1.0 - dq_rms / 6.0).clamp(0.0, 1.0) + 0.55 * torch.exp(-(dq_rms / 0.30).square())
    r_act = 0.45 * (1.0 - act_rms / 0.5).clamp(0.0, 1.0) + 0.55 * torch.exp(-(act_rms / 0.08).square())
    r_dact = 0.40 * (1.0 - dact_rms / 0.35).clamp(0.0, 1.0) + 0.60 * torch.exp(-(dact_rms / 0.018).square())
    r_vel = torch.exp(-vel_sq / 0.008)
    r_z = torch.exp(-((z - 0.0552) / 0.009).square())
    r_q = torch.exp(-((q - q_ref).square().mean(-1) / 0.03))
    return (0.18 * r_plant + 0.22 * r_dq + 0.20 * r_act + 0.22 * r_dact + 0.10 * r_vel + 0.04 * r_z + 0.04 * r_q) * upright * still


def _rew_action_rate(env) -> torch.Tensor:
    """2nd-order action jerk smoothness (ported from microduck_mdp.py & v3_microduck.py):
    penalizes 25 Hz bang-bang chatter 2350x more than smooth 1.8 Hz full-amplitude strides."""
    term = env.action_manager.get_term("joints")
    d1 = torch.mean((term.raw_action - term.prev_action) ** 2, dim=-1)
    d2 = torch.mean((term.raw_action - 2.0 * term.prev_action + term.prev2_action) ** 2, dim=-1)
    return (0.15 * d1 + 0.85 * d2).clamp(0.0, 6.0)


def _rew_joint_limit_margin(env) -> torch.Tensor:
    robot = env.scene["robot"]
    term = env.action_manager.get_term("joints")
    q = robot.data.joint_pos[:, term.joint_ids]
    margin = 0.05  # ~2.9 deg buffer from hard stops so full +-42 deg hip strides stay penalty-free
    over_hi = torch.clamp(q - (term.joint_hi - margin), min=0.0)
    over_lo = torch.clamp((term.joint_lo + margin) - q, min=0.0)
    return torch.sum(over_hi + over_lo, dim=-1).clamp(0.0, 4.0)


def _term_flipped_or_collapsed(env) -> torch.Tensor:
    robot = env.scene["robot"]
    pg_z = robot.data.projected_gravity_b[:, 2]
    z = robot.data.root_link_pos_w[:, 2]
    bad_nan = ~torch.isfinite(z) | ~torch.isfinite(pg_z)
    # Upright pg_z is -1.0; flipped past ~65 deg is > -0.42; collapsed belly is z < 0.026 m
    return bad_nan | (pg_z > -0.42) | (z < 0.026)


def _reset_v1_base(env, env_ids):
    """Spawn V1 on its feet at default_root_state height (not MicroDuck biped's 0.125 m Z!)."""
    from mjlab.utils.lab_api.math import quat_from_euler_xyz, quat_mul

    ids = torch.arange(env.num_envs, device=env.device) if env_ids is None else env_ids
    if len(ids) == 0:
        return
    robot = env.scene["robot"]
    root = robot.data.default_root_state[ids].clone()
    root[:, :3] += env.scene.env_origins[ids]
    angles = torch.rand((len(ids), 3), device=env.device) * 2.0 - 1.0
    angles[:, :2] *= math.radians(4.0)
    angles[:, 2] *= math.pi
    root[:, 3:7] = quat_mul(root[:, 3:7], quat_from_euler_xyz(*angles.unbind(-1)))
    robot.write_root_state_to_sim(root, env_ids=ids)


def _reset_v1_joints(env, env_ids):
    """Reset episodes across both firmware standing neutral (0 deg, 30% of envs) and
    athletic spider crouch (+28 deg knees, 70% of envs) so stand->walk entry is seamless."""
    ids = torch.arange(env.num_envs, device=env.device) if env_ids is None else env_ids
    if len(ids) == 0:
        return
    robot = env.scene["robot"]
    term = env.action_manager.get_term("joints")
    n = len(ids)
    from_stand = torch.rand((n, 1), device=env.device) < 0.30
    base_knees = torch.where(from_stand, torch.zeros((n, 4), device=env.device), torch.full((n, 4), math.radians(V1_STANCE_KNEE_DEG), device=env.device))
    hip_jitter = (torch.rand((n, 4), device=env.device) * 2.0 - 1.0) * math.radians(8.0)
    knee_jitter = (torch.rand((n, 4), device=env.device) * 2.0 - 1.0) * math.radians(6.0)
    q = torch.cat([hip_jitter, (base_knees + knee_jitter).clamp(V1_KNEE_LIMITS_RAD[0], V1_KNEE_LIMITS_RAD[1])], dim=-1)
    dq = torch.zeros_like(q)
    robot.write_joint_state_to_sim(q, dq, joint_ids=term.joint_ids, env_ids=ids)


def _randomize_v1_actuators(env, env_ids):
    ids = torch.arange(env.num_envs, device=env.device) if env_ids is None else env_ids
    if len(ids) == 0:
        return
    robot = env.scene["robot"]
    act = robot.actuators[0]
    if not hasattr(act, "effort_scale") or act.effort_scale is None:
        act.effort_scale = torch.ones((env.num_envs, 8), dtype=torch.float32, device=env.device)
    act.effort_scale[ids] = 0.80 + 0.30 * torch.rand((len(ids), 8), device=env.device)


def _push_v1_robot(env, env_ids):
    ids = torch.arange(env.num_envs, device=env.device) if env_ids is None else env_ids
    if len(ids) == 0:
        return
    robot = env.scene["robot"]
    vel = robot.data.root_link_vel_w[ids].clone()
    vel[:, 0:2] += (torch.rand((len(ids), 2), device=env.device) * 2.0 - 1.0) * 0.14
    vel[:, 5] += (torch.rand((len(ids),), device=env.device) * 2.0 - 1.0) * 0.6
    robot.write_root_link_velocity_to_sim(vel, env_ids=ids)


from mjlab_microduck.tasks import mdp as microduck_mdp


class V1VelocityCommand(microduck_mdp.VelocityCommandCommandOnly):
    """Samples exact standing, pure forward/backward (no 0.30 clamp!), pure crab, pure turn, and 3D twists."""

    def _resample_command(self, env_ids: torch.Tensor) -> None:
        super()._resample_command(env_ids)
        if len(env_ids) == 0:
            return
        dev = self.device
        u = torch.rand(len(env_ids), device=dev)
        stand_m = u < 0.22
        axial_x_m = (u >= 0.22) & (u < 0.48)
        axial_y_m = (u >= 0.48) & (u < 0.62)
        turn_m = (u >= 0.62) & (u < 0.77)

        s_ids = env_ids[stand_m]
        if len(s_ids) > 0:
            self.is_standing_env[s_ids] = True
            self.vel_command_b[s_ids] = 0.0
            self.vel_command_w[s_ids] = 0.0

        for mask, axis, rng, min_abs in (
            (axial_x_m, 0, self.cfg.ranges.lin_vel_x, 0.07),
            (axial_y_m, 1, self.cfg.ranges.lin_vel_y, 0.06),
            (turn_m, 2, self.cfg.ranges.ang_vel_z, 0.60),
        ):
            b_ids = env_ids[mask]
            if len(b_ids) > 0:
                self.is_standing_env[b_ids] = False
                self.vel_command_b[b_ids] = 0.0
                vals = torch.empty(len(b_ids), device=dev).uniform_(rng[0], rng[1])
                small = vals.abs() < min_abs
                if torch.any(small):
                    signs = torch.where(torch.rand(int(small.sum()), device=dev) < 0.5, -1.0, 1.0)
                    vals[small] = signs * min_abs
                self.vel_command_b[b_ids, axis] = vals
                self.vel_command_w[b_ids] = self.vel_command_b[b_ids]


@dataclass(kw_only=True)
class V1VelocityCommandCfg(microduck_mdp.VelocityCommandCommandOnlyCfg):
    def build(self, env: ManagerBasedRlEnv) -> V1VelocityCommand:
        return V1VelocityCommand(self, env)


def make_v1_env_cfg(
    num_envs: int = 2048,
    *,
    play: bool = False,
    rough: bool = True,
    three_wire_dropout_prob: float | None = None,
):
    """Build the mjlab ManagerBasedRlEnvCfg for the V1 8-servo P4 robot."""
    geo = load_v1_geometry()
    stand_z = float(geo["standing_root_height_mm"]) * 1e-3
    xml = ET.fromstring(build_v1_xml(geo, include_floor=False))
    # Strip actuator & option so mjlab EntityCfg + SimulationCfg own them cleanly.
    act_el = xml.find("actuator")
    if act_el is not None:
        xml.remove(act_el)
    opt_el = xml.find("option")
    if opt_el is not None:
        xml.remove(opt_el)
    sens_el = xml.find("sensor")
    if sens_el is not None:
        xml.remove(sens_el)
    for geom in xml.iter("geom"):
        geom.set("group", "1")
    foot_geoms = tuple(f"{leg}_foot_geom" for leg in V1_LEGS)
    for gname in foot_geoms:
        g = xml.find(f".//geom[@name='{gname}']")
        if g is not None:
            g.set("priority", "1")
    spec_xml = ET.tostring(xml, encoding="unicode")

    cfg = make_microduck_velocity_env_cfg(play=play, rough=False)
    # 10 ms command delay = 5 physics substeps at 500 Hz (realistic PCA9685 50 Hz hold)
    lag = 5
    cfg.scene.entities = {
        "robot": EntityCfg(
            spec_fn=lambda: mujoco.MjSpec.from_string(spec_xml),
            init_state=EntityCfg.InitialStateCfg(
                pos=(0.0, 0.0, stand_z + 0.002),
                # Seed neutral athletic stance (knees at +28 deg -> 31 mm hip stride radius!)
                joint_pos={j: (math.radians(28.0) if j.endswith("_knee") else 0.0) for j in V1_JOINTS},
            ),
            articulation=EntityArticulationInfoCfg(
                actuators=(
                    MG90SActuatorCfg(
                        target_names_expr=V1_JOINTS,
                        stiffness=2.0,
                        damping=0.035,
                        effort_limit=0.18,
                        speed_rad_s=10.47,  # Full MG90S 600 deg/s speed!
                        delay_min_lag=lag,
                        delay_max_lag=lag,
                    ),
                )
            ),
        )
    }
    cfg.scene.sensors = (
        ContactSensorCfg(
            name="feet_ground_contact",
            primary=ContactMatch(
                mode="geom",
                pattern=foot_geoms,
                entity="robot",
            ),
            secondary=ContactMatch(mode="body", pattern="terrain"),
            fields=("found", "force"),
            reduce="netforce",
            num_slots=1,
            track_air_time=True,
        ),
    )
    cfg.scene.num_envs = num_envs
    if rough and not play:
        cfg.scene.terrain.terrain_type = "generator"
        cfg.scene.terrain.max_init_terrain_level = 1
        cfg.scene.terrain.terrain_generator = TerrainGeneratorCfg(
            size=(6.0, 6.0),
            border_width=10.0,
            num_rows=4,
            num_cols=4,
            add_lights=False,
            curriculum=False,
            sub_terrains={
                "flat": terrain_gen.BoxFlatTerrainCfg(proportion=0.65),
                "slope": LearningSlopeCfg(
                    proportion=0.20,
                    slope_range=(0.0, math.tan(math.radians(5.0))),
                    platform_width=0.6,
                    vertical_scale=0.001,
                ),
                "waves": LearningWaveCfg(
                    proportion=0.15,
                    amplitude_range=(0.002, 0.008),
                    num_waves=3,
                    horizontal_scale=0.10,
                    vertical_scale=0.001,
                ),
            },
        )
    else:
        cfg.scene.terrain.terrain_type = "plane"
        cfg.scene.terrain.terrain_generator = None

    dropout_prob = (
        (0.0 if play else V1_THREE_WIRE_DROPOUT_PROB)
        if three_wire_dropout_prob is None
        else float(three_wire_dropout_prob)
    )
    cfg.viewer.body_name = "torso"
    cfg.actions = {
        "joints": V1JointActionCfg(
            entity_name="robot",
            hip_scale_deg=V1_ACTION_SCALE_DEG[0],
            knee_scale_deg=V1_ACTION_SCALE_DEG[1],
            sensor_noise=not play,
            three_wire_dropout_prob=dropout_prob,
        )
    }
    cfg.observations = {
        "actor": ObservationGroupCfg(
            terms={"proprio": ObservationTermCfg(func=_v1_actor_obs)},
            concatenate_terms=True,
            enable_corruption=False,
        ),
        "critic": ObservationGroupCfg(
            terms={
                "proprio": ObservationTermCfg(func=_v1_actor_obs),
                "priv": ObservationTermCfg(func=_v1_critic_priv),
            },
            concatenate_terms=True,
            enable_corruption=False,
        ),
    }

    twist = cfg.commands["twist"]
    twist.heading_command = False
    twist.ranges.heading = None
    twist.rel_heading_envs = 0.0
    twist.rel_standing_envs = 0.22
    twist.rel_forward_envs = 0.0
    twist.ranges.lin_vel_x = (-0.24, 0.26)
    twist.ranges.lin_vel_y = (-0.15, 0.15)
    twist.ranges.ang_vel_z = (-1.9, 1.9)
    cfg.commands = {"twist": V1VelocityCommandCfg(**vars(twist))}

    # Events & domain randomization
    mass_dr = deepcopy(cfg.events["randomize_mass_inertia"])
    com_dr = deepcopy(cfg.events["randomize_com"])
    fric_dr = deepcopy(cfg.events["foot_friction"])
    cfg.events = {
        "reset_base": EventTermCfg(func=_reset_v1_base, mode="reset"),
        "reset_robot_joints": EventTermCfg(func=_reset_v1_joints, mode="reset"),
        "mg90s_force_fields": EventTermCfg(func=mg90s_force_fields, mode="startup"),
    }
    if not play:
        mass_dr.params["asset_cfg"].body_names = (".*",)
        mass_dr.params["alpha_range"] = (-0.14, 0.14)
        com_dr.params["asset_cfg"].body_names = ("torso",)
        com_dr.params["ranges"] = {0: (-0.012, 0.012), 1: (-0.008, 0.008), 2: (-0.005, 0.005)}
        fric_dr.params["asset_cfg"] = SceneEntityCfg("robot", geom_names=foot_geoms)
        fric_dr.params["ranges"] = (0.50, 1.35)
        cfg.events["randomize_mass_inertia"] = mass_dr
        cfg.events["randomize_com"] = com_dr
        cfg.events["foot_friction"] = fric_dr
        cfg.events["randomize_actuators"] = EventTermCfg(func=_randomize_v1_actuators, mode="reset")
        cfg.events["push_robot"] = EventTermCfg(
            func=_push_v1_robot, mode="interval", interval_range_s=(3.5, 6.5)
        )

    cfg.rewards = {
        "track_twist": RewardTermCfg(func=_rew_track_twist, weight=5.5),
        "upright": RewardTermCfg(func=_rew_upright, weight=-2.0),
        "base_height": RewardTermCfg(func=_rew_base_height, weight=-10.0, params={"min_z": 0.040}),
        "base_stability": RewardTermCfg(func=_rew_base_stability, weight=-0.20),
        "cpg_stride_guide": RewardTermCfg(func=_rew_cpg_stride_guide, weight=2.4),
        "inward_knee_tuck": RewardTermCfg(func=_rew_inward_knee_tuck, weight=-5.5),
        "air_time": RewardTermCfg(func=_rew_air_time, weight=1.6),
        "foot_clearance": RewardTermCfg(func=_rew_foot_clearance, weight=2.5),
        "diagonal_trot": RewardTermCfg(func=_rew_diagonal_trot, weight=1.5),
        "foot_slip": RewardTermCfg(func=_rew_foot_slip, weight=-0.35),
        "stand_still": RewardTermCfg(func=_rew_stand_still, weight=-2.2),
        "stand_funnel": RewardTermCfg(func=_rew_stand_funnel, weight=6.0),
        "action_rate": RewardTermCfg(func=_rew_action_rate, weight=-0.28),
        "joint_limits": RewardTermCfg(func=_rew_joint_limit_margin, weight=-0.3),
    }

    cfg.curriculum = {}
    cfg.terminations = {
        "time_out": TerminationTermCfg(func=env_mdp.time_out, time_out=True),
        "fell_or_collapsed": TerminationTermCfg(func=_term_flipped_or_collapsed),
    }

    cfg.sim.mujoco.timestep = 0.002  # 500 Hz physics
    cfg.sim.mujoco.integrator = "implicitfast"
    cfg.sim.mujoco.solver = "newton"
    cfg.sim.mujoco.iterations = 20
    cfg.sim.nconmax = 64
    cfg.sim.njmax = 128
    cfg.decimation = 10  # 50 Hz control
    cfg.episode_length_s = 15.0
    return cfg


def train_v1_gait(
    directory: Path,
    *,
    iterations: int = 600,
    num_envs: int = 2048,
    device: str = "cuda:0",
    seed: int = 42,
    hidden_dims: tuple[int, int, int] = V1_DEFAULT_HIDDEN_DIMS,
    rough: bool = True,
    three_wire_dropout_prob: float = V1_THREE_WIRE_DROPOUT_PROB,
    resume: Path | None = None,
) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    save_json(directory / "progress.json", {"state": "starting", "iterations": iterations, "steps": 0})
    env = None
    try:
        cfg = make_v1_env_cfg(
            num_envs=num_envs,
            play=False,
            rough=rough,
            three_wire_dropout_prob=three_wire_dropout_prob,
        )
        cfg.seed = seed
        if cfg.scene.terrain.terrain_generator is not None:
            cfg.scene.terrain.terrain_generator.seed = seed

        polish = resume is not None
        agent = deepcopy(MicroduckRlCfg)
        agent.logger = "tensorboard"
        agent.experiment_name = "ainekio_v1_microduck"
        agent.upload_model = False
        agent.actor.hidden_dims = tuple(int(d) for d in hidden_dims)
        agent.critic.hidden_dims = (256, 128, 64)
        agent.actor.distribution_cfg = {
            "class_name": "gateway.neural_gait.microduck_policy:FootGaussianDistribution",
            "init_std": 0.65,
            "std_type": "log",
        }
        agent.algorithm.entropy_coef = 0.001 if polish else 0.003
        agent.algorithm.learning_rate = 1.5e-4 if polish else 1.0e-3
        agent.algorithm.desired_kl = 0.006 if polish else 0.01
        agent.algorithm.symmetry_cfg = {
            "use_data_augmentation": True,
            "use_mirror_loss": True,
            "mirror_loss_coeff": 2.0,
            "data_augmentation_func": "gateway.neural_gait.v1_microduck:v1_symmetry_augmentation",
        }
        agent.save_interval = max(1, iterations // 5)

        geo = load_v1_geometry()
        manifest = {
            "kind": "v1-microduck-mjlab",
            "model": "v1-8servo",
            "geometry_id": geo["geometry_id"],
            "mass_kg": geo["mass_kg"],
            "mass_measured": geo["mass_measured"],
            "schema": V1_SCHEMA,
            "gait_hz": V1_GAIT_HZ,
            "action": "normalized-joint-deg-v1",
            "action_scale_deg": list(V1_ACTION_SCALE_DEG),
            "actor_hidden_dims": list(hidden_dims),
            "three_wire_dropout_prob": float(three_wire_dropout_prob),
            "num_envs": num_envs,
            "iterations": iterations,
            "seed": seed,
            "device": device,
            "physical_qualified": False,
        }
        save_json(directory / "manifest.json", manifest)

        env = ManagerBasedRlEnv(cfg, device=device)
        wrapped = RslRlVecEnvWrapper(env, clip_actions=1.0)
        runner = AinekioOnPolicyRunner(wrapped, asdict(agent), str(directory / "learner"), device)

        def _symmetrize_normalizers():
            op, os_, cp, cs, _ = _get_v1_mirror_tensors(torch.device(device))
            for norm, perm, sign in (
                (getattr(runner.alg.actor, "obs_normalizer", None), op, os_),
                (getattr(runner.alg.critic, "obs_normalizer", None), cp, cs),
            ):
                if norm is not None and hasattr(norm, "_mean") and hasattr(norm, "_std"):
                    with torch.no_grad():
                        m = norm._mean.data
                        norm._mean.data.copy_(0.5 * (m + m[..., perm] * sign))
                        if hasattr(norm, "_var"):
                            v = norm._var.data
                            norm._var.data.copy_(0.5 * (v + v[..., perm]))
                            eps = float(getattr(norm, "eps", 1e-2))
                            norm._std.data.copy_(torch.sqrt((norm._var.data + eps).clamp_min(1e-8)))
                        else:
                            s = norm._std.data
                            norm._std.data.copy_(0.5 * (s + s[..., perm]))

        if resume is not None:
            runner.load(
                str(resume),
                load_cfg={"actor": True, "critic": True, "optimizer": False, "iteration": False, "rnd": False},
                map_location=device,
            )
            _symmetrize_normalizers()
            dist = getattr(runner.alg.actor, "distribution", None)
            if dist is not None and hasattr(dist, "log_std_param"):
                dist.log_std_param.data.clamp_(max=-1.75)

            # Calibrate critic to the updated stand_funnel reward scale before actor updates (matches v3_microduck.py)
            actor = runner.alg.actor
            critic = runner.alg.critic
            actor.obs_normalizer.eval()
            critic.obs_normalizer.eval()
            c_opt = torch.optim.AdamW(critic.mlp.parameters(), lr=1.2e-3, weight_decay=1e-5)
            gamma = float(getattr(runner.alg, "gamma", 0.99))
            wrapped.reset()
            c_obs_l, nc_obs_l, rew_l, done_l, to_l = [], [], [], [], []
            try:
                with torch.no_grad():
                    for _ in range(140):
                        otd = wrapped.get_observations()
                        an = actor.obs_normalizer(otd["actor"])
                        cn = critic.obs_normalizer(otd["critic"])
                        act = actor.mlp(an).clamp(-8.0, 8.0).tanh()
                        notd, rw, dn, ext = wrapped.step(act)
                        ncn = critic.obs_normalizer(notd["critic"])
                        tos = ext.get("time_outs", torch.zeros_like(dn, dtype=torch.bool))
                        c_obs_l.append(cn.detach())
                        nc_obs_l.append(ncn.detach())
                        rew_l.append(rw.to(torch.float32).detach())
                        done_l.append((dn > 0).to(torch.float32).detach())
                        to_l.append(tos.to(torch.float32).detach())
                c_all = torch.cat(c_obs_l, dim=0)
                n_c = c_all.shape[0]
                for sw in range(4):
                    with torch.no_grad():
                        r_ret = critic.mlp(nc_obs_l[-1]).squeeze(-1) if sw > 0 else torch.zeros_like(rew_l[-1])
                        rets = [None] * len(rew_l)
                        for t_idx in range(len(rew_l) - 1, -1, -1):
                            vb = critic.mlp(nc_obs_l[t_idx]).squeeze(-1) if sw > 0 else torch.zeros_like(r_ret)
                            cont = torch.where(done_l[t_idx] > 0.5, to_l[t_idx] * vb, r_ret)
                            r_ret = rew_l[t_idx] + gamma * cont
                            rets[t_idx] = r_ret
                    ret_all = torch.cat(rets, dim=0).unsqueeze(-1)
                    for _ in range(4):
                        perm = torch.randperm(n_c, device=device)
                        for st in range(0, n_c, 4096):
                            idx = perm[st : st + 4096]
                            loss = (critic.mlp(c_all[idx]) - ret_all[idx]).square().mean()
                            c_opt.zero_grad()
                            loss.backward()
                            torch.nn.utils.clip_grad_norm_(critic.mlp.parameters(), 2.0)
                            c_opt.step()
            finally:
                actor.obs_normalizer.train(True)
                critic.obs_normalizer.train(True)
            wrapped.reset()
            runner.alg.optimizer.state.clear()

        original_log = runner.logger.log

        def _progress(**values):
            original_log(**values)
            completed = values["it"] - values["start_it"] + 1
            save_json(
                directory / "progress.json",
                {
                    "state": "training",
                    "iterations": completed,
                    "total_iterations": iterations,
                    "steps": completed * num_envs * agent.num_steps_per_env,
                },
            )

        runner.logger.log = _progress
        runner.learn(iterations, init_at_random_ep_len=True)
        _symmetrize_normalizers()
        runner.save(str(directory / "learner.pt"))

        onnx_path = directory / "policy.onnx"
        runner.export_policy_to_onnx(str(directory), "policy.onnx")
        from mjlab.rl.exporter_utils import attach_metadata_to_onnx

        attach_metadata_to_onnx(
            str(onnx_path),
            {
                "ainekio_model": "v1-8servo",
                "ainekio_geometry_id": geo["geometry_id"],
                "ainekio_schema": V1_SCHEMA,
                "ainekio_gait_hz": str(V1_GAIT_HZ),
                "ainekio_action": "normalized-joint-deg-v1",
                "ainekio_action_scale_deg": json.dumps(list(V1_ACTION_SCALE_DEG)),
                "ainekio_three_wire_dropout_prob": str(float(three_wire_dropout_prob)),
                "checkpoint_sha256": hashlib.sha256((directory / "learner.pt").read_bytes()).hexdigest(),
            },
        )
        steps = iterations * num_envs * agent.num_steps_per_env
        save_json(
            directory / "progress.json",
            {"state": "complete", "iterations": iterations, "steps": steps, "physical_qualified": False},
        )
        return onnx_path
    finally:
        if env is not None:
            env.close()


def _load_onnx_mlp_numpy(onnx_path: Path):
    """Load V1 MLP weights directly from ONNX protobuf in pure NumPy (avoids onnxruntime DRM probes)."""
    import onnx
    from onnx import numpy_helper

    m = onnx.load(str(onnx_path))
    inits = {i.name: numpy_helper.to_array(i) for i in m.graph.initializer}
    mean = inits["obs_normalizer._mean"].reshape(-1).astype(np.float32)
    std = None
    for name, arr in inits.items():
        if name != "obs_normalizer._mean" and arr.size == mean.size and arr.dtype == np.float32:
            if "Div" in name or "std" in name.lower():
                std = arr.reshape(-1).astype(np.float32)
                break
    if std is None:
        raise RuntimeError("Could not locate obs_normalizer std tensor in ONNX graph")
    specs = [
        ("mlp.0.weight", "mlp.0.bias", "elu"),
        ("mlp.2.weight", "mlp.2.bias", "elu"),
        ("mlp.4.weight", "mlp.4.bias", "elu"),
        ("mlp.6.weight", "mlp.6.bias", "tanh"),
    ]
    layers = [(inits[w].astype(np.float32), inits[b].astype(np.float32), act) for w, b, act in specs]

    def infer(obs_1d: np.ndarray) -> np.ndarray:
        h = (obs_1d.astype(np.float32) - mean) / std
        for w, b, act in layers:
            h = h @ w.T + b
            if act == "elu":
                h = np.where(h > 0.0, h, np.expm1(np.minimum(h, 0.0)))
            elif act == "tanh":
                h = np.tanh(h)
        return np.clip(h, -1.0, 1.0).astype(np.float32)

    return infer


def evaluate_v1_policy(onnx_path: Path, output_json: Path | None = None) -> dict:
    """Evaluate a trained V1 neural gait ONNX policy in standalone CPU MuJoCo."""
    geo = load_v1_geometry()
    model = mujoco.MjModel.from_xml_string(build_v1_xml(geo))
    infer_policy = _load_onnx_mlp_numpy(onnx_path)

    qpos_ids = [model.jnt_qposadr[mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, j)] for j in V1_JOINTS]
    qvel_ids = [model.jnt_dofadr[mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, j)] for j in V1_JOINTS]
    foot_sids = [mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_SITE, f"{leg}_foot") for leg in V1_LEGS]
    scale_rad = np.array([math.radians(V1_ACTION_SCALE_DEG[0])] * 4 + [math.radians(V1_ACTION_SCALE_DEG[1])] * 4, dtype=np.float32)
    lo_rad = np.array([V1_HIP_LIMITS_RAD[0]] * 4 + [V1_KNEE_LIMITS_RAD[0]] * 4, dtype=np.float32)
    hi_rad = np.array([V1_HIP_LIMITS_RAD[1]] * 4 + [V1_KNEE_LIMITS_RAD[1]] * 4, dtype=np.float32)

    scenarios = {
        "stand": (0.0, 0.0, 0.0),
        "walk_slow": (0.11, 0.0, 0.0),
        "walk_fwd": (0.16, 0.0, 0.0),
        "walk_fast": (0.20, 0.0, 0.0),
        "walk_run": (0.24, 0.0, 0.0),
        "walk_back": (-0.16, 0.0, 0.0),
        "turn_left": (0.0, 0.0, 1.5),
        "turn_right": (0.0, 0.0, -1.5),
        "crab_left": (0.0, 0.12, 0.0),
        "crab_right": (0.0, -0.12, 0.0),
    }
    def _run_scenarios(three_wire: bool) -> dict:
        out = {}
        for name, (vx_cmd, vy_cmd, wz_cmd) in scenarios.items():
            data = mujoco.MjData(model)
            mujoco.mj_forward(model, data)
            hist = np.zeros((V1_SAMPLES, V1_FEATURES), dtype=np.float32)
            prev_act = np.zeros(8, dtype=np.float32)
            cmd_q_rad = np.array([data.qpos[i] for i in qpos_ids], dtype=np.float32)
            cmd_dq_rad_s = np.zeros(8, dtype=np.float32)
            prev_vb = np.zeros(3, dtype=np.float32)
            vx_list, vy_list, wz_list, z_list, spd_list, clear_list = [], [], [], [], [], []
            q_trace = []
            survived = True
            steps = 250  # 5.0 seconds @ 50 Hz
            for step in range(steps):
                q = np.array([data.qpos[i] for i in qpos_ids], dtype=np.float32)
                dq = np.array([data.qvel[i] for i in qvel_ids], dtype=np.float32)
                q_obs = cmd_q_rad if three_wire else q
                dq_obs = cmd_dq_rad_s if three_wire else dq
                quat = data.qpos[3:7].astype(np.float64)
                w, x, y, z = quat
                R = np.array([
                    [1 - 2*(y*y + z*z), 2*(x*y - w*z), 2*(x*z + w*y)],
                    [2*(x*y + w*z), 1 - 2*(x*x + z*z), 2*(y*z - w*x)],
                    [2*(x*z - w*y), 2*(y*z + w*x), 1 - 2*(x*x + y*y)],
                ])
                vb = (R.T @ data.qvel[0:3]).astype(np.float32)
                gyro = (R.T @ data.qvel[3:6]).astype(np.float32)
                proj_grav = np.array([-2*(x*z - w*y), -2*(y*z + w*x), 1 - 2*(w*w + z*z)], dtype=np.float32)
                acc_g = np.clip(((vb - prev_vb) / 0.02) / 9.81 - proj_grav, -4.0, 4.0)
                prev_vb = vb.copy()
                cmd_mag = math.hypot(vx_cmd, vy_cmd) + 0.12 * abs(wz_cmd)
                if cmd_mag > 0.02:
                    ph = 2.0 * math.pi * V1_GAIT_HZ * (step * 0.02)
                    ph_vec = np.array([math.sin(ph), math.cos(ph)], dtype=np.float32)
                else:
                    ph_vec = np.zeros(2, dtype=np.float32)
                frame = np.concatenate([
                    q_obs,
                    dq_obs,
                    gyro,
                    acc_g,
                    proj_grav,
                    np.array([vx_cmd, vy_cmd, wz_cmd], dtype=np.float32),
                    prev_act,
                    ph_vec,
                ])
                hist = np.roll(hist, 1, axis=0)
                hist[0] = frame
                act = infer_policy(hist.reshape(V1_OBS_SIZE))
                prev_act = act
                ctrl = np.clip(act * scale_rad, lo_rad, hi_rad)
                cmd_dq_rad_s = ((ctrl - cmd_q_rad) / 0.02).astype(np.float32)
                cmd_q_rad = ctrl.astype(np.float32).copy()
                data.ctrl[:] = ctrl
                for _ in range(10):
                    # Enforce exact MG90S torque-velocity envelope matching training
                    jv = np.array([data.qvel[i] for i in qvel_ids], dtype=np.float64)
                    max_tau = 0.18
                    no_load = 10.47
                    for idx in range(8):
                        lo_f = -max_tau * max(0.0, 1.0 + jv[idx] / no_load)
                        hi_f = max_tau * max(0.0, 1.0 - jv[idx] / no_load)
                        model.actuator_forcerange[idx, 0] = lo_f
                        model.actuator_forcerange[idx, 1] = hi_f
                    mujoco.mj_step(model, data)
                if step >= 50:  # Measure steady-state after 1.0 s acceleration
                    vx_list.append(float(vb[0]))
                    vy_list.append(float(vb[1]))
                    wz_list.append(float(gyro[2]))
                    z_list.append(float(data.qpos[2] * 1e3))
                    spd_list.append(float(np.rad2deg(np.abs(dq)).max()))
                    fz = [float(data.site_xpos[s][2] * 1e3) for s in foot_sids]
                    clear_list.append(max(fz) - min(fz))
                    q_trace.append(np.rad2deg(q))
                if proj_grav[2] > -0.42 or data.qpos[2] < 0.026:
                    survived = False
                    break
            q_arr = np.asarray(q_trace, dtype=np.float32) if q_trace else np.zeros((1, 8), dtype=np.float32)
            mean_vx = float(np.mean(vx_list)) if vx_list else 0.0
            mean_vy = float(np.mean(vy_list)) if vy_list else 0.0
            lin_spd = math.hypot(mean_vx, mean_vy)
            out[name] = {
                "survived": survived,
                "cmd_vx_vy_wz": [vx_cmd, vy_cmd, wz_cmd],
                "achieved_vx_m_s": round(mean_vx, 4),
                "achieved_vy_m_s": round(mean_vy, 4),
                "achieved_wz_rad_s": round(float(np.mean(wz_list)) if wz_list else 0.0, 4),
                "stride_length_mm": round((lin_spd / V1_GAIT_HZ) * 1e3, 1),
                "hip_p2p_deg": round(float(np.mean(np.ptp(q_arr[:, :4], axis=0))), 1),
                "knee_p2p_deg": round(float(np.mean(np.ptp(q_arr[:, 4:], axis=0))), 1),
                "min_knee_deg": round(float(np.min(q_arr[:, 4:])), 1),
                "mean_root_z_mm": round(float(np.mean(z_list)) if z_list else 0.0, 2),
                "peak_joint_speed_deg_s": round(float(np.max(spd_list)) if spd_list else 0.0, 1),
                "mean_peak_foot_clearance_mm": round(float(np.mean(clear_list)) if clear_list else 0.0, 2),
            }
        return out

    results = _run_scenarios(False)
    results_3wire = _run_scenarios(True)
    report = {
        "model": "v1-8servo",
        "geometry_id": geo["geometry_id"],
        "gait_hz": V1_GAIT_HZ,
        "mass_kg": geo["mass_kg"],
        "mass_measured": geo["mass_measured"],
        "basis": "MuJoCo CPU simulation with MG90S torque-velocity envelope; not physical hardware qualification",
        "scenarios": results,
        "scenarios_3wire": results_3wire,
    }
    if output_json is not None:
        save_json(output_json, report)
    return report


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--directory", type=Path, required=True)
    p.add_argument("--iterations", type=int, default=600)
    p.add_argument("--num-envs", type=int, default=2048)
    p.add_argument("--device", default="cuda:0")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--three-wire-dropout", type=float, default=V1_THREE_WIRE_DROPOUT_PROB)
    p.add_argument("--flat-only", action="store_true")
    p.add_argument("--resume", type=Path, default=None)
    p.add_argument("--evaluate-only", action="store_true")
    args = p.parse_args()
    if args.evaluate_only:
        report = evaluate_v1_policy(args.directory / "policy.onnx", args.directory / "evaluation.json")
        print(json.dumps(report, indent=2))
        return
    onnx_path = train_v1_gait(
        args.directory,
        iterations=args.iterations,
        num_envs=args.num_envs,
        device=args.device,
        seed=args.seed,
        rough=not args.flat_only,
        three_wire_dropout_prob=args.three_wire_dropout,
        resume=args.resume,
    )
    report = evaluate_v1_policy(onnx_path, args.directory / "evaluation.json")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
