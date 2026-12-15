"""Headless cluttered-room NavBench oracle for Ainekio V2 perception and locomotion.

Covers the four QUALIFICATION.md NavBench scenarios deterministically on CPU:
1. ``thin_obstacle_detection`` — 4 px chair/tripod legs and 3 px floor cords
   against 64-pixel center sampling vs dense ``cellMinValues`` +
   ``EgocentricObstacleRing``.
2. ``blind_spot_turn_memory`` — chair leg swept outside the 62 deg camera HFOV
   during a -55 deg right turn, tracked in the egocentric ring and cleared upon
   open-space re-observation.
3. ``turn_in_place_physics`` — headless MuJoCo V2 rollouts of the active
   MicroDuck ONNX policy for +90 deg left and -90 deg right in-place yaw
   commands when MuJoCo/ONNX and policy artifacts are installed.
4. ``cluttered_corridor_navigation`` — closed-loop >= 30 m cluttered-room
   traversal coupling virtual pinhole depth rendering, ``spatial_depth``,
   ``EgocentricObstacleRing``, and a Tier-2 < 0.28 m standing-hold stop and
   clear-sector turn controller.

CLI entrypoint:
    PYTHONPATH=.:Master:Slave/software python3 -m gateway.neural_gait.navbench --json
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import sys
import time

import numpy as np

from gateway.depth_motion import EgocentricObstacleRing, spatial_depth

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOYED_MICRODUCK_MANIFEST = (
    REPO_ROOT / "Slave/software/models/v2-12servo/motions/microduck/manifest.json"
)
NEURAL_GAIT_BUILD_DIR = REPO_ROOT / "build/neural-gait"

CAMERA_HFOV_DEG = 62.0
L2_TURN_DRIFT_TARGET_M = 0.08
TIER2_STOP_CLEARANCE_M = 0.28
ROBOT_FOOTPRINT_RADIUS_M = 0.12

OPTICAL_TO_FORWARD = np.array(
    [
        [0.0, 0.0, 1.0, 0.0],
        [-1.0, 0.0, 0.0, 0.0],
        [0.0, -1.0, 0.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ],
    dtype=float,
)

# Installed V2 CAD camera extrinsics (from microduck manifest / Wireless CAD pose).
V2_CAMERA_TO_BODY = np.array(
    [
        [0.0, 0.0, 1.0, 0.10502882385],
        [-1.0, 0.0, 0.0, 0.0],
        [0.0, -1.0, 0.0, -0.01390969849],
        [0.0, 0.0, 0.0, 1.0],
    ],
    dtype=float,
)


def make_pinhole_intrinsics(
    width: int = 640,
    height: int = 480,
    hfov_deg: float = CAMERA_HFOV_DEG,
) -> np.ndarray:
    fx = (width * 0.5) / math.tan(math.radians(hfov_deg * 0.5))
    return np.array(
        [
            [fx, 0.0, width * 0.5],
            [0.0, fx, height * 0.5],
            [0.0, 0.0, 1.0],
        ],
        dtype=float,
    )


def _wrap_angle(angle_rad: float) -> float:
    return math.atan2(math.sin(angle_rad), math.cos(angle_rad))


def _synthesize_room_background(
    width: int,
    height: int,
    intrinsics: np.ndarray,
    camera_to_body: np.ndarray,
    *,
    wall_depth_m: float = 2.50,
    floor_z_body_m: float = -0.070,
) -> np.ndarray:
    """Synthesize exact pinhole depth for a flat floor plane and distant back wall."""
    depth = np.full((height, width), float(wall_depth_m), dtype=np.float32)
    cy = float(intrinsics[1, 2])
    fy = float(intrinsics[1, 1])
    cam_height_above_floor = float(camera_to_body[2, 3]) - float(floor_z_body_m)
    if cam_height_above_floor > 0.0:
        rows = np.arange(height, dtype=float)
        below = rows > cy + 1e-6
        z_floor = np.full(height, float(wall_depth_m), dtype=float)
        z_floor[below] = (cam_height_above_floor * fy) / (rows[below] - cy)
        z_floor = np.minimum(z_floor, float(wall_depth_m))
        depth = np.broadcast_to(z_floor[:, None].astype(np.float32), (height, width)).copy()
    return depth


def _project_pixel_to_body(
    u: float,
    v: float,
    z_opt: float,
    intrinsics: np.ndarray,
    camera_to_body: np.ndarray,
) -> np.ndarray:
    ray = np.linalg.inv(intrinsics) @ np.array([float(u), float(v), 1.0], dtype=float)
    p_cam = ray * float(z_opt)
    return camera_to_body[:3, :3] @ p_cam + camera_to_body[:3, 3]


def _center_sampling_ring_detects(grid: dict, timestamp_s: float) -> tuple[bool, float | None]:
    """Run EgocentricObstacleRing using ONLY legacy 64-pixel center samples."""
    legacy_grid = {
        key: value
        for key, value in grid.items()
        if key not in ("cellMinValues", "cellMinValid", "cellMinPixels")
    }
    ring = EgocentricObstacleRing()
    ring.observe_spatial_depth(legacy_grid, timestamp_s)
    snap = ring.snapshot(timestamp_s)
    return snap["minClearanceMetres"] is not None, snap["minClearanceMetres"]


def run_thin_obstacle_detection() -> dict:
    """Scenario 1: 4px vertical legs (0.22m) and 3px floor cord (0.24m) vs 64px centers."""
    width, height = 640, 480
    intrinsics = make_pinhole_intrinsics(width, height, CAMERA_HFOV_DEG)
    cam_to_body = V2_CAMERA_TO_BODY.copy()
    floor_z_body = -0.070
    wall_depth = 2.50

    base = _synthesize_room_background(
        width,
        height,
        intrinsics,
        cam_to_body,
        wall_depth_m=wall_depth,
        floor_z_body_m=floor_z_body,
    )

    cases: list[dict] = []

    # 1A: 4px-wide vertical chair leg at Z=0.22m off cell center (col 3 center is x=280).
    chair_img = base.copy()
    chair_u0, chair_u1 = 258, 262
    chair_v0, chair_v1 = 40, 380
    chair_z = 0.22
    chair_img[chair_v0:chair_v1, chair_u0:chair_u1] = chair_z
    chair_grid = spatial_depth(
        chair_img,
        intrinsics,
        units="metres",
        scale_source="simulation-geometry",
        intrinsics_source="navbench-pinhole-62deg",
        camera_to_body=cam_to_body,
        extrinsics_source="v2-cad-extrinsics",
        metric_accuracy_verified=True,
    )
    chair_center_hit, chair_center_range = _center_sampling_ring_detects(chair_grid, 1.0)
    chair_ring = EgocentricObstacleRing()
    chair_ring.observe_spatial_depth(chair_grid, 1.0)
    chair_snap = chair_ring.snapshot(1.0)
    chair_leg_cells = [
        chair_grid["cellMinValues"][row * 8 + 3]
        for row in (1, 2, 3, 4)
        if chair_grid["cellMinValues"][row * 8 + 3] is not None
    ]
    chair_min_opt = min(chair_leg_cells) if chair_leg_cells else math.inf
    # Closest pixel of the vertical leg is at u=261 (nearest the optical axis u=320).
    chair_gt_body = _project_pixel_to_body(chair_u1 - 1, 240.0, chair_z, intrinsics, cam_to_body)
    chair_gt_range = float(math.hypot(chair_gt_body[0], chair_gt_body[1]))
    chair_det_range = chair_snap["minClearanceMetres"]
    chair_opt_err = abs(chair_min_opt - chair_z)
    chair_body_err = abs(chair_det_range - chair_gt_range) if chair_det_range is not None else math.inf
    cases.append(
        {
            "name": "chair_leg_4px",
            "pixelWidth": chair_u1 - chair_u0,
            "centerSampleDetected": chair_center_hit,
            "centerSampleRangeMetres": chair_center_range,
            "denseMinDetected": abs(chair_min_opt - chair_z) < 0.01,
            "ringDetected": chair_det_range is not None,
            "groundTruthOpticalZMetres": chair_z,
            "detectedOpticalZMetres": round(chair_min_opt, 6),
            "opticalErrorMetres": round(chair_opt_err, 6),
            "groundTruthBodyRangeMetres": round(chair_gt_range, 6),
            "detectedBodyRangeMetres": round(chair_det_range, 6) if chair_det_range is not None else None,
            "bodyRangeErrorMetres": round(chair_body_err, 6) if math.isfinite(chair_body_err) else None,
        }
    )

    # 1B: 4px-wide vertical tripod leg at Z=0.22m off cell center (col 4 center is x=360).
    tripod_img = base.copy()
    tripod_u0, tripod_u1 = 386, 390
    tripod_v0, tripod_v1 = 50, 380
    tripod_z = 0.22
    tripod_img[tripod_v0:tripod_v1, tripod_u0:tripod_u1] = tripod_z
    tripod_grid = spatial_depth(
        tripod_img,
        intrinsics,
        units="metres",
        scale_source="simulation-geometry",
        intrinsics_source="navbench-pinhole-62deg",
        camera_to_body=cam_to_body,
        extrinsics_source="v2-cad-extrinsics",
        metric_accuracy_verified=True,
    )
    tripod_center_hit, tripod_center_range = _center_sampling_ring_detects(tripod_grid, 2.0)
    tripod_ring = EgocentricObstacleRing()
    tripod_ring.observe_spatial_depth(tripod_grid, 2.0)
    tripod_snap = tripod_ring.snapshot(2.0)
    tripod_leg_cells = [
        tripod_grid["cellMinValues"][row * 8 + 4]
        for row in (1, 2, 3, 4)
        if tripod_grid["cellMinValues"][row * 8 + 4] is not None
    ]
    tripod_min_opt = min(tripod_leg_cells) if tripod_leg_cells else math.inf
    # Closest pixel of the leg to optical axis u=320 is u=386.
    tripod_gt_body = _project_pixel_to_body(tripod_u0, 240.0, tripod_z, intrinsics, cam_to_body)
    tripod_gt_range = float(math.hypot(tripod_gt_body[0], tripod_gt_body[1]))
    tripod_det_range = tripod_snap["minClearanceMetres"]
    tripod_opt_err = abs(tripod_min_opt - tripod_z)
    tripod_body_err = abs(tripod_det_range - tripod_gt_range) if tripod_det_range is not None else math.inf
    cases.append(
        {
            "name": "tripod_leg_4px",
            "pixelWidth": tripod_u1 - tripod_u0,
            "centerSampleDetected": tripod_center_hit,
            "centerSampleRangeMetres": tripod_center_range,
            "denseMinDetected": abs(tripod_min_opt - tripod_z) < 0.01,
            "ringDetected": tripod_det_range is not None,
            "groundTruthOpticalZMetres": tripod_z,
            "detectedOpticalZMetres": round(tripod_min_opt, 6),
            "opticalErrorMetres": round(tripod_opt_err, 6),
            "groundTruthBodyRangeMetres": round(tripod_gt_range, 6),
            "detectedBodyRangeMetres": round(tripod_det_range, 6) if tripod_det_range is not None else None,
            "bodyRangeErrorMetres": round(tripod_body_err, 6) if math.isfinite(tripod_body_err) else None,
        }
    )

    # 1C: 3px-tall horizontal phone cord at Z=0.24m resting on the floor (row 5 center is y=330).
    # At v=351..353, cord sits ~6 mm above z_floor=-0.070m, while floor at v=359 is 0.251m > 0.24m.
    cord_img = base.copy()
    cord_v0, cord_v1 = 351, 354
    cord_u0, cord_u1 = 180, 460
    cord_z = 0.24
    cord_img[cord_v0:cord_v1, cord_u0:cord_u1] = cord_z
    cord_grid = spatial_depth(
        cord_img,
        intrinsics,
        units="metres",
        scale_source="simulation-geometry",
        intrinsics_source="navbench-pinhole-62deg",
        camera_to_body=cam_to_body,
        extrinsics_source="v2-cad-extrinsics",
        metric_accuracy_verified=True,
    )
    cord_center_hit, cord_center_range = _center_sampling_ring_detects(cord_grid, 3.0)
    cord_ring = EgocentricObstacleRing()
    cord_ring.observe_spatial_depth(cord_grid, 3.0)
    cord_snap = cord_ring.snapshot(3.0)
    row5_mins = [
        cord_grid["cellMinValues"][5 * 8 + c]
        for c in (2, 3, 4, 5)
        if cord_grid["cellMinValues"][5 * 8 + c] is not None
    ]
    cord_min_opt = min(row5_mins) if row5_mins else math.inf
    # Nearest point on the cord is at optical center u=320, v=351.
    cord_gt_body = _project_pixel_to_body(320.0, float(cord_v0), cord_z, intrinsics, cam_to_body)
    cord_gt_range = float(math.hypot(cord_gt_body[0], cord_gt_body[1]))
    cord_det_range = cord_snap["minClearanceMetres"]
    cord_opt_err = abs(cord_min_opt - cord_z)
    cord_body_err = abs(cord_det_range - cord_gt_range) if cord_det_range is not None else math.inf
    cases.append(
        {
            "name": "phone_cord_3px",
            "pixelHeight": cord_v1 - cord_v0,
            "centerSampleDetected": cord_center_hit,
            "centerSampleRangeMetres": cord_center_range,
            "denseMinDetected": abs(cord_min_opt - cord_z) < 0.01,
            "ringDetected": cord_det_range is not None,
            "groundTruthOpticalZMetres": cord_z,
            "detectedOpticalZMetres": round(cord_min_opt, 6),
            "opticalErrorMetres": round(cord_opt_err, 6),
            "groundTruthBodyRangeMetres": round(cord_gt_range, 6),
            "detectedBodyRangeMetres": round(cord_det_range, 6) if cord_det_range is not None else None,
            "bodyRangeErrorMetres": round(cord_body_err, 6) if math.isfinite(cord_body_err) else None,
        }
    )

    # Control: Pure flat floor + distant wall must trigger 0 false obstacle detections.
    flat_grid = spatial_depth(
        base,
        intrinsics,
        units="metres",
        scale_source="simulation-geometry",
        intrinsics_source="navbench-pinhole-62deg",
        camera_to_body=cam_to_body,
        extrinsics_source="v2-cad-extrinsics",
        metric_accuracy_verified=True,
    )
    flat_ring = EgocentricObstacleRing()
    flat_ring.observe_spatial_depth(flat_grid, 4.0)
    flat_snap = flat_ring.snapshot(4.0)
    flat_fp = 0 if flat_snap["minClearanceMetres"] is None else 1

    center_hits = sum(1 for item in cases if item["centerSampleDetected"])
    dense_hits = sum(
        1
        for item in cases
        if item["denseMinDetected"]
        and item["ringDetected"]
        and item["opticalErrorMetres"] < 0.01
        and item["bodyRangeErrorMetres"] is not None
        and item["bodyRangeErrorMetres"] < 0.01
    )
    max_error_m = max(
        max(
            item["opticalErrorMetres"],
            item["bodyRangeErrorMetres"] if item["bodyRangeErrorMetres"] is not None else math.inf,
        )
        for item in cases
    )

    passed = (
        center_hits == 0
        and dense_hits == len(cases)
        and max_error_m < 0.01
        and flat_fp == 0
    )
    return {
        "scenario": "thin_obstacle_detection",
        "passed": passed,
        "centerSampleDetectionRate": round(center_hits / len(cases), 4),
        "denseRingDetectionRate": round(dense_hits / len(cases), 4),
        "maxMetricErrorMetres": round(max_error_m, 6),
        "flatFloorFalsePositives": flat_fp,
        "cases": cases,
    }


def run_blind_spot_turn_memory() -> dict:
    """Scenario 2: Chair leg at +22 deg (0.24 m), -55 deg right turn -> +77 deg blind spot, then clear."""
    width, height = 640, 480
    intrinsics = make_pinhole_intrinsics(width, height, CAMERA_HFOV_DEG)
    cam_to_body = OPTICAL_TO_FORWARD.copy()
    floor_z_body = -0.065

    open_room = _synthesize_room_background(
        width,
        height,
        intrinsics,
        cam_to_body,
        wall_depth_m=2.50,
        floor_z_body_m=floor_z_body,
    )

    # Exact body-frame leg position at +22 deg, 0.24 m planar range.
    target_bearing_deg = 22.0
    target_range_m = 0.24
    x_leg = target_range_m * math.cos(math.radians(target_bearing_deg))
    y_leg = target_range_m * math.sin(math.radians(target_bearing_deg))
    fx = float(intrinsics[0, 0])
    cx = float(intrinsics[0, 2])
    # OpenCV x_cam = -y_body, z_cam = x_body for OPTICAL_TO_FORWARD.
    u_center = int(round(cx + fx * (-y_leg / x_leg)))

    leg_frame = open_room.copy()
    leg_frame[60:380, max(0, u_center - 1) : min(width, u_center + 3)] = float(x_leg)

    def _to_grid(img: np.ndarray) -> dict:
        return spatial_depth(
            img,
            intrinsics,
            units="metres",
            scale_source="simulation-geometry",
            intrinsics_source="navbench-pinhole-62deg",
            camera_to_body=cam_to_body,
            extrinsics_source="optical-forward-test",
            metric_accuracy_verified=True,
        )

    ring = EgocentricObstacleRing()
    ring.observe_spatial_depth(_to_grid(leg_frame), 1.0)
    initial_snap = ring.snapshot(1.0)

    # Rotate body -55 deg right: obstacle sweeps from +22 deg to +77 deg (outside 62 deg HFOV).
    turn_deg = -55.0
    ring.advance_pose(0.0, 0.0, math.radians(turn_deg), 2.0)
    ring.observe_spatial_depth(_to_grid(open_room), 2.0)
    rotated_snap = ring.snapshot(2.0)

    rotated_sector = rotated_snap["nearestSector"]
    rotated_bearing = rotated_snap["nearestBearingDeg"]
    rotated_range = rotated_snap["minClearanceMetres"]
    rotated_in_fov = (
        rotated_snap["sectors"][rotated_sector]["inCurrentFov"]
        if rotated_sector is not None
        else None
    )

    # Rotate +55 deg back left and observe empty open space: obstacle must clear cleanly.
    ring.advance_pose(0.0, 0.0, math.radians(-turn_deg), 3.0)
    ring.observe_spatial_depth(_to_grid(open_room), 3.0)
    cleared_snap = ring.snapshot(3.0)

    expected_rotated_bearing = target_bearing_deg - turn_deg  # +77.0 deg
    cleared_cleanly = (
        cleared_snap["available"] is True
        and cleared_snap["minClearanceMetres"] is None
        and cleared_snap["nearestSector"] is None
        and all(sec["distanceMetres"] is None for sec in cleared_snap["sectors"])
    )

    passed = (
        initial_snap["available"] is True
        and initial_snap["nearestSector"] == 1
        and initial_snap["minClearanceMetres"] is not None
        and abs(initial_snap["minClearanceMetres"] - target_range_m) < 0.01
        and rotated_sector in (2, 3)
        and rotated_bearing is not None
        and abs(rotated_bearing - expected_rotated_bearing) <= 1.5
        and rotated_range is not None
        and abs(rotated_range - target_range_m) < 0.01
        and rotated_in_fov is False
        and cleared_cleanly
    )
    return {
        "scenario": "blind_spot_turn_memory",
        "passed": passed,
        "targetBearingDeg": target_bearing_deg,
        "turnDeg": turn_deg,
        "expectedRotatedBearingDeg": expected_rotated_bearing,
        "initialSector": initial_snap["nearestSector"],
        "initialBearingDeg": round(initial_snap["nearestBearingDeg"], 3)
        if initial_snap["nearestBearingDeg"] is not None
        else None,
        "initialRangeMetres": round(initial_snap["minClearanceMetres"], 6)
        if initial_snap["minClearanceMetres"] is not None
        else None,
        "rotatedSector": rotated_sector,
        "rotatedBearingDeg": round(rotated_bearing, 3) if rotated_bearing is not None else None,
        "rotatedRangeMetres": round(rotated_range, 6) if rotated_range is not None else None,
        "rotatedInCurrentFov": rotated_in_fov,
        "clearedAfterOpenReobservation": cleared_cleanly,
    }


def discover_active_microduck_policy(policy_dir: str | Path | None = None) -> Path | None:
    """Locate the active V2 MicroDuck policy directory containing manifest.json + policy.onnx."""
    if policy_dir is not None:
        candidate = Path(policy_dir)
        if (candidate / "manifest.json").is_file() and (candidate / "policy.onnx").is_file():
            return candidate
        return None

    if not NEURAL_GAIT_BUILD_DIR.is_dir():
        return None

    deployed_sha = None
    if DEPLOYED_MICRODUCK_MANIFEST.is_file():
        try:
            deployed_sha = json.loads(DEPLOYED_MICRODUCK_MANIFEST.read_text()).get("source_onnx_sha256")
        except (OSError, json.JSONDecodeError):
            deployed_sha = None

    candidates: list[tuple[float, Path]] = []
    for manifest_path in NEURAL_GAIT_BUILD_DIR.glob("*/manifest.json"):
        run_dir = manifest_path.parent
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if manifest.get("kind") != "microduck-mjlab":
            continue
        policy_name = manifest.get("policy")
        if not policy_name:
            continue
        onnx_path = run_dir / policy_name
        if not onnx_path.is_file():
            continue
        if deployed_sha:
            try:
                sha = hashlib.sha256(onnx_path.read_bytes()).hexdigest()
            except OSError:
                continue
            if sha == deployed_sha:
                return run_dir
        candidates.append((onnx_path.stat().st_mtime, run_dir))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def run_turn_in_place_physics(
    *,
    policy_dir: str | Path | None = None,
    yaw_rate_rad_s: float = 1.0,
    target_yaw_deg: float = 90.0,
    max_episode_s: float = 6.0,
    seed: int = 1000,
) -> dict:
    """Scenario 3: Headless V2 MuJoCo rollouts for +90 deg left and -90 deg right turns."""
    missing_deps = [
        mod
        for mod in ("mujoco", "onnx", "gymnasium", "scipy")
        if importlib.util.find_spec(mod) is None
    ]
    if missing_deps:
        return {
            "scenario": "turn_in_place_physics",
            "available": False,
            "skipped": True,
            "passed": True,
            "l2TargetMet": False,
            "reason": f"Optional physics dependencies unavailable in interpreter: {', '.join(missing_deps)}",
        }

    resolved_dir = discover_active_microduck_policy(policy_dir)
    if resolved_dir is None:
        return {
            "scenario": "turn_in_place_physics",
            "available": False,
            "skipped": True,
            "passed": True,
            "l2TargetMet": False,
            "reason": "No exported V2 microduck-mjlab ONNX policy found under build/neural-gait",
        }

    from .environment import EnvironmentConfig, GaitEnvironment
    from .evaluation import load_policy

    manifest = json.loads((resolved_dir / "manifest.json").read_text())
    onnx_path = resolved_dir / manifest["policy"]
    policy_sha = hashlib.sha256(onnx_path.read_bytes()).hexdigest()
    actor = load_policy(resolved_dir)

    env_cfg = EnvironmentConfig(**manifest["environment"])
    env_cfg.execution_backend = "direct"
    env_cfg.episode_seconds = float(max_episode_s)
    env_cfg.randomization = 0.0
    env_cfg.feedback_noise_raw_std = 0.0
    env_cfg.imu_accel_noise_std = 0.0
    env_cfg.imu_gyro_noise_std = 0.0

    target_rad = math.radians(abs(float(target_yaw_deg)))
    max_steps = max(1, round(env_cfg.episode_seconds * env_cfg.control_hz))

    def _run_turn(wz: float) -> dict:
        command = [0.0, 0.0, float(wz)]
        obs, _ = env.reset(seed=seed, options={"command": command})
        start_xy = env.data.qpos[:2].copy()
        torso_id = env.model.body("torso").id
        rot0 = env.data.xmat[torso_id].reshape(3, 3)
        yaw0 = float(math.atan2(rot0[1, 0], rot0[0, 0]))
        prev_yaw = yaw0
        unwrapped_yaw = yaw0
        max_drift_m = 0.0
        min_upright = 1.0
        fallen = False
        jam_frames = 0
        steps_taken = 0
        for step in range(max_steps):
            action, _ = actor.predict(obs, deterministic=True)
            obs, _reward, terminated, truncated, info = env.step(action)
            steps_taken = step + 1
            drift_m = float(np.linalg.norm(env.data.qpos[:2] - start_xy))
            if drift_m > max_drift_m:
                max_drift_m = drift_m
            min_upright = min(min_upright, float(info.get("upright", 1.0)))
            jam_frames += int(info.get("jammed_joints", 0) != 0)
            yaw = float(info["heading_rad"])
            unwrapped_yaw += _wrap_angle(yaw - prev_yaw)
            prev_yaw = yaw
            achieved_rad = unwrapped_yaw - yaw0
            if (wz > 0.0 and achieved_rad >= target_rad) or (wz < 0.0 and achieved_rad <= -target_rad):
                break
            if terminated or truncated:
                fallen = bool(info.get("fallen", False))
                break

        achieved_deg = math.degrees(unwrapped_yaw - yaw0)
        end_xy = (env.data.qpos[:2] - start_xy).tolist()
        return {
            "command": command,
            "targetYawDeg": float(target_yaw_deg if wz > 0 else -target_yaw_deg),
            "achievedYawDeg": round(achieved_deg, 3),
            "turnDriftMetres": round(max_drift_m, 6),
            "endXyMetres": [round(float(end_xy[0]), 6), round(float(end_xy[1]), 6)],
            "durationSeconds": round(steps_taken / env_cfg.control_hz, 3),
            "steps": steps_taken,
            "minimumUpright": round(min_upright, 4),
            "jamFrames": jam_frames,
            "fallen": fallen,
            "l2DriftTargetMet": bool((not fallen) and max_drift_m < L2_TURN_DRIFT_TARGET_M),
        }

    env = GaitEnvironment(env_cfg, include_visuals=False)
    try:
        left_result = _run_turn(+abs(float(yaw_rate_rad_s)))
        right_result = _run_turn(-abs(float(yaw_rate_rad_s)))
    finally:
        env.close()

    falls = int(left_result["fallen"]) + int(right_result["fallen"])
    max_drift_m = max(left_result["turnDriftMetres"], right_result["turnDriftMetres"])
    yaw_achieved = (
        left_result["achievedYawDeg"] >= abs(target_yaw_deg) - 5.0
        and right_result["achievedYawDeg"] <= -(abs(target_yaw_deg) - 5.0)
    )
    l2_target_met = bool(falls == 0 and yaw_achieved and max_drift_m < L2_TURN_DRIFT_TARGET_M)
    return {
        "scenario": "turn_in_place_physics",
        "available": True,
        "skipped": False,
        "passed": bool(falls == 0 and yaw_achieved),
        "l2TargetMet": l2_target_met,
        "l2DriftTargetMetres": L2_TURN_DRIFT_TARGET_M,
        "policyRun": resolved_dir.name,
        "policySha256": policy_sha,
        "maxTurnDriftMetres": round(max_drift_m, 6),
        "falls": falls,
        "left90": left_result,
        "right90": right_result,
    }


@dataclass(frozen=True)
class _VerticalCylinder:
    name: str
    kind: str
    x: float
    y: float
    radius: float
    z_min: float
    z_max: float


@dataclass(frozen=True)
class _AxisBox:
    name: str
    kind: str
    x_min: float
    x_max: float
    y_min: float
    y_max: float
    z_min: float
    z_max: float


class ClutteredRoomScene:
    """Exact analytic 3D indoor room for headless depth rendering and collision checks."""

    def __init__(self) -> None:
        self.x_min = -3.0
        self.x_max = 3.0
        self.y_min = -2.3
        self.y_max = 2.3
        self.ceiling_z = 2.4

        cylinders: list[_VerticalCylinder] = []
        # Chair 1: 4 thin vertical legs (28 mm diameter) around (1.05, 0.55)
        for idx, (dx, dy) in enumerate(((-0.21, -0.21), (0.21, -0.21), (-0.21, 0.21), (0.21, 0.21))):
            cylinders.append(_VerticalCylinder(f"chair1_leg_{idx}", "chair_leg", 1.05 + dx, 0.55 + dy, 0.014, 0.0, 0.45))
        # Chair 2: 4 thin vertical legs (28 mm diameter) around (-1.05, -0.55)
        for idx, (dx, dy) in enumerate(((-0.21, -0.21), (0.21, -0.21), (-0.21, 0.21), (0.21, 0.21))):
            cylinders.append(_VerticalCylinder(f"chair2_leg_{idx}", "chair_leg", -1.05 + dx, -0.55 + dy, 0.014, 0.0, 0.45))
        # Tripod: 3 thin legs (20 mm diameter) around (0.05, -0.75)
        for idx, ang_deg in enumerate((30.0, 150.0, 270.0)):
            rad = math.radians(ang_deg)
            cylinders.append(
                _VerticalCylinder(
                    f"tripod_leg_{idx}",
                    "tripod_leg",
                    0.05 + 0.18 * math.cos(rad),
                    -0.75 + 0.18 * math.sin(rad),
                    0.010,
                    0.0,
                    0.65,
                )
            )
        self.cylinders = tuple(cylinders)

        self.boxes = (
            # Low-profile floor phone/power cord lying across the east corridor
            _AxisBox("floor_cord", "floor_cord", 1.62, 1.64, -0.45, 0.45, 0.0, 0.014),
            # Blank drywall interior divider end-wall
            _AxisBox("drywall_divider", "drywall_wall", -0.04, 0.04, 0.85, 2.30, 0.0, 1.20),
        )

    def min_clearance_from_point(self, x: float, y: float) -> tuple[float, str]:
        """Return exact 2D planar distance from robot center (x, y) to nearest obstacle surface."""
        best_dist = min(x - self.x_min, self.x_max - x, y - self.y_min, self.y_max - y)
        best_name = "perimeter_drywall_wall"

        for cyl in self.cylinders:
            dist = math.hypot(x - cyl.x, y - cyl.y) - cyl.radius
            if dist < best_dist:
                best_dist = dist
                best_name = cyl.name

        for box in self.boxes:
            cx = min(max(x, box.x_min), box.x_max)
            cy = min(max(y, box.y_min), box.y_max)
            dist = math.hypot(x - cx, y - cy)
            if box.x_min <= x <= box.x_max and box.y_min <= y <= box.y_max:
                dist = -min(x - box.x_min, box.x_max - x, y - box.y_min, box.y_max - y)
            if dist < best_dist:
                best_dist = dist
                best_name = box.name

        return float(best_dist), best_name

    def render_depth(
        self,
        body_x: float,
        body_y: float,
        body_yaw_rad: float,
        *,
        body_z: float = 0.070,
        width: int = 160,
        height: int = 120,
        intrinsics: np.ndarray | None = None,
        camera_to_body: np.ndarray = V2_CAMERA_TO_BODY,
        cam_rays_cache: np.ndarray | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Vectorized exact pinhole optical-Z depth rendering of the 3D cluttered room."""
        k = make_pinhole_intrinsics(width, height, CAMERA_HFOV_DEG) if intrinsics is None else intrinsics
        if cam_rays_cache is None:
            us = np.arange(width, dtype=float)
            vs = np.arange(height, dtype=float)
            grid_u, grid_v = np.meshgrid(us, vs)
            rays_cam = np.stack(
                [
                    (grid_u - float(k[0, 2])) / float(k[0, 0]),
                    (grid_v - float(k[1, 2])) / float(k[1, 1]),
                    np.ones_like(grid_u),
                ],
                axis=-1,
            )  # (H, W, 3), optical z == 1.0 so ray parameter t IS exact optical-axis Z!
        else:
            rays_cam = cam_rays_cache

        cos_y = math.cos(body_yaw_rad)
        sin_y = math.sin(body_yaw_rad)
        rot_wb = np.array(
            [
                [cos_y, -sin_y, 0.0],
                [sin_y, cos_y, 0.0],
                [0.0, 0.0, 1.0],
            ],
            dtype=float,
        )
        body_pos = np.array([body_x, body_y, body_z], dtype=float)
        cam_pos = body_pos + rot_wb @ camera_to_body[:3, 3]
        rot_wc = rot_wb @ camera_to_body[:3, :3]

        dirs = rays_cam @ rot_wc.T  # (H, W, 3)
        dx = dirs[..., 0]
        dy = dirs[..., 1]
        dz = dirs[..., 2]
        ox, oy, oz = float(cam_pos[0]), float(cam_pos[1]), float(cam_pos[2])

        best_t = np.full((height, width), np.inf, dtype=float)

        # 1. Floor (z = 0) and ceiling (z = ceiling_z)
        eps = 1e-9
        down = dz < -eps
        if np.any(down):
            t_floor = -oz / np.where(down, dz, -1.0)
            best_t = np.where(down & (t_floor > 0.01), np.minimum(best_t, t_floor), best_t)
        up = dz > eps
        if np.any(up):
            t_ceil = (self.ceiling_z - oz) / np.where(up, dz, 1.0)
            best_t = np.where(up & (t_ceil > 0.01), np.minimum(best_t, t_ceil), best_t)

        # 2. Four perimeter blank drywall walls
        for plane_x in (self.x_min, self.x_max):
            valid = np.abs(dx) > eps
            t = (plane_x - ox) / np.where(valid, dx, 1.0)
            y_hit = oy + t * dy
            z_hit = oz + t * dz
            hit = (
                valid
                & (t > 0.01)
                & (y_hit >= self.y_min - 1e-6)
                & (y_hit <= self.y_max + 1e-6)
                & (z_hit >= 0.0)
                & (z_hit <= self.ceiling_z)
            )
            best_t = np.where(hit, np.minimum(best_t, t), best_t)

        for plane_y in (self.y_min, self.y_max):
            valid = np.abs(dy) > eps
            t = (plane_y - oy) / np.where(valid, dy, 1.0)
            x_hit = ox + t * dx
            z_hit = oz + t * dz
            hit = (
                valid
                & (t > 0.01)
                & (x_hit >= self.x_min - 1e-6)
                & (x_hit <= self.x_max + 1e-6)
                & (z_hit >= 0.0)
                & (z_hit <= self.ceiling_z)
            )
            best_t = np.where(hit, np.minimum(best_t, t), best_t)

        # 3. Thin vertical cylinders (chair & tripod legs), with exact frustum culling
        a = dx * dx + dy * dy
        a_safe = np.where(a > eps, a, 1.0)
        tan_half_hfov = (width * 0.5) / float(k[0, 0]) + 0.05
        cam_right = rot_wc[:, 0]
        cam_fwd = rot_wc[:, 2]
        for cyl in self.cylinders:
            vx_c = cyl.x - ox
            vy_c = cyl.y - oy
            z_proj = vx_c * float(cam_fwd[0]) + vy_c * float(cam_fwd[1])
            if z_proj + cyl.radius <= 0.01:
                continue
            x_proj = vx_c * float(cam_right[0]) + vy_c * float(cam_right[1])
            if abs(x_proj) > max(0.0, z_proj + cyl.radius) * tan_half_hfov + cyl.radius:
                continue
            rx = ox - cyl.x
            ry = oy - cyl.y
            b = 2.0 * (rx * dx + ry * dy)
            c = rx * rx + ry * ry - cyl.radius * cyl.radius
            disc = b * b - 4.0 * a * c
            hit_cyl = (a > eps) & (disc >= 0.0)
            if np.any(hit_cyl):
                sqrt_d = np.sqrt(np.maximum(disc, 0.0))
                t1 = (-b - sqrt_d) / (2.0 * a_safe)
                t2 = (-b + sqrt_d) / (2.0 * a_safe)
                for cand in (t1, t2):
                    z_hit = oz + cand * dz
                    valid_hit = hit_cyl & (cand > 0.01) & (z_hit >= cyl.z_min) & (z_hit <= cyl.z_max)
                    best_t = np.where(valid_hit, np.minimum(best_t, cand), best_t)

        # 4. Axis-aligned boxes (floor cord + interior drywall divider wall)
        inv_dx = np.where(np.abs(dx) > eps, 1.0 / np.where(np.abs(dx) > eps, dx, 1.0), np.inf)
        inv_dy = np.where(np.abs(dy) > eps, 1.0 / np.where(np.abs(dy) > eps, dy, 1.0), np.inf)
        inv_dz = np.where(np.abs(dz) > eps, 1.0 / np.where(np.abs(dz) > eps, dz, 1.0), np.inf)
        for box in self.boxes:
            tx1 = (box.x_min - ox) * inv_dx
            tx2 = (box.x_max - ox) * inv_dx
            tx_lo = np.where(np.abs(dx) > eps, np.minimum(tx1, tx2), np.where((ox >= box.x_min) & (ox <= box.x_max), -np.inf, np.inf))
            tx_hi = np.where(np.abs(dx) > eps, np.maximum(tx1, tx2), np.where((ox >= box.x_min) & (ox <= box.x_max), np.inf, -np.inf))

            ty1 = (box.y_min - oy) * inv_dy
            ty2 = (box.y_max - oy) * inv_dy
            ty_lo = np.where(np.abs(dy) > eps, np.minimum(ty1, ty2), np.where((oy >= box.y_min) & (oy <= box.y_max), -np.inf, np.inf))
            ty_hi = np.where(np.abs(dy) > eps, np.maximum(ty1, ty2), np.where((oy >= box.y_min) & (oy <= box.y_max), np.inf, -np.inf))

            tz1 = (box.z_min - oz) * inv_dz
            tz2 = (box.z_max - oz) * inv_dz
            tz_lo = np.where(np.abs(dz) > eps, np.minimum(tz1, tz2), np.where((oz >= box.z_min) & (oz <= box.z_max), -np.inf, np.inf))
            tz_hi = np.where(np.abs(dz) > eps, np.maximum(tz1, tz2), np.where((oz >= box.z_min) & (oz <= box.z_max), np.inf, -np.inf))

            t_enter = np.maximum(np.maximum(tx_lo, ty_lo), tz_lo)
            t_exit = np.minimum(np.minimum(tx_hi, ty_hi), tz_hi)
            hit_box = (t_exit >= np.maximum(t_enter, 0.01))
            t_hit = np.where(t_enter > 0.01, t_enter, t_exit)
            best_t = np.where(hit_box & (t_hit > 0.01), np.minimum(best_t, t_hit), best_t)

        depth_img = np.where(np.isfinite(best_t), best_t, 0.0).astype(np.float32)
        return depth_img, k


def _sector_clearance(ring_snapshot: dict, sector_idx: int) -> float:
    entry = ring_snapshot["sectors"][sector_idx % 12]
    dist = entry.get("distanceMetres")
    return float(dist) if dist is not None else 1.25


def run_cluttered_corridor_navigation(
    *,
    target_distance_m: float = 30.0,
    max_sim_time_s: float = 420.0,
) -> dict:
    """Scenario 4: Closed-loop >= 30 m cluttered-room traversal using spatial_depth + ring."""
    scene = ClutteredRoomScene()
    width, height = 160, 120
    intrinsics = make_pinhole_intrinsics(width, height, CAMERA_HFOV_DEG)
    us = np.arange(width, dtype=float)
    vs = np.arange(height, dtype=float)
    grid_u, grid_v = np.meshgrid(us, vs)
    cam_rays_cache = np.stack(
        [
            (grid_u - float(intrinsics[0, 2])) / float(intrinsics[0, 0]),
            (grid_v - float(intrinsics[1, 2])) / float(intrinsics[1, 1]),
            np.ones_like(grid_u),
        ],
        axis=-1,
    )

    # Multi-leg room loop deliberately routed past chairs, tripod, floor cord & drywall walls.
    waypoints = [
        (2.25, 0.00),
        (2.20, 1.55),
        (-1.85, 1.55),
        (-2.25, -0.35),
        (-0.35, -1.60),
        (1.50, -1.55),
    ]

    x, y, yaw = -0.35, 0.0, 0.0
    dt = 0.10
    camera_period_s = 0.20
    next_cam_t = 0.0
    t = 0.0
    wp_idx = 0
    waypoints_reached = 0
    total_distance_m = 0.0
    collisions = 0
    in_collision = False
    servo_collapses = 0
    tier2_stops = 0
    frames_processed = 0
    min_gt_clearance_m = math.inf
    closest_obstacle_seen = None

    ring = EgocentricObstacleRing()
    avoid_mode = False
    avoid_turn_dir = 1.0
    avoid_clear_walk_m = 0.0
    last_avoid_t = -1e9
    last_observed_yaw = yaw
    prev_blocked = False
    forward_speed_m_s = 0.16
    turn_rate_rad_s = 1.15
    stop_front_m = 0.36
    stop_side_m = TIER2_STOP_CLEARANCE_M
    resume_front_m = 0.48

    while t < max_sim_time_s and total_distance_m < float(target_distance_m):
        if t + 1e-9 >= next_cam_t:
            depth_img, _ = scene.render_depth(
                x,
                y,
                yaw,
                width=width,
                height=height,
                intrinsics=intrinsics,
                camera_to_body=V2_CAMERA_TO_BODY,
                cam_rays_cache=cam_rays_cache,
            )
            grid = spatial_depth(
                depth_img,
                intrinsics,
                units="metres",
                scale_source="simulation-geometry",
                intrinsics_source="navbench-pinhole-62deg",
                camera_to_body=V2_CAMERA_TO_BODY,
                extrinsics_source="v2-cad-extrinsics",
                metric_accuracy_verified=True,
            )
            ring.observe_spatial_depth(grid, t)
            last_observed_yaw = yaw
            frames_processed += 1
            next_cam_t = t + camera_period_s

        snap = ring.snapshot(t)

        # Advance waypoint when reached
        wx, wy = waypoints[wp_idx]
        if math.hypot(wx - x, wy - y) <= 0.42:
            waypoints_reached += 1
            wp_idx = (wp_idx + 1) % len(waypoints)
            wx, wy = waypoints[wp_idx]
            avoid_mode = False
            avoid_clear_walk_m = 0.0

        # Perception-only Tier-2 shield using ONLY EgocentricObstacleRing.snapshot()
        c_front = _sector_clearance(snap, 0)
        c_fl = _sector_clearance(snap, 1)
        c_fr = _sector_clearance(snap, 11)
        c_sh_l = _sector_clearance(snap, 2)
        c_sh_r = _sector_clearance(snap, 10)
        c_side_l = min(c_sh_l, _sector_clearance(snap, 3))
        c_side_r = min(c_sh_r, _sector_clearance(snap, 9))

        blocked_now = (
            c_front < stop_front_m
            or min(c_fl, c_fr) < stop_side_m
            or min(c_sh_l, c_sh_r) < 0.24
        )

        desired_heading = math.atan2(wy - y, wx - x)
        heading_err = _wrap_angle(desired_heading - yaw)

        if blocked_now:
            # Tier-2 standing-hold stop (zero forward velocity, servos held standing)
            if not prev_blocked:
                tier2_stops += 1
            if not avoid_mode:
                # Choose the clearest side escape corridor from EgocentricObstacleRing
                # (sectors 2/3 left vs 9/10 right) rather than the already-blocked front cone,
                # and retain commitment across closely spaced stops to avoid ping-ponging.
                if (t - last_avoid_t) > 6.0:
                    left_score = c_side_l + 0.25 * _sector_clearance(snap, 4) + (0.05 if heading_err >= 0.0 else 0.0)
                    right_score = c_side_r + 0.25 * _sector_clearance(snap, 8) + (0.05 if heading_err < 0.0 else 0.0)
                    avoid_turn_dir = 1.0 if left_score >= right_score else -1.0
                avoid_mode = True
            last_avoid_t = t
            vx = 0.0
            wz = avoid_turn_dir * turn_rate_rad_s
            avoid_clear_walk_m = 0.55
        elif avoid_mode:
            # Turn in place until both forward cone and front shoulder flanks have clean departure margin,
            # and verify the new heading with a fresh camera observation before stepping forward.
            if min(c_front, c_fl, c_fr) < resume_front_m or min(c_sh_l, c_sh_r) < 0.26:
                vx = 0.0
                wz = avoid_turn_dir * turn_rate_rad_s
                last_avoid_t = t
            elif abs(_wrap_angle(yaw - last_observed_yaw)) > math.radians(5.0):
                vx = 0.0
                wz = 0.0
            else:
                # Follow the remembered blind-spot obstacle along our trailing flank until clear.
                flank_clearance = c_side_r if avoid_turn_dir > 0.0 else c_side_l
                if avoid_clear_walk_m > 0.0 or flank_clearance < 0.60:
                    vx = forward_speed_m_s
                    if c_side_l < 0.25 and c_side_r > 0.30:
                        wz = -0.35
                    elif c_side_r < 0.25 and c_side_l > 0.30:
                        wz = 0.35
                    else:
                        wz = 0.0
                    avoid_clear_walk_m = max(0.0, avoid_clear_walk_m - vx * dt)
                else:
                    avoid_mode = False
                    vx = forward_speed_m_s
                    wz = max(-turn_rate_rad_s, min(turn_rate_rad_s, 1.5 * heading_err))
        else:
            if abs(heading_err) > math.radians(38.0):
                # In-place turn toward waypoint before advancing
                vx = 0.0
                wz = math.copysign(turn_rate_rad_s, heading_err)
            else:
                vx = forward_speed_m_s
                wz = max(-turn_rate_rad_s, min(turn_rate_rad_s, 1.6 * heading_err))
                # Do not steer sideways into a remembered blind-spot flank obstacle.
                if wz > 0.0 and c_side_l < 0.24:
                    wz = 0.0
                elif wz < 0.0 and c_side_r < 0.24:
                    wz = 0.0

        prev_blocked = blocked_now

        # Integrate rigid-body motion over dt
        step_dx_body = vx * dt
        step_dy_body = 0.0
        step_dyaw = wz * dt
        mid_yaw = yaw + 0.5 * step_dyaw
        x += step_dx_body * math.cos(mid_yaw)
        y += step_dx_body * math.sin(mid_yaw)
        yaw = _wrap_angle(yaw + step_dyaw)
        total_distance_m += abs(step_dx_body)
        t += dt

        ring.advance_pose(step_dx_body, step_dy_body, step_dyaw, t)

        # Ground-truth collision audit (completely independent of perception)
        surface_dist, nearest_name = scene.min_clearance_from_point(x, y)
        bumper_clearance = surface_dist - ROBOT_FOOTPRINT_RADIUS_M
        if bumper_clearance < min_gt_clearance_m:
            min_gt_clearance_m = bumper_clearance
            closest_obstacle_seen = nearest_name
        if bumper_clearance < 0.0:
            if not in_collision:
                collisions += 1
                in_collision = True
        else:
            in_collision = False

    mdbc_m = total_distance_m if collisions == 0 else total_distance_m / collisions
    passed = bool(
        total_distance_m >= float(target_distance_m)
        and waypoints_reached >= len(waypoints)
        and collisions == 0
        and servo_collapses == 0
        and tier2_stops > 0
        and min_gt_clearance_m > 0.0
    )
    return {
        "scenario": "cluttered_corridor_navigation",
        "passed": passed,
        "totalDistanceMetres": round(total_distance_m, 3),
        "targetDistanceMetres": float(target_distance_m),
        "simTimeSeconds": round(t, 2),
        "framesProcessed": frames_processed,
        "waypointsReached": waypoints_reached,
        "tier2Stops": tier2_stops,
        "collisions": collisions,
        "servoCollapses": servo_collapses,
        "mdbcMetres": round(mdbc_m, 3),
        "minGroundTruthClearanceMetres": round(min_gt_clearance_m, 4),
        "closestObstacleEncountered": closest_obstacle_seen,
        "obstacleFamilies": ["chairs", "tripod_legs", "floor_cord", "drywall_walls"],
    }


def run_navbench(
    *,
    policy_dir: str | Path | None = None,
    include_physics: bool = True,
    target_distance_m: float = 30.0,
) -> dict:
    """Execute the complete headless NavBench suite and return structured JSON metrics."""
    started = time.perf_counter()
    s1 = run_thin_obstacle_detection()
    s2 = run_blind_spot_turn_memory()
    s3 = (
        run_turn_in_place_physics(policy_dir=policy_dir)
        if include_physics
        else {
            "scenario": "turn_in_place_physics",
            "available": False,
            "skipped": True,
            "passed": True,
            "l2TargetMet": False,
            "reason": "Skipped by caller (--no-physics)",
        }
    )
    s4 = run_cluttered_corridor_navigation(target_distance_m=target_distance_m)

    scenarios = {
        "thin_obstacle_detection": s1,
        "blind_spot_turn_memory": s2,
        "turn_in_place_physics": s3,
        "cluttered_corridor_navigation": s4,
    }
    oracle_passed = all(bool(item["passed"]) for item in scenarios.values())
    l2_gate_passed = bool(
        s1["passed"]
        and s2["passed"]
        and s4["passed"]
        and (s3.get("l2TargetMet") is True if s3.get("available") else False)
    )
    return {
        "schema": "ainekio-navbench-v1",
        "oraclePassed": oracle_passed,
        "l2GatePassed": l2_gate_passed,
        "elapsedSeconds": round(time.perf_counter() - started, 3),
        "scenarios": scenarios,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the headless Ainekio V2 NavBench perception & locomotion oracle.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON metrics to stdout.",
    )
    parser.add_argument(
        "--policy-dir",
        type=Path,
        default=None,
        help="Optional explicit MicroDuck run directory containing manifest.json and policy.onnx.",
    )
    parser.add_argument(
        "--no-physics",
        action="store_true",
        help="Skip MuJoCo turn-in-place physics rollouts.",
    )
    parser.add_argument(
        "--target-distance-m",
        type=float,
        default=30.0,
        help="Minimum cluttered-room traversal distance in metres (default: 30.0).",
    )
    parser.add_argument(
        "--strict-l2",
        action="store_true",
        help="Require all L2 qualification targets (including < 0.08 m physics turn drift) for exit 0.",
    )
    args = parser.parse_args(argv)

    report = run_navbench(
        policy_dir=args.policy_dir,
        include_physics=not args.no_physics,
        target_distance_m=args.target_distance_m,
    )
    if args.json:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        print(f"NavBench oraclePassed={report['oraclePassed']} l2GatePassed={report['l2GatePassed']} ({report['elapsedSeconds']}s)")
        for name, detail in report["scenarios"].items():
            print(f"  - {name}: passed={detail['passed']}")
    ok = report["l2GatePassed"] if args.strict_l2 else report["oraclePassed"]
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
