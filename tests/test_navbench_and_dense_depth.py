"""Unit and headless simulation tests for dense depth min-pooling, EgocentricObstacleRing, and NavBench."""
from __future__ import annotations

import base64
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

from gateway.depth_motion import EgocentricObstacleRing, settings, spatial_depth
from gateway.depth_motion_worker import Estimator, FeatureMap, OPTICAL_TO_FORWARD
from gateway.neural_gait.navbench import (
    CAMERA_HFOV_DEG,
    V2_CAMERA_TO_BODY,
    discover_active_microduck_policy,
    make_pinhole_intrinsics,
    run_blind_spot_turn_memory,
    run_cluttered_corridor_navigation,
    run_navbench,
    run_thin_obstacle_detection,
    run_turn_in_place_physics,
)
from gateway.spatial_curiosity import SpatialCuriosityTracker


def _yaw_quat_wxyz(yaw_rad: float) -> list[float]:
    return [math.cos(0.5 * yaw_rad), 0.0, 0.0, math.sin(0.5 * yaw_rad)]


def _flat_floor_depth(
    width: int,
    height: int,
    intrinsics: np.ndarray,
    camera_to_body: np.ndarray,
    *,
    wall_depth_m: float = 2.50,
    floor_z_body_m: float = -0.070,
) -> np.ndarray:
    depth = np.full((height, width), float(wall_depth_m), dtype=np.float32)
    cy = float(intrinsics[1, 2])
    fy = float(intrinsics[1, 1])
    cam_h = float(camera_to_body[2, 3]) - float(floor_z_body_m)
    rows = np.arange(height, dtype=float)
    below = rows > cy + 1e-6
    z_floor = np.full(height, float(wall_depth_m), dtype=float)
    z_floor[below] = np.minimum(float(wall_depth_m), (cam_h * fy) / (rows[below] - cy))
    return np.broadcast_to(z_floor[:, None].astype(np.float32), (height, width)).copy()


class DenseSpatialDepthTests(unittest.TestCase):
    def test_patch_min_pooling_captures_1px_wire_and_4px_leg_while_preserving_center_samples(self) -> None:
        k = make_pinhole_intrinsics(640, 480, CAMERA_HFOV_DEG)
        depth = np.full((480, 640), 2.50, dtype=np.float32)
        # 4px vertical chair leg in col 3 [240..320) well away from center pixel x=280.
        depth[80:360, 255:259] = 0.22
        # Single-pixel wire in row 2 [120..180), col 5 [400..480) away from center (440, 150).
        depth[127, 412] = 0.19

        grid = spatial_depth(
            depth,
            k,
            units="metres",
            scale_source="simulation-geometry",
            intrinsics_source="unit-test",
            camera_to_body=V2_CAMERA_TO_BODY,
            extrinsics_source="v2-cad",
            metric_accuracy_verified=True,
        )

        # Backward-compatible center fields remain intact and miss both thin obstacles.
        self.assertEqual(grid["schema"], "ainekio-depth-grid-v1")
        self.assertEqual(len(grid["values"]), 64)
        self.assertEqual(len(grid["valid"]), 64)
        self.assertEqual(len(grid["samplePixels"]), 64)
        self.assertTrue(all(abs(v - 2.50) < 1e-5 for v in grid["values"]))

        # Dense min-pooled fields capture exact minimum optical depth and pixel coordinates.
        self.assertEqual(len(grid["cellMinValues"]), 64)
        self.assertEqual(len(grid["cellMinValid"]), 64)
        self.assertEqual(len(grid["cellMinPixels"]), 64)
        self.assertTrue(all(grid["cellMinValid"]))

        # Row 2, Col 3 contains the 4px chair leg starting at (x=255, y=120).
        idx_leg = 2 * 8 + 3
        self.assertAlmostEqual(grid["cellMinValues"][idx_leg], 0.22, places=5)
        self.assertEqual(grid["cellMinPixels"][idx_leg], [255, 120])

        # Row 2, Col 5 contains the 1px wire at (x=412, y=127).
        idx_wire = 2 * 8 + 5
        self.assertAlmostEqual(grid["cellMinValues"][idx_wire], 0.19, places=5)
        self.assertEqual(grid["cellMinPixels"][idx_wire], [412, 127])

        # Strict JSON serializability with no NaN/Inf.
        json.dumps(grid, allow_nan=False)

    def test_patch_min_ignores_nonfinite_and_nonpositive_and_handles_empty_cells(self) -> None:
        k = np.array([[40.0, 0.0, 12.0], [0.0, 40.0, 8.0], [0.0, 0.0, 1.0]])
        depth = np.full((16, 24), 2.0, dtype=float)
        # Cell (0, 0) is y in [0..2), x in [0..3): all invalid values -> None + center pixel fallback.
        depth[0:2, 0:3] = [[np.nan, 0.0, -1.5], [np.inf, -np.inf, 0.0]]
        # Cell (0, 1) is y in [0..2), x in [3..6): center (4, 1) is NaN, but corner (3, 0) is 0.35.
        depth[0:2, 3:6] = [[0.35, np.nan, 0.0], [-2.0, np.nan, np.inf]]

        grid = spatial_depth(
            depth,
            k,
            units="estimated-metres",
            scale_source="unit-test",
            intrinsics_source="unit-test",
        )
        self.assertIsNone(grid["values"][0])
        self.assertFalse(grid["valid"][0])
        self.assertIsNone(grid["cellMinValues"][0])
        self.assertFalse(grid["cellMinValid"][0])
        self.assertEqual(grid["cellMinPixels"][0], grid["samplePixels"][0])

        self.assertIsNone(grid["values"][1])
        self.assertFalse(grid["valid"][1])
        self.assertTrue(grid["cellMinValid"][1])
        self.assertAlmostEqual(grid["cellMinValues"][1], 0.35, places=6)
        self.assertEqual(grid["cellMinPixels"][1], [3, 0])
        json.dumps(grid, allow_nan=False)

    def test_small_and_nondivisible_image_shapes_stay_in_bounds(self) -> None:
        k = np.array([[10.0, 0.0, 2.0], [0.0, 10.0, 2.0], [0.0, 0.0, 1.0]])
        for h, w in ((4, 4), (13, 17)):
            depth = np.full((h, w), 1.2, dtype=np.float32)
            depth[h - 1, w - 1] = 0.25
            grid = spatial_depth(depth, k, units="metres", scale_source="test", intrinsics_source="test")
            self.assertEqual(len(grid["cellMinValues"]), 64)
            self.assertAlmostEqual(grid["cellMinValues"][-1], 0.25, places=5)
            self.assertEqual(grid["cellMinPixels"][-1], [w - 1, h - 1])
            for px, py in grid["cellMinPixels"]:
                self.assertTrue(0 <= px < w and 0 <= py < h)


class EgocentricObstacleRingTests(unittest.TestCase):
    def test_sector_mapping_boundaries_and_schema(self) -> None:
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(-15.0), 0)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(0.0), 0)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(14.99), 0)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(15.0), 1)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(22.0), 1)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(74.9), 2)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(77.0), 3)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(180.0), 6)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(-180.0), 6)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(-30.0), 11)
        self.assertEqual(EgocentricObstacleRing.sector_for_bearing(-15.01), 11)

        ring = EgocentricObstacleRing()
        snap = ring.snapshot(0.0)
        self.assertEqual(snap["schema"], "ainekio-egocentric-ring-v1")
        self.assertFalse(snap["available"])
        self.assertEqual(snap["sectorCount"], 12)
        self.assertEqual(snap["sectorWidthDeg"], 30.0)
        self.assertIsNone(snap["minClearanceMetres"])
        self.assertIsNone(snap["nearestSector"])
        self.assertIsNone(snap["nearestBearingDeg"])
        self.assertEqual(len(snap["sectors"]), 12)
        self.assertEqual(
            [s["centerBearingDeg"] for s in snap["sectors"]],
            [0.0, 30.0, 60.0, 90.0, 120.0, 150.0, 180.0, -150.0, -120.0, -90.0, -60.0, -30.0],
        )
        json.dumps(snap, allow_nan=False)

    def test_flat_floor_excluded_while_blank_drywall_wall_detected(self) -> None:
        k = make_pinhole_intrinsics(640, 480, CAMERA_HFOV_DEG)
        flat = _flat_floor_depth(640, 480, k, V2_CAMERA_TO_BODY, wall_depth_m=2.50, floor_z_body_m=-0.070)
        flat_grid = spatial_depth(
            flat,
            k,
            units="metres",
            scale_source="sim",
            intrinsics_source="sim",
            camera_to_body=V2_CAMERA_TO_BODY,
        )
        ring = EgocentricObstacleRing()
        self.assertTrue(ring.observe_spatial_depth(flat_grid, 1.0))
        flat_snap = ring.snapshot(1.0)
        self.assertTrue(flat_snap["available"])
        self.assertIsNone(flat_snap["minClearanceMetres"])

        # Blank drywall wall straight ahead at optical Z=0.25m (body x ~ 0.355m).
        wall = np.full((480, 640), 0.25, dtype=np.float32)
        wall_grid = spatial_depth(
            wall,
            k,
            units="metres",
            scale_source="sim",
            intrinsics_source="sim",
            camera_to_body=V2_CAMERA_TO_BODY,
        )
        ring.observe_spatial_depth(wall_grid, 2.0)
        wall_snap = ring.snapshot(2.0)
        self.assertIsNotNone(wall_snap["minClearanceMetres"])
        self.assertEqual(wall_snap["nearestSector"], 0)
        self.assertAlmostEqual(wall_snap["minClearanceMetres"], 0.25 + V2_CAMERA_TO_BODY[0, 3], delta=0.015)

    def test_pose_advance_rigid_transform_expiry_and_free_space_ray_clearing(self) -> None:
        k = make_pinhole_intrinsics(640, 480, CAMERA_HFOV_DEG)
        open_img = _flat_floor_depth(640, 480, k, OPTICAL_TO_FORWARD, wall_depth_m=2.50, floor_z_body_m=-0.065)
        # Chair leg at +22 deg, 0.24 m in body frame.
        x_leg = 0.24 * math.cos(math.radians(22.0))
        y_leg = 0.24 * math.sin(math.radians(22.0))
        u_leg = int(round(320.0 + k[0, 0] * (-y_leg / x_leg)))
        leg_img = open_img.copy()
        leg_img[60:360, u_leg - 1 : u_leg + 3] = float(x_leg)

        def to_grid(img: np.ndarray) -> dict:
            return spatial_depth(img, k, units="metres", scale_source="sim", intrinsics_source="sim", camera_to_body=OPTICAL_TO_FORWARD)

        ring = EgocentricObstacleRing(max_age_s=12.0, max_range_m=1.25)
        ring.observe_spatial_depth(to_grid(leg_img), 10.0)
        snap0 = ring.snapshot(10.0)
        self.assertEqual(snap0["nearestSector"], 1)
        self.assertTrue(snap0["sectors"][1]["inCurrentFov"])

        # Turn -55 deg right: obstacle sweeps to +77 deg (sector 3, outside 62 deg FOV).
        ring.advance_pose(0.0, 0.0, math.radians(-55.0), 11.0)
        ring.observe_spatial_depth(to_grid(open_img), 11.0)
        snap1 = ring.snapshot(11.0)
        self.assertEqual(snap1["nearestSector"], 3)
        self.assertAlmostEqual(snap1["nearestBearingDeg"], 77.0, delta=1.5)
        self.assertAlmostEqual(snap1["minClearanceMetres"], 0.24, delta=0.01)
        self.assertFalse(snap1["sectors"][3]["inCurrentFov"])
        self.assertAlmostEqual(snap1["sectors"][3]["ageSeconds"], 1.0, delta=1e-6)

        # Depth dropout while facing back must NOT clear the obstacle.
        ring.advance_pose(0.0, 0.0, math.radians(55.0), 12.0)
        dropout = to_grid(np.zeros((480, 640), dtype=np.float32))
        self.assertFalse(ring.observe_spatial_depth(dropout, 12.0))
        self.assertIsNotNone(ring.snapshot(12.0)["minClearanceMetres"])

        # Re-observing valid open space clears the ghost immediately.
        self.assertTrue(ring.observe_spatial_depth(to_grid(open_img), 12.5))
        self.assertIsNone(ring.snapshot(12.5)["minClearanceMetres"])

        # Distance & age pruning checks.
        ring.observe_spatial_depth(to_grid(leg_img), 20.0)
        # Backing up 1.20m pushes obstacle beyond max_range_m=1.25m -> pruned.
        ring.advance_pose(-1.20, 0.0, 0.0, 21.0)
        self.assertIsNone(ring.snapshot(21.0)["minClearanceMetres"])

        ring.observe_spatial_depth(to_grid(leg_img), 30.0)
        self.assertIsNotNone(ring.snapshot(41.5)["minClearanceMetres"])
        # Beyond max_age_s=12.0 -> expires and ring marks unavailable.
        expired = ring.snapshot(42.5)
        self.assertFalse(expired["available"])
        self.assertIsNone(expired["minClearanceMetres"])

        # Invalid pose delta resets honestly.
        ring.observe_spatial_depth(to_grid(leg_img), 50.0)
        ring.advance_pose(float("nan"), 0.0, 0.0, 51.0)
        self.assertFalse(ring.snapshot(51.0)["available"])


class DepthWorkerAndSpatialCuriosityIntegrationTests(unittest.TestCase):
    def test_estimator_wires_obstacle_ring_across_turn_tracking_loss_and_reset(self) -> None:
        import cv2

        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-model"
        k = make_pinhole_intrinsics(640, 480, CAMERA_HFOV_DEG)
        open_img = _flat_floor_depth(640, 480, k, OPTICAL_TO_FORWARD, wall_depth_m=2.50, floor_z_body_m=-0.065)

        x_leg = 0.24 * math.cos(math.radians(22.0))
        y_leg = 0.24 * math.sin(math.radians(22.0))
        u_leg = int(round(320.0 + k[0, 0] * (-y_leg / x_leg)))
        leg_img = open_img.copy()
        leg_img[60:360, u_leg - 1 : u_leg + 3] = float(x_leg)

        wall_img = np.full((480, 640), 0.25, dtype=np.float32)

        jpeg = base64.b64encode(
            cv2.imencode(".jpg", np.full((480, 640, 3), 120, dtype=np.uint8))[1].tobytes()
        ).decode()
        cfg = settings({"mode": "moge-open3d", "cameraToBody": OPTICAL_TO_FORWARD.tolist()})

        # Pose 1: identity; Pose 2: body rotated -55 deg right (world_from_camera = inv(T) @ body @ T).
        yaw2 = math.radians(-55.0)
        body2 = np.eye(4)
        body2[:2, :2] = [[math.cos(yaw2), -math.sin(yaw2)], [math.sin(yaw2), math.cos(yaw2)]]
        cam2 = np.linalg.inv(OPTICAL_TO_FORWARD) @ body2 @ OPTICAL_TO_FORWARD

        estimator.depth = Mock(side_effect=[(leg_img, k), (open_img, k), (wall_img, k), (open_img, k)])
        with patch.object(
            FeatureMap,
            "process",
            side_effect=[
                (np.eye(4), {"matches": 20, "inliers": 20, "reprojectionPixels": 0.2}),
                (cam2, {"matches": 20, "inliers": 20, "reprojectionPixels": 0.2}),
                ValueError("tracking lost"),
                (np.eye(4), {"matches": 0, "inliers": 0, "reprojectionPixels": None}),
                (np.eye(4), {"matches": 20, "inliers": 20, "reprojectionPixels": 0.2}),
            ],
        ):
            r1 = estimator.process(
                {
                    "robot": "v2",
                    "instance": "gw",
                    "epoch": 1,
                    "counter": 1,
                    "received": 100.0,
                    "timestamp": "2026-12-15T10:00:00Z",
                    "jpeg": jpeg,
                    "config": cfg,
                    "attitude": {
                        "available": True,
                        "boot_id": 1,
                        "frame_completed_us": 1_000_000,
                        "orientation_wxyz": _yaw_quat_wxyz(0.0),
                    },
                }
            )
            r2 = estimator.process(
                {
                    "robot": "v2",
                    "instance": "gw",
                    "epoch": 1,
                    "counter": 2,
                    "received": 101.0,
                    "timestamp": "2026-12-15T10:00:01Z",
                    "jpeg": jpeg,
                    "config": cfg,
                    "attitude": {
                        "available": True,
                        "boot_id": 1,
                        "frame_completed_us": 2_000_000,
                        "orientation_wxyz": _yaw_quat_wxyz(yaw2),
                    },
                }
            )
            # Frame 3: tracking loss must reset stale blind-spot leg while still seeing live wall.
            r3 = estimator.process(
                {
                    "robot": "v2",
                    "instance": "gw",
                    "epoch": 1,
                    "counter": 3,
                    "received": 102.0,
                    "timestamp": "2026-12-15T10:00:02Z",
                    "jpeg": jpeg,
                    "config": cfg,
                    "attitude": {
                        "available": True,
                        "boot_id": 1,
                        "frame_completed_us": 3_000_000,
                        "orientation_wxyz": _yaw_quat_wxyz(yaw2),
                    },
                }
            )
            estimator.reset("v2")
            r4 = estimator.process(
                {
                    "robot": "v2",
                    "instance": "gw",
                    "epoch": 1,
                    "counter": 4,
                    "received": 103.0,
                    "timestamp": "2026-12-15T10:00:03Z",
                    "jpeg": jpeg,
                    "config": cfg,
                    "attitude": {
                        "available": True,
                        "boot_id": 1,
                        "frame_completed_us": 4_000_000,
                        "orientation_wxyz": _yaw_quat_wxyz(0.0),
                    },
                }
            )

        self.assertEqual(r1["egocentricObstacleRing"]["schema"], "ainekio-egocentric-ring-v1")
        self.assertEqual(r1["egocentricObstacleRing"]["nearestSector"], 1)

        ring2 = r2["egocentricObstacleRing"]
        self.assertTrue(ring2["available"])
        self.assertEqual(ring2["nearestSector"], 3)
        self.assertAlmostEqual(ring2["nearestBearingDeg"], 77.0, delta=1.5)
        self.assertAlmostEqual(ring2["minClearanceMetres"], 0.24, delta=0.01)
        self.assertFalse(ring2["sectors"][3]["inCurrentFov"])

        ring3 = r3["egocentricObstacleRing"]
        self.assertTrue(ring3["available"])
        self.assertIsNone(ring3["sectors"][3]["distanceMetres"], "Stale blind-spot point cleared on tracking loss")
        self.assertEqual(ring3["nearestSector"], 0, "Live front wall still detected on tracking-lost frame")
        self.assertAlmostEqual(ring3["minClearanceMetres"], 0.25, delta=0.01)

        ring4 = r4["egocentricObstacleRing"]
        self.assertTrue(ring4["available"])
        self.assertIsNone(ring4["minClearanceMetres"], "reset(robot) cleared prior obstacle state")
        json.dumps(r2, allow_nan=False)

    def test_spatial_curiosity_exposes_ring_and_blocks_sector_on_thin_leg(self) -> None:
        k = make_pinhole_intrinsics(640, 480, CAMERA_HFOV_DEG)
        img = _flat_floor_depth(640, 480, k, V2_CAMERA_TO_BODY, wall_depth_m=2.50, floor_z_body_m=-0.070)
        # 4px vertical chair leg at 0.20m straight ahead off center pixel (center of col 3 is 280).
        img[80:360, 258:262] = 0.20
        grid = spatial_depth(
            img,
            k,
            units="metres",
            scale_source="sim",
            intrinsics_source="sim",
            camera_to_body=V2_CAMERA_TO_BODY,
        )
        ring = EgocentricObstacleRing()
        ring.observe_spatial_depth(grid, 10.0)
        ring_snap = ring.snapshot(10.0)

        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}
        yaw = {"available": True, "degrees": 0.0}
        locomotion = {
            "position": {
                "available": False,
                "frameCounter": 1,
                "observedAt": "2026-12-15T10:00:10Z",
                "depthSpatial": grid,
                "egocentricObstacleRing": ring_snap,
            }
        }
        snap = tracker.snapshot("r1", robot, now=10.0, yaw_measurement=yaw, locomotion_measurement=locomotion)
        assert snap is not None
        self.assertIn("egocentricObstacleRing", snap)
        self.assertEqual(snap["egocentricObstacleRing"]["schema"], "ainekio-egocentric-ring-v1")
        self.assertLess(snap["sectors"][0]["freeFloorMeters"], 0.35)
        self.assertEqual([b["sector"] for b in snap["blockedSectors"]], [0])

        # Session-changed position must NOT expose stale obstacle ring.
        stale = tracker.snapshot(
            "r1",
            robot,
            now=11.0,
            yaw_measurement=yaw,
            locomotion_measurement={
                "position": {
                    "available": False,
                    "reason": "measurement_session_changed",
                    "egocentricObstacleRing": ring_snap,
                }
            },
        )
        assert stale is not None
        self.assertNotIn("egocentricObstacleRing", stale)


class NavBenchOracleTests(unittest.TestCase):
    def test_scenario_1_thin_obstacle_detection(self) -> None:
        result = run_thin_obstacle_detection()
        self.assertTrue(result["passed"], f"Thin obstacle detection failed: {result}")
        self.assertEqual(result["centerSampleDetectionRate"], 0.0)
        self.assertEqual(result["denseRingDetectionRate"], 1.0)
        self.assertLess(result["maxMetricErrorMetres"], 0.01)
        self.assertEqual(result["flatFloorFalsePositives"], 0)
        json.dumps(result, allow_nan=False)

    def test_scenario_2_blind_spot_turn_memory(self) -> None:
        result = run_blind_spot_turn_memory()
        self.assertTrue(result["passed"], f"Blind-spot turn memory failed: {result}")
        self.assertIn(result["rotatedSector"], (2, 3))
        self.assertAlmostEqual(result["rotatedBearingDeg"], 77.0, delta=1.5)
        self.assertAlmostEqual(result["rotatedRangeMetres"], 0.24, delta=0.01)
        self.assertFalse(result["rotatedInCurrentFov"])
        self.assertTrue(result["clearedAfterOpenReobservation"])
        json.dumps(result, allow_nan=False)

    @unittest.skipUnless(
        all(importlib.util.find_spec(m) is not None for m in ("mujoco", "onnx", "gymnasium", "scipy"))
        and discover_active_microduck_policy() is not None,
        "Requires gait-training environment (mujoco/onnx) and an exported V2 MicroDuck policy",
    )
    def test_scenario_3_turn_in_place_physics(self) -> None:
        result = run_turn_in_place_physics()
        self.assertTrue(result["available"])
        self.assertFalse(result["skipped"])
        self.assertTrue(result["passed"], f"Physics turn rollout failed: {result}")
        self.assertEqual(result["falls"], 0)
        self.assertGreaterEqual(result["left90"]["achievedYawDeg"], 85.0)
        self.assertLessEqual(result["right90"]["achievedYawDeg"], -85.0)
        self.assertGreaterEqual(result["maxTurnDriftMetres"], 0.0)
        self.assertTrue(math.isfinite(result["maxTurnDriftMetres"]))
        json.dumps(result, allow_nan=False)

    def test_scenario_4_cluttered_corridor_navigation(self) -> None:
        result = run_cluttered_corridor_navigation(target_distance_m=30.0)
        self.assertTrue(result["passed"], f"Cluttered corridor navigation failed: {result}")
        self.assertGreaterEqual(result["totalDistanceMetres"], 30.0)
        self.assertGreaterEqual(result["waypointsReached"], 6)
        self.assertGreater(result["tier2Stops"], 0)
        self.assertEqual(result["collisions"], 0)
        self.assertEqual(result["servoCollapses"], 0)
        self.assertGreaterEqual(result["mdbcMetres"], 30.0)
        self.assertGreater(result["minGroundTruthClearanceMetres"], 0.0)
        json.dumps(result, allow_nan=False)

    def test_navbench_cli_json_entrypoint(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        env["PYTHONPATH"] = f"{repo_root}:{repo_root / 'Master'}:{repo_root / 'Slave/software'}"
        proc = subprocess.run(
            [sys.executable, "-m", "gateway.neural_gait.navbench", "--json", "--no-physics"],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"NavBench CLI failed: {proc.stderr}\n{proc.stdout}")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["schema"], "ainekio-navbench-v1")
        self.assertTrue(payload["oraclePassed"])
        self.assertIn("thin_obstacle_detection", payload["scenarios"])
        self.assertIn("blind_spot_turn_memory", payload["scenarios"])
        self.assertIn("turn_in_place_physics", payload["scenarios"])
        self.assertIn("cluttered_corridor_navigation", payload["scenarios"])

    def test_run_navbench_handles_missing_policy_cleanly(self) -> None:
        report = run_navbench(policy_dir="/nonexistent/policy/path", include_physics=True, target_distance_m=30.0)
        self.assertTrue(report["oraclePassed"])
        physics = report["scenarios"]["turn_in_place_physics"]
        self.assertFalse(physics["available"])
        self.assertTrue(physics["skipped"])


if __name__ == "__main__":
    unittest.main()
